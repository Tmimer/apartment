import json
import base64
import threading
import datetime
import math
import os
from typing import Optional, List, Literal
from fastapi import APIRouter, Depends, HTTPException, Request, UploadFile, File, Form
from fastapi.responses import JSONResponse
from starlette.concurrency import run_in_threadpool
from pydantic import BaseModel, Field
from sqlalchemy.orm import Session
from sqlalchemy import func

from database import get_db, utc_now
from models.groceries import GroceryItem, GROCERY_CATEGORIES
from models.ledger import LearnedItemRule, ReceiptScan, LedgerTransaction
from routers.groceries import record_purchase_event
from routers.ledger import compute_ledger_balance
from routers.plants import moment_bought, to_local_time
from security import require_auth_api, get_active_profile
from services.gemini_service import (
    GeminiAPIKeyMissingError,
    AIRateLimitError,
    AINoSpeechDetectedError,
    get_ai_providers_status,
    classify_grocery_metadata,
    normalize_item_key,
    read_receipt_date,
    infer_grocery_category,
    process_and_enrich_receipt_items,
    calculate_receipt_totals,
    parse_receipt_with_gemini,
    parse_receipt_text_locally,
    parse_brain_dump_with_gemini,
    parse_brain_dump_locally,
    normalize_media_mime,
    _canonical_alias_groups,
    item_matches_grocery_name,
)

receipts_router = APIRouter(tags=["receipts"])


@receipts_router.get("/api/ai/status", dependencies=[Depends(require_auth_api)])
def ai_providers_status():
    """Returns configured AI providers, capabilities, and active cooldowns (no secrets)."""
    return {"status": "ok", **get_ai_providers_status()}


# ===================== PYDANTIC SCHEMAS =====================
class LearnedRulePayload(BaseModel):
    item_name: str = Field(..., min_length=1)
    split_rule: Literal["SHARED_50_50", "MIKUSH_100", "TAMIR_100"]
    category: Optional[str] = None
    is_produce: Optional[bool] = False


class ReceiptRecalculatePayload(BaseModel):
    paid_by: Literal["Tamir", "Mikush"] = "Tamir"
    items: List[dict]


class ReceiptCommitPayload(BaseModel):
    merchant_name: Optional[str] = "Supermarket Receipt"
    receipt_type: Optional[str] = "supermarket"
    paid_by: Literal["Tamir", "Mikush"] = "Tamir"
    items: List[dict]
    auto_cross_off_groceries: bool = True
    save_flipped_rules: bool = True
    purchase_date: Optional[str] = None  # the day it was bought, YYYY-MM-DD; without it, now


# ===================== HELPERS =====================
# A date read from a photo is only offered when it is this recent; an older one is more likely misread.
SCANNED_DATE_LOOKBACK_DAYS = 60
# The person can pick an older day by hand, up to a year back.
PICKED_DATE_LOOKBACK_DAYS = 366


def _days_ago(day: datetime.date) -> int:
    return (to_local_time(utc_now()).date() - day).days


def _offered_date(parsed: dict) -> Optional[str]:
    day = read_receipt_date(parsed.get("receipt_date"))
    return day.isoformat() if day and 0 <= _days_ago(day) <= SCANNED_DATE_LOOKBACK_DAYS else None


def _picked_moment(raw: Optional[str], now: datetime.datetime) -> datetime.datetime:
    """When the purchase counts. A date that cannot be right is refused: saved as today, nobody would notice."""
    if not raw:
        return now
    day = read_receipt_date(raw)
    if not day or not -1 <= _days_ago(day) <= PICKED_DATE_LOOKBACK_DAYS:
        raise HTTPException(status_code=422, detail="The purchase date has to be a full date from the last year.")
    return moment_bought(day, now)


def _load_learned_rules_map(db: Session) -> dict:
    rules = db.query(LearnedItemRule).all()
    return {
        r.normalized_name: {
            "id": r.id,
            "normalized_name": r.normalized_name,
            "display_name": r.display_name,
            "split_rule": r.split_rule,
            "category": r.category,
            "is_produce": r.is_produce,
        }
        for r in rules
    }


def _load_active_groceries(db: Session) -> List[dict]:
    active = db.query(GroceryItem).filter(GroceryItem.is_checked == False).all()
    return [
        {
            "id": g.id,
            "name": g.name,
            "category": g.category,
            "amount": g.amount,
            "unit": g.unit,
        }
        for g in active
    ]


def _upsert_learned_rule(
    db: Session,
    item_name: str,
    split_rule: str,
    category: Optional[str],
    is_produce: bool,
    updated_by: str,
) -> Optional[LearnedItemRule]:
    norm = normalize_item_key(item_name)
    if not norm or split_rule not in ("SHARED_50_50", "MIKUSH_100", "TAMIR_100"):
        return None

    now = utc_now()
    existing = db.query(LearnedItemRule).filter(LearnedItemRule.normalized_name == norm).first()
    if existing:
        existing.split_rule = split_rule
        existing.display_name = item_name.strip() or existing.display_name
        if category:
            existing.category = category
        existing.is_produce = bool(is_produce)
        existing.updated_by = updated_by
        existing.updated_at = now
        return existing

    rule = LearnedItemRule(
        normalized_name=norm,
        display_name=item_name.strip(),
        split_rule=split_rule,
        category=category,
        is_produce=bool(is_produce),
        updated_by=updated_by,
        updated_at=now,
    )
    db.add(rule)
    return rule


_MEMBER_ALIASES = {
    "tamir": "Tamir", "תמיר": "Tamir",
    "mikush": "Mikush", "מיקוש": "Mikush", "mika": "Mikush", "מיקה": "Mikush",
}


def _clip(value, max_len: int) -> Optional[str]:
    """Trims AI/free text to its database column size (Postgres rejects longer values with an error)."""
    if value is None:
        return None
    text = str(value).strip()
    return text[:max_len] if text else None


def _normalize_member_name(raw) -> Optional[str]:
    """Maps AI/free-text names ('tamir', 'TAMIR', 'תמיר') to 'Tamir' / 'Mikush'; None when unknown."""
    if not isinstance(raw, str):
        return None
    return _MEMBER_ALIASES.get(raw.strip().strip(".,!").lower())


DUPLICATE_COMMIT_WINDOW_SECONDS = 10 * 60
DEFAULT_MAX_UPLOAD_MB = 15.0
_RECEIPT_COMMIT_LOCK = threading.Lock()


def _receipt_fingerprint(items: List[dict]) -> List[tuple]:
    """Stable identity of a committed receipt that ignores volatile fields like matched grocery ids."""
    return [
        (
            normalize_item_key(str(it.get("raw_name") or "")),
            round(float(it.get("net_price") or 0.0), 2),
            it.get("split_rule"),
        )
        for it in items
    ]


def _find_recent_duplicate_scan(db: Session, merchant: str, paid_by: str, total_amount: float, final_items: List[dict], now):
    since = now - datetime.timedelta(seconds=DUPLICATE_COMMIT_WINDOW_SECONDS)
    candidates = (
        db.query(ReceiptScan)
        .filter(
            ReceiptScan.created_at >= since,
            ReceiptScan.paid_by == paid_by,
            ReceiptScan.merchant_name == merchant,
        )
        .all()
    )
    target = _receipt_fingerprint(final_items)
    for scan in candidates:
        if abs(float(scan.total_amount or 0.0) - float(total_amount)) > 0.005:
            continue
        try:
            previous_items = json.loads(scan.items_json or "[]")
        except ValueError:
            continue
        if _receipt_fingerprint(previous_items) == target:
            tx = db.query(LedgerTransaction).filter(LedgerTransaction.receipt_scan_id == scan.id).first()
            if tx is None:
                continue  # its ledger entry was deleted on purpose, so committing again is legitimate
            return scan, tx
    return None


PRINTED_TOTAL_TOLERANCE = 1.0  # ILS; small gaps come from rounding or a skipped bag fee


RESCAN_LOOKBACK_DAYS = 60


def _previously_committed_scan(db: Session, items: List[dict], total_amount: float) -> Optional[ReceiptScan]:
    """Finds an earlier committed receipt with the same total and the same priced lines (any payer or split)."""
    if not items or total_amount <= 0:
        return None
    since = utc_now() - datetime.timedelta(days=RESCAN_LOOKBACK_DAYS)
    target = sorted((normalize_item_key(str(i.get("raw_name") or "")), round(float(i.get("net_price") or 0.0), 2)) for i in items)
    candidates = (
        db.query(ReceiptScan)
        .filter(ReceiptScan.created_at >= since)
        .order_by(ReceiptScan.created_at.desc())
        .all()
    )
    for scan in candidates:
        if abs(float(scan.total_amount or 0.0) - total_amount) > 0.005:
            continue
        try:
            prev = json.loads(scan.items_json or "[]")
        except ValueError:
            continue
        prev_key = sorted((normalize_item_key(str(i.get("raw_name") or "")), round(float(i.get("net_price") or 0.0), 2)) for i in prev)
        if prev_key == target:
            return scan
    return None


def _receipt_review_warnings(items: List[dict], totals: dict, printed_total, currency, db: Optional[Session] = None) -> List[str]:
    """Plain-language warnings shown above the receipt review so a misread receipt is not committed silently."""
    warnings: List[str] = []
    if db is not None:
        earlier = _previously_committed_scan(db, items, float(totals.get("total_amount") or 0.0))
        if earlier is not None:
            when = to_local_time(earlier.created_at).strftime("%d/%m/%Y") if earlier.created_at else "earlier"
            warnings.append(
                f"This looks like a receipt already added on {when} ({earlier.merchant_name}, ₪{float(earlier.total_amount):.2f}). "
                "Don't commit it again unless it really is a second purchase."
            )
    if not items:
        warnings.append("No items were found. Is this a receipt? Try a sharper, well-lit photo or paste the receipt text.")
    cur = (currency or "ILS").strip().upper()
    if cur not in ("ILS", "NIS", "₪", "SHEKEL", "SHEKELS"):
        warnings.append(f"This receipt looks like it is in {cur}, but the ledger records shekels. Convert the amounts before committing.")
    try:
        printed = float(printed_total) if printed_total is not None else None
    except (TypeError, ValueError):
        printed = None
    if printed is not None and printed > 0 and items:
        diff = round(printed - float(totals.get("total_amount") or 0.0), 2)
        if abs(diff) > PRINTED_TOTAL_TOLERANCE:
            warnings.append(
                f"The receipt's printed total is ₪{printed:.2f} but the items add up to ₪{float(totals.get('total_amount') or 0.0):.2f} "
                f"({'₪%.2f missing' % diff if diff > 0 else '₪%.2f extra' % abs(diff)}). Some lines may have been misread; check before committing."
            )
    return warnings


def _upload_limit_bytes() -> int:
    raw = (os.getenv("MAX_UPLOAD_MB") or "").strip()
    try:
        mb = float(raw) if raw else DEFAULT_MAX_UPLOAD_MB
    except ValueError:
        mb = DEFAULT_MAX_UPLOAD_MB
    return int(max(1.0, mb) * 1024 * 1024)


def _too_large_error() -> HTTPException:
    limit_mb = _upload_limit_bytes() // (1024 * 1024)
    return HTTPException(
        status_code=413,
        detail=f"That file is too large (limit {limit_mb} MB). Retake the photo or record a shorter voice note.",
    )


def _reject_oversized_request(request: Request) -> None:
    """Refuses bodies that cannot fit the upload limit (base64 adds ~33%) before reading them."""
    try:
        declared = int(request.headers.get("content-length") or 0)
    except ValueError:
        declared = 0
    if declared > _upload_limit_bytes() * 4 // 3 + 64 * 1024:
        raise _too_large_error()


async def _read_upload_capped(upload) -> bytes:
    limit = _upload_limit_bytes()
    data = await upload.read(limit + 1)
    if len(data) > limit:
        raise _too_large_error()
    return data


def _decode_base64_image(raw_b64: str) -> bytes:
    if "," in raw_b64 and raw_b64.startswith("data:"):
        raw_b64 = raw_b64.split(",", 1)[1]
    try:
        data = base64.b64decode(raw_b64)
    except (ValueError, TypeError):
        raise HTTPException(status_code=400, detail="The uploaded file data was damaged in transit. Please try again.")
    if len(data) > _upload_limit_bytes():
        raise _too_large_error()
    return data


def _require_image_mime(mime_type: str) -> None:
    # An empty/unknown type falls back to JPEG (the hub always re-encodes photos to JPEG);
    # a known non-image type (PDF, text, audio, video) would only waste a paid AI call.
    if mime_type and not mime_type.startswith("image/"):
        raise HTTPException(
            status_code=415,
            detail=f"Unsupported file type '{mime_type}'. Please upload a photo of the receipt (JPG, PNG, HEIC or WebP).",
        )


# ===================== RECEIPT SCANNER ENDPOINTS =====================
@receipts_router.post("/api/receipts/parse", dependencies=[Depends(require_auth_api)])
async def parse_receipt_endpoint(
    request: Request,
    file: Optional[UploadFile] = File(None),
    paid_by: Optional[str] = Form(None),
    receipt_text: Optional[str] = Form(None),
    db: Session = Depends(get_db),
):
    """
    Parses an Israeli supermarket receipt, Wolt order, or utility bill using Gemini (default gemini-3.8-flash),
    or offline receipt text via LearnedItemRules + seed_hebrew_items.py fallback.
    """
    active_user = paid_by if paid_by in ("Tamir", "Mikush") else get_active_profile(request)
    learned_rules_map = _load_learned_rules_map(db)
    active_groceries = _load_active_groceries(db)

    image_bytes: Optional[bytes] = None
    mime_type: str = "image/jpeg"
    mock_items = None
    merchant_name = None
    receipt_type = None
    text_payload = receipt_text

    _reject_oversized_request(request)
    if file is not None:
        image_bytes = await _read_upload_capped(file)
        mime_type = normalize_media_mime(file.content_type, file.filename)
        _require_image_mime(mime_type)
        mime_type = mime_type or "image/jpeg"
    elif not receipt_text:
        req_ct = (request.headers.get("content-type") or "").lower()
        body = {}
        if "multipart/form-data" in req_ct:
            try:
                form_data = await request.form()
                if form_data.get("paid_by") in ("Tamir", "Mikush"):
                    active_user = form_data.get("paid_by")
                if form_data.get("receipt_text"):
                    text_payload = str(form_data.get("receipt_text"))
                uploaded = form_data.get("file") or form_data.get("image") or form_data.get("photo")
                if uploaded is not None and hasattr(uploaded, "read"):
                    image_bytes = await _read_upload_capped(uploaded)
                    mime_type = (
                        normalize_media_mime(
                            getattr(uploaded, "content_type", None),
                            getattr(uploaded, "filename", None),
                        )
                        or "image/jpeg"
                    )
                elif form_data.get("image_base64"):
                    image_bytes = _decode_base64_image(str(form_data.get("image_base64")))
                    mime_type = normalize_media_mime(str(form_data.get("mime_type") or "image/jpeg")) or "image/jpeg"
            except HTTPException:
                raise
            except Exception:
                pass
        else:
            try:
                body = await request.json()
            except Exception:
                body = {}
            if not isinstance(body, dict):
                body = {}
            if body.get("paid_by") in ("Tamir", "Mikush"):
                active_user = body["paid_by"]
            if body.get("image_base64"):
                image_bytes = _decode_base64_image(body["image_base64"])
                mime_type = normalize_media_mime(body.get("mime_type") or "image/jpeg") or "image/jpeg"
            mock_items = body.get("mock_items")
            merchant_name = body.get("merchant_name")
            receipt_type = body.get("receipt_type")
            text_payload = body.get("receipt_text") or text_payload

    if mock_items is not None:
        # Structured payload path (for deterministic testing/re-enrichment)
        enriched = process_and_enrich_receipt_items(
            mock_items,
            learned_rules_map=learned_rules_map,
            active_grocery_items=active_groceries,
        )
        totals = calculate_receipt_totals(enriched, paid_by=active_user)
        return {
            "status": "ok",
            "warnings": _receipt_review_warnings(enriched, totals, None, "ILS", db),
            "merchant_name": merchant_name or "Supermarket Receipt",
            "receipt_type": receipt_type or "supermarket",
            "receipt_date": to_local_time(utc_now()).date().isoformat(),
            "currency": "ILS",
            "paid_by": active_user,
            "items": enriched,
            "totals": totals,
            "parser_mode": "structured",
            "matched_grocery_items": [
                {"id": it["matched_grocery_id"], "name": it["matched_grocery_name"]}
                for it in enriched if it.get("matched_grocery_id")
            ],
        }

    if text_payload and text_payload.strip():
        parsed = parse_receipt_text_locally(
            receipt_text=text_payload,
            learned_rules_map=learned_rules_map,
            active_grocery_items=active_groceries,
            merchant_name=merchant_name,
            receipt_type=receipt_type,
        )
        totals = calculate_receipt_totals(parsed["items"], paid_by=active_user)
        return {
            "status": "ok",
            **parsed,
            "receipt_date": _offered_date(parsed),
            "warnings": _receipt_review_warnings(parsed["items"], totals, parsed.get("printed_total"), parsed.get("currency"), db),
            "paid_by": active_user,
            "totals": totals,
            "matched_grocery_items": [
                {"id": it["matched_grocery_id"], "name": it["matched_grocery_name"]}
                for it in parsed["items"] if it.get("matched_grocery_id")
            ],
        }

    if not image_bytes:
        raise HTTPException(status_code=400, detail="Please upload a receipt photo or paste receipt text.")
    _require_image_mime(mime_type)

    try:
        # AI calls are blocking HTTP (up to ~80s across failover); keep the event loop free
        parsed = await run_in_threadpool(
            parse_receipt_with_gemini,
            image_bytes=image_bytes,
            mime_type=mime_type,
            learned_rules_map=learned_rules_map,
            active_grocery_items=active_groceries,
        )
    except GeminiAPIKeyMissingError as e:
        return JSONResponse(
            status_code=503,
            content={
                "status": "error",
                "error_code": "GEMINI_API_KEY_MISSING",
                "detail": str(e),
            },
        )
    except AIRateLimitError as e:
        return JSONResponse(
            status_code=429,
            content={
                "status": "error",
                "error_code": "AI_RATE_LIMITED",
                "detail": str(e),
                "retry_after_seconds": e.retry_after_seconds,
                "providers_tried": e.providers_tried,
            },
        )
    except Exception as e:
        err_msg = str(e).strip()
        if len(err_msg) > 220:
            err_msg = err_msg[:220] + "..."
        return JSONResponse(
            status_code=502,
            content={
                "status": "error",
                "error_code": "GEMINI_PARSE_FAILED",
                "detail": f"Could not parse receipt image ({type(e).__name__}): {err_msg}",
            },
        )

    totals = calculate_receipt_totals(parsed["items"], paid_by=active_user)
    return {
        "status": "ok",
        **parsed,
        "receipt_date": _offered_date(parsed),
        "warnings": _receipt_review_warnings(parsed["items"], totals, parsed.get("printed_total"), parsed.get("currency"), db),
        "paid_by": active_user,
        "totals": totals,
        "matched_grocery_items": [
            {"id": it["matched_grocery_id"], "name": it["matched_grocery_name"]}
            for it in parsed["items"] if it.get("matched_grocery_id")
        ],
    }


@receipts_router.post("/api/receipts/recalculate", dependencies=[Depends(require_auth_api)])
def recalculate_receipt_preview(payload: ReceiptRecalculatePayload):
    """Recalculates receipt totals and deposit inheritance after a user flips item owners."""
    items = [dict(it) for it in payload.items]
    for idx, it in enumerate(items):
        if it.get("is_deposit") and not it.get("user_flipped") and it.get("rule_source") != "learned" and idx > 0:
            it["split_rule"] = items[idx - 1].get("split_rule", "SHARED_50_50")
            it["rule_source"] = "deposit_inherited"
    totals = calculate_receipt_totals(items, paid_by=payload.paid_by)
    return {"status": "ok", "items": items, "totals": totals}


@receipts_router.get("/api/receipts/rules", dependencies=[Depends(require_auth_api)])
def list_learned_rules(db: Session = Depends(get_db)):
    rules = db.query(LearnedItemRule).order_by(LearnedItemRule.updated_at.desc()).all()
    return {
        "rules": [
            {
                "id": r.id,
                "normalized_name": r.normalized_name,
                "display_name": r.display_name,
                "split_rule": r.split_rule,
                "category": r.category,
                "is_produce": r.is_produce,
                "updated_by": r.updated_by,
                "updated_at": r.updated_at.isoformat() if r.updated_at else None,
            }
            for r in rules
        ]
    }


@receipts_router.post("/api/receipts/rules", dependencies=[Depends(require_auth_api)])
def save_learned_rule(
    payload: LearnedRulePayload,
    request: Request,
    db: Session = Depends(get_db),
):
    """Persists a flipped item owner rule into learned_item_rules so future receipts auto-classify it."""
    active_user = get_active_profile(request)
    rule = _upsert_learned_rule(
        db=db,
        item_name=payload.item_name,
        split_rule=payload.split_rule,
        category=payload.category,
        is_produce=bool(payload.is_produce),
        updated_by=active_user,
    )
    if not rule:
        raise HTTPException(status_code=400, detail="Valid item_name and split_rule required.")
    db.commit()
    db.refresh(rule)
    return {
        "status": "ok",
        "message": f"Learned rule: '{rule.display_name}' -> {rule.split_rule}",
        "rule": {
            "id": rule.id,
            "normalized_name": rule.normalized_name,
            "display_name": rule.display_name,
            "split_rule": rule.split_rule,
        },
    }


@receipts_router.delete("/api/receipts/rules/{rule_id}", dependencies=[Depends(require_auth_api)])
def delete_learned_rule(rule_id: int, db: Session = Depends(get_db)):
    rule = db.query(LearnedItemRule).filter(LearnedItemRule.id == rule_id).first()
    if not rule:
        raise HTTPException(status_code=404, detail="Learned rule not found")
    db.delete(rule)
    db.commit()
    return {"status": "ok", "message": "Deleted learned item rule"}


@receipts_router.post("/api/receipts/commit", dependencies=[Depends(require_auth_api)])
def commit_reviewed_receipt(
    payload: ReceiptCommitPayload,
    request: Request,
    db: Session = Depends(get_db),
):
    """
    Commits the interactive receipt review:
    1. Saves any user-flipped items to learned_item_rules.
    2. Computes final asymmetric shares & creates ReceiptScan + LedgerTransaction.
    3. Auto-crosses off matching items currently on the active Grocery List.
    4. Logs non-deposit items to grocery_purchase_history for Depletion Radar.
    """
    # Serialize commits so two simultaneous taps cannot both pass the duplicate check below
    with _RECEIPT_COMMIT_LOCK:
        return _commit_reviewed_receipt_locked(payload, request, db)


def _commit_reviewed_receipt_locked(payload: ReceiptCommitPayload, request: Request, db: Session) -> dict:
    active_user = get_active_profile(request)
    now = utc_now()
    bought_at = _picked_moment(payload.purchase_date, now)  # the month it counts in is the month it was bought

    # Load existing learned rules so non-flipped items respect rules, while user-flipped items override
    learned_rules_map = _load_learned_rules_map(db)
    active_groceries = _load_active_groceries(db)

    # Save any user-flipped items immediately to learned_item_rules
    saved_rules_count = 0
    if payload.save_flipped_rules:
        for raw_it in payload.items:
            if raw_it.get("user_flipped") or raw_it.get("save_rule"):
                rule_name = raw_it.get("normalized_name") or raw_it.get("raw_name") or raw_it.get("name")
                if rule_name and raw_it.get("split_rule") in ("SHARED_50_50", "MIKUSH_100", "TAMIR_100"):
                    _upsert_learned_rule(
                        db=db,
                        item_name=rule_name,
                        split_rule=raw_it["split_rule"],
                        category=raw_it.get("category"),
                        is_produce=bool(raw_it.get("is_produce")),
                        updated_by=active_user,
                    )
                    learned_rules_map[normalize_item_key(rule_name)] = {"split_rule": raw_it["split_rule"]}
                    saved_rules_count += 1

    # Re-enrich items to guarantee discount subtraction & deposit inheritance before finalizing
    final_items = process_and_enrich_receipt_items(
        payload.items,
        learned_rules_map=learned_rules_map,
        active_grocery_items=active_groceries,
    )
    totals = calculate_receipt_totals(final_items, paid_by=payload.paid_by)

    if not final_items or totals["total_amount"] <= 0:
        raise HTTPException(
            status_code=400,
            detail="This receipt has no priced items, so nothing was added to the ledger. Rescan or paste the receipt text.",
        )

    merchant = _clip(payload.merchant_name, 240) or "Supermarket Receipt"

    # A double-tap on Commit (or a retried request on a slow connection) must not log the same receipt twice
    duplicate = _find_recent_duplicate_scan(db, merchant, payload.paid_by, totals["total_amount"], final_items, now)
    if duplicate is not None:
        dup_scan, dup_tx = duplicate
        db.rollback()  # drop learned-rule upserts from this repeated request; the first commit saved them
        return {
            "status": "ok",
            "duplicate": True,
            "receipt_scan_id": dup_scan.id,
            "transaction_id": dup_tx.id,
            "totals": totals,
            "saved_rules_count": 0,
            "auto_checked_items": [],
            "message": f"Already saved {merchant} (₪{totals['total_amount']:.2f}) a moment ago, so it was not added twice.",
            "summary": compute_ledger_balance(db),
        }

    # Auto-cross off matching active grocery list items
    checked_off_names: List[str] = []
    if payload.auto_cross_off_groceries:
        matched_ids = {
            int(it["matched_grocery_id"])
            for it in final_items
            if it.get("matched_grocery_id")
        }
        if matched_ids:
            to_check = (
                db.query(GroceryItem)
                .filter(GroceryItem.id.in_(matched_ids), GroceryItem.is_checked == False)
                .all()
            )
            for g in to_check:
                g.is_checked = True
                g.checked_at = now
                g.updated_at = now
                checked_off_names.append(g.name)

    # Record purchase history for Depletion Radar
    for it in final_items:
        if not it.get("is_deposit"):
            record_purchase_event(
                db=db,
                item_name=it.get("normalized_name") or it.get("raw_name"),
                category=it.get("category"),
                amount=it.get("quantity"),
                unit=it.get("unit"),
                source="receipt_scan",
                purchased_by=payload.paid_by,
                purchased_at=bought_at,
            )

    scan = ReceiptScan(
        merchant_name=merchant,
        receipt_type=_clip(payload.receipt_type, 50) or "supermarket",
        paid_by=payload.paid_by,
        total_amount=totals["total_amount"],
        shared_total=totals["shared_50_50_total"],
        mikush_only_total=totals["mikush_100_total"],
        tamir_only_total=totals["tamir_100_total"],
        tamir_final_share=totals["tamir_final_share"],
        mikush_final_share=totals["mikush_final_share"],
        items_json=json.dumps(final_items, ensure_ascii=False),
        auto_checked_items_json=json.dumps(checked_off_names, ensure_ascii=False),
        created_at=now,
    )
    db.add(scan)
    db.flush()

    tx = LedgerTransaction(
        description=f"🧾 {merchant}",
        category="Groceries" if (payload.receipt_type or "supermarket") in ("supermarket", "wolt") else "Utilities",
        paid_by=payload.paid_by,
        total_amount=totals["total_amount"],
        split_rule="ASYMMETRIC_RECEIPT",
        tamir_share=totals["tamir_final_share"],
        mikush_share=totals["mikush_final_share"],
        source_type="receipt_scan",
        receipt_scan_id=scan.id,
        is_settled=False,
        transaction_date=bought_at,
        created_at=now,
    )
    db.add(tx)
    db.commit()
    db.refresh(scan)
    db.refresh(tx)

    return {
        "status": "ok",
        "receipt_scan_id": scan.id,
        "transaction_id": tx.id,
        "totals": totals,
        "saved_rules_count": saved_rules_count,
        "auto_checked_items": checked_off_names,
        "message": (
            f"Committed {merchant} (₪{totals['total_amount']:.2f})"
            + (f" · Crossed off {len(checked_off_names)} grocery item(s)" if checked_off_names else "")
        ),
        "summary": compute_ledger_balance(db),
    }


# ===================== UNIFIED BRAIN DUMP ENDPOINT =====================
def _match_grocery_row_for_checkoff(name: str, matched_id: Optional[int], active_rows: List[GroceryItem]) -> Optional[GroceryItem]:
    if matched_id:
        for row in active_rows:
            if row.id == matched_id:
                return row
    for row in active_rows:
        if item_matches_grocery_name([name], row.name):
            return row
    return None


@receipts_router.post("/api/brain-dump", dependencies=[Depends(require_auth_api)])
async def execute_brain_dump(
    request: Request,
    file: Optional[UploadFile] = File(None),
    text: Optional[str] = Form(None),
    db: Session = Depends(get_db),
):
    """
    Unified Brain Dump bar: accepts JSON text/media, or multipart/form-data containing
    typed text, handwritten list photos (image/*), or recorded voice blobs (audio/*),
    transcribing & executing multi-intent actions in one pass.
    """
    active_user = get_active_profile(request)
    image_bytes: Optional[bytes] = None
    image_mime_type: Optional[str] = None
    audio_bytes: Optional[bytes] = None
    audio_mime_type: Optional[str] = None
    input_text = text

    _reject_oversized_request(request)
    if file is not None:
        raw_bytes = await _read_upload_capped(file)
        clean_mime = normalize_media_mime(file.content_type, file.filename)
        if raw_bytes:
            if clean_mime.startswith("audio/"):
                audio_bytes = raw_bytes
                audio_mime_type = clean_mime
            elif clean_mime.startswith("image/") or not clean_mime:
                image_bytes = raw_bytes
                image_mime_type = clean_mime or "image/jpeg"
            else:
                raise HTTPException(
                    status_code=400,
                    detail=f"Unsupported file type '{clean_mime}'. Upload audio/* or image/*."
                )
    else:
        req_ct = (request.headers.get("content-type") or "").lower()
        body = {}
        if "application/json" in req_ct or input_text is None:
            try:
                body = await request.json()
            except Exception:
                body = {}
        if not isinstance(body, dict):
            body = {}
        input_text = body.get("text") or input_text
        if body.get("audio_base64"):
            audio_bytes = _decode_base64_image(body["audio_base64"])
            audio_mime_type = normalize_media_mime(body.get("mime_type") or "audio/webm") or "audio/webm"
        if body.get("image_base64"):
            decoded = _decode_base64_image(body["image_base64"])
            decoded_mime = normalize_media_mime(body.get("mime_type") or "image/jpeg") or "image/jpeg"
            if decoded_mime.startswith("audio/") and not audio_bytes:
                audio_bytes = decoded
                audio_mime_type = decoded_mime
            else:
                if not decoded_mime.startswith("image/"):
                    raise HTTPException(
                        status_code=415,
                        detail=f"Unsupported file type '{decoded_mime}'. Upload audio/* or image/*.",
                    )
                image_bytes = decoded
                image_mime_type = decoded_mime

    if (not input_text or not input_text.strip()) and not image_bytes and not audio_bytes:
        raise HTTPException(status_code=400, detail="Enter text, record voice audio, or attach a handwritten list photo.")

    active_groceries = _load_active_groceries(db)

    try:
        intents = await run_in_threadpool(
            parse_brain_dump_with_gemini,
            text_input=input_text.strip() if input_text else None,
            image_bytes=image_bytes,
            mime_type=image_mime_type,
            active_profile=active_user,
            active_grocery_items=active_groceries,
            audio_bytes=audio_bytes,
            audio_mime_type=audio_mime_type,
        )
    except GeminiAPIKeyMissingError as e:
        if input_text and input_text.strip():
            intents = parse_brain_dump_locally(
                text_input=input_text.strip(),
                active_profile=active_user,
                active_grocery_items=active_groceries,
            )
        else:
            return JSONResponse(
                status_code=503,
                content={
                    "status": "error",
                    "error_code": "GEMINI_API_KEY_MISSING",
                    "detail": str(e),
                },
            )
    except AINoSpeechDetectedError:
        if input_text and input_text.strip():
            intents = parse_brain_dump_locally(
                text_input=input_text.strip(),
                active_profile=active_user,
                active_grocery_items=active_groceries,
            )
        else:
            return JSONResponse(
                status_code=422,
                content={
                    "status": "error",
                    "error_code": "NO_SPEECH_DETECTED",
                    "detail": "Didn't catch that — try again closer to the mic.",
                },
            )
    except AIRateLimitError as e:
        if input_text and input_text.strip():
            intents = parse_brain_dump_locally(
                text_input=input_text.strip(),
                active_profile=active_user,
                active_grocery_items=active_groceries,
            )
        else:
            return JSONResponse(
                status_code=429,
                content={
                    "status": "error",
                    "error_code": "AI_RATE_LIMITED",
                    "detail": str(e),
                    "retry_after_seconds": e.retry_after_seconds,
                    "providers_tried": e.providers_tried,
                },
            )
    except Exception as e:
        if input_text and input_text.strip():
            intents = parse_brain_dump_locally(
                text_input=input_text.strip(),
                active_profile=active_user,
                active_grocery_items=active_groceries,
            )
        else:
            err_msg = str(e).strip()
            if len(err_msg) > 220:
                err_msg = err_msg[:220] + "..."
            return JSONResponse(
                status_code=502,
                content={
                    "status": "error",
                    "error_code": "GEMINI_PARSE_FAILED",
                    "detail": f"Brain Dump AI error ({type(e).__name__}): {err_msg}",
                },
            )

    now = utc_now()
    active_rows = db.query(GroceryItem).filter(GroceryItem.is_checked == False).all()

    checked_off: List[str] = []
    added_items: List[dict] = []
    logged_expenses: List[dict] = []

    # 1. Execute items_to_check_off
    for ck in intents.get("items_to_check_off", []):
        ck_name = (ck.get("name") or "").strip()
        if not ck_name:
            continue
        matched_row = _match_grocery_row_for_checkoff(ck_name, ck.get("matched_grocery_id"), active_rows)
        if matched_row and not matched_row.is_checked:
            matched_row.is_checked = True
            matched_row.checked_at = now
            matched_row.updated_at = now
            checked_off.append(matched_row.name)
            record_purchase_event(
                db=db,
                item_name=matched_row.name,
                category=matched_row.category,
                amount=matched_row.amount,
                unit=matched_row.unit,
                source="brain_dump",
                purchased_by=active_user,
                purchased_at=now,
            )
        else:
            # Record purchase timestamp even if the item wasn't pre-listed
            checked_off.append(ck_name)
            record_purchase_event(
                db=db,
                item_name=ck_name,
                category=infer_grocery_category(ck_name),
                source="brain_dump",
                purchased_by=active_user,
                purchased_at=now,
            )

    # 2. Execute items_to_add
    for add_it in intents.get("items_to_add", []):
        name = _clip(add_it.get("name"), 255) or ""
        if not name:
            continue
        meta = classify_grocery_metadata(
            name,
            explicit_category=add_it.get("category"),
            explicit_split=add_it.get("default_split"),
        )
        aisle = meta["category"]
        default_split = meta["default_split"]
        typical_days = add_it.get("typical_depletion_days") or meta["typical_depletion_days"]

        existing_checked = (
            db.query(GroceryItem)
            .filter(func.lower(GroceryItem.name) == name.lower(), GroceryItem.is_checked == True)
            .first()
        )
        if existing_checked:
            existing_checked.is_checked = False
            existing_checked.checked_at = None
            existing_checked.category = aisle
            existing_checked.default_split = default_split
            existing_checked.typical_depletion_days = typical_days
            existing_checked.amount = add_it.get("amount") or existing_checked.amount
            existing_checked.unit = _clip(add_it.get("unit"), 30) or existing_checked.unit
            existing_checked.added_by = active_user
            existing_checked.updated_at = now
            added_items.append({
                "name": existing_checked.name,
                "category": aisle,
                "default_split": default_split,
                "typical_depletion_days": typical_days,
            })
        else:
            # Check if already unchecked
            already_open = (
                db.query(GroceryItem)
                .filter(func.lower(GroceryItem.name) == name.lower(), GroceryItem.is_checked == False)
                .first()
            )
            if not already_open:
                new_g = GroceryItem(
                    name=name,
                    amount=add_it.get("amount"),
                    unit=_clip(add_it.get("unit"), 30),
                    category=aisle,
                    default_split=default_split,
                    typical_depletion_days=typical_days,
                    for_member=_normalize_member_name(add_it.get("for_member")),
                    is_checked=False,
                    added_by=active_user,
                    created_at=now,
                    updated_at=now,
                )
                db.add(new_g)
            added_items.append({
                "name": name,
                "category": aisle,
                "default_split": default_split,
                "typical_depletion_days": typical_days,
            })

    # 3. Execute expenses_to_log
    for exp in intents.get("expenses_to_log", []):
        try:
            amt = float(exp.get("amount") or 0.0)
        except (TypeError, ValueError):
            continue  # an unreadable amount is skipped instead of failing the whole Brain Dump
        if not math.isfinite(amt) or amt <= 0:
            continue
        payer = _normalize_member_name(exp.get("paid_by")) or active_user
        split_rule = exp.get("split_rule") if exp.get("split_rule") in ("SHARED_50_50", "MIKUSH_100", "TAMIR_100") else "SHARED_50_50"
        if split_rule == "SHARED_50_50":
            t_share = round(amt / 2.0, 2)
            m_share = round(amt - t_share, 2)
        elif split_rule == "MIKUSH_100":
            t_share, m_share = 0.0, round(amt, 2)
        else:
            t_share, m_share = round(amt, 2), 0.0

        desc = _clip(exp.get("description"), 255) or "Brain Dump Expense"
        cat = _clip(exp.get("category"), 50) or "Groceries"
        tx = LedgerTransaction(
            description=desc,
            category=cat,
            paid_by=payer,
            total_amount=round(amt, 2),
            split_rule=split_rule,
            tamir_share=t_share,
            mikush_share=m_share,
            source_type="brain_dump",
            is_settled=False,
            transaction_date=now,
            created_at=now,
        )
        db.add(tx)
        logged_expenses.append({
            "description": desc,
            "amount": round(amt, 2),
            "category": cat,
            "paid_by": payer,
            "split_rule": split_rule,
        })

    db.commit()

    return {
        "status": "ok",
        "parser_mode": intents.get("parser_mode", "gemini"),
        "provider_used": intents.get("provider_used"),
        "model_used": intents.get("model_used"),
        "transcript": intents.get("transcript") or (input_text.strip() if input_text else None),
        "checked_off": checked_off,
        "added_items": added_items,
        "logged_expenses": logged_expenses,
        "summary_message": intents.get("summary_message") or (
            f"Checked {len(checked_off)} · Added {len(added_items)} · Logged {len(logged_expenses)} expense(s)"
        ),
        "ledger_summary": compute_ledger_balance(db),
    }
