"""Money-logic invariants: splits, rounding, running balance, settle-up, deletes and receipt math."""
import os
import random
import tempfile

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker

from database import Base, get_db
from models.groceries import GroceryItem, GroceryPurchaseHistory
from models.ledger import LedgerSettlement, LedgerTransaction, ReceiptScan
from plants_app import app
from security import COOKIE_NAME, create_session_token
from services.gemini_service import calculate_receipt_totals, process_and_enrich_receipt_items


@pytest.fixture(scope="module")
def api():
    fd, path = tempfile.mkstemp(prefix="money_", suffix=".db")
    os.close(fd)
    eng = create_engine(f"sqlite:///{path}", connect_args={"check_same_thread": False})
    Session = sessionmaker(bind=eng, autoflush=False, autocommit=False)
    Base.metadata.create_all(bind=eng)

    def _db():
        db = Session()
        try:
            yield db
        finally:
            db.close()

    app.dependency_overrides[get_db] = _db
    with TestClient(app) as c:
        c.cookies.set(COOKIE_NAME, create_session_token())
        c.Session = Session
        yield c
    app.dependency_overrides.clear()
    eng.dispose()
    try:
        os.remove(path)
    except OSError:
        pass


@pytest.fixture(autouse=True)
def _clean(api):
    db = api.Session()
    for model in (LedgerTransaction, LedgerSettlement, ReceiptScan, GroceryPurchaseHistory, GroceryItem):
        db.query(model).delete()
    db.commit()
    db.close()
    yield


def _add(api, amount, paid_by="Tamir", split="SHARED_50_50", **extra):
    r = api.post("/api/ledger/transactions", json={"description": "t", "total_amount": amount, "paid_by": paid_by, "split_rule": split, **extra})
    assert r.status_code == 200, r.text
    return r.json()["transaction"]


def _expected_balance(txs):
    """Independent re-computation: positive = Mikush owes Tamir."""
    bal = 0.0
    for tx in txs:
        if tx["paid_by"] == "Tamir":
            bal += tx["mikush_share"]
        else:
            bal -= tx["tamir_share"]
    return round(bal, 2)


def _summary(api):
    r = api.get("/api/ledger/summary")
    assert r.status_code == 200
    return r.json()


# ---------- splits always add up to the total ----------
@pytest.mark.parametrize("amount", [0.01, 0.03, 0.05, 1.01, 10.01, 33.33, 99.99, 12345.67])
def test_shared_split_shares_add_up_exactly(api, amount):
    tx = _add(api, amount)
    assert round(tx["tamir_share"] + tx["mikush_share"], 2) == round(amount, 2)
    assert abs(tx["tamir_share"] - tx["mikush_share"]) <= 0.011


@pytest.mark.parametrize("split,tamir,mikush", [("MIKUSH_100", 0.0, 80.0), ("TAMIR_100", 80.0, 0.0)])
def test_full_owner_splits(api, split, tamir, mikush):
    tx = _add(api, 80, split=split)
    assert (tx["tamir_share"], tx["mikush_share"]) == (tamir, mikush)


def test_amounts_are_rounded_to_agorot(api):
    tx = _add(api, 10.006)
    assert tx["total_amount"] == 10.01
    assert round(tx["tamir_share"] + tx["mikush_share"], 2) == 10.01


@pytest.mark.parametrize("amount", [0, -5])
def test_zero_and_negative_amounts_are_rejected(api, amount):
    r = api.post("/api/ledger/transactions", json={"description": "t", "total_amount": amount, "paid_by": "Tamir"})
    assert r.status_code == 422


# ---------- running balance ----------
def test_running_balance_matches_independent_computation_for_random_history(api):
    rng = random.Random(20261221)
    created = []
    for _ in range(60):
        split = rng.choice(["SHARED_50_50", "SHARED_50_50", "MIKUSH_100", "TAMIR_100"])
        created.append(_add(api, round(rng.uniform(0.01, 900), 2), paid_by=rng.choice(["Tamir", "Mikush"]), split=split))
    s = _summary(api)
    assert s["net_balance"] == _expected_balance(created)
    assert s["unsettled_count"] == 60
    assert s["total_unsettled_spend"] == round(sum(t["total_amount"] for t in created), 2)


def test_each_person_paying_the_same_shared_bill_cancels_out(api):
    _add(api, 100, paid_by="Tamir")
    _add(api, 100, paid_by="Mikush")
    s = _summary(api)
    assert s["net_balance"] == 0.0 and s["status"] == "settled"


def test_headline_direction(api):
    _add(api, 100, paid_by="Mikush")
    s = _summary(api)
    assert s["net_balance"] == -50.0
    assert (s["debtor"], s["creditor"]) == ("Tamir", "Mikush")
    assert s["headline"] == "Tamir owes Mikush ₪50.00"


# ---------- settle-up ----------
def test_full_settle_zeroes_balance_and_archives_everything(api):
    _add(api, 100, paid_by="Tamir")
    _add(api, 30, paid_by="Mikush", split="TAMIR_100")
    r = api.post("/api/ledger/settle", json={})
    assert r.status_code == 200
    body = r.json()
    assert body["is_full_settlement"] is True
    assert (body["payer"], body["payee"], body["settled_amount"]) == ("Mikush", "Tamir", 20.0)
    s = _summary(api)
    assert s["net_balance"] == 0.0 and s["unsettled_count"] == 0
    assert s["settlement_history"][0]["archived_count"] == 2
    # Settling again is refused, and archived rows can't be deleted
    assert api.post("/api/ledger/settle", json={}).status_code == 400
    archived_id = s["settlement_history"][0]["archived_transactions"][0]["id"]
    assert api.delete(f"/api/ledger/transactions/{archived_id}").status_code == 400


def test_partial_settle_reduces_balance_by_exact_amount(api):
    _add(api, 200, paid_by="Tamir")  # Mikush owes 100
    r = api.post("/api/ledger/settle", json={"amount": 30.55})
    assert r.status_code == 200
    assert r.json()["balance_after"] == 69.45
    assert _summary(api)["net_balance"] == 69.45
    # Second partial in the other direction-of-debt case
    _add(api, 400, paid_by="Mikush")  # Tamir now owes 200 - 69.45 = 130.55
    assert _summary(api)["net_balance"] == -130.55
    r = api.post("/api/ledger/settle", json={"amount": 30.55})
    assert (r.json()["payer"], r.json()["balance_after"]) == ("Tamir", -100.0)
    assert _summary(api)["net_balance"] == -100.0


def test_partial_amount_at_or_above_balance_becomes_full_settlement(api):
    _add(api, 50, paid_by="Tamir")
    r = api.post("/api/ledger/settle", json={"amount": 999})
    assert r.json()["is_full_settlement"] is True and r.json()["settled_amount"] == 25.0
    assert _summary(api)["net_balance"] == 0.0


@pytest.mark.parametrize("amount", [0, -10])
def test_partial_settle_rejects_non_positive_amount(api, amount):
    _add(api, 50, paid_by="Tamir")
    assert api.post("/api/ledger/settle", json={"amount": amount}).status_code == 400
    assert _summary(api)["net_balance"] == 25.0


def test_deleting_expense_after_partial_settle_reflects_overpayment(api):
    tx = _add(api, 100, paid_by="Tamir")  # Mikush owes 50
    api.post("/api/ledger/settle", json={"amount": 20})
    assert _summary(api)["net_balance"] == 30.0
    assert api.delete(f"/api/ledger/transactions/{tx['id']}").status_code == 200
    # Mikush already paid 20 for an expense that no longer exists: Tamir owes her 20
    assert _summary(api)["net_balance"] == -20.0


# ---------- starting balance ----------
def test_starting_balance_replace_and_adjust(api):
    api.post("/api/ledger/initial-balance", json={"ahead_user": "Tamir", "amount": 120})
    assert _summary(api)["net_balance"] == 120.0
    api.post("/api/ledger/initial-balance", json={"ahead_user": "Mikush", "amount": 40})  # replaces
    assert _summary(api)["net_balance"] == -40.0
    api.post("/api/ledger/initial-balance", json={"ahead_user": "Tamir", "amount": 15, "mode": "add_adjustment"})
    assert _summary(api)["net_balance"] == -25.0
    api.post("/api/ledger/initial-balance", json={"ahead_user": "Tamir", "amount": 0})  # clears starting rows
    assert _summary(api)["net_balance"] == 0.0


# ---------- receipt math ----------
def test_receipt_totals_shares_always_add_up():
    rng = random.Random(7)
    for _ in range(300):
        items = [
            {"net_price": round(rng.uniform(0.01, 60), 2), "split_rule": rng.choice(["SHARED_50_50", "MIKUSH_100", "TAMIR_100"])}
            for _ in range(rng.randint(1, 25))
        ]
        t = calculate_receipt_totals(items, paid_by=rng.choice(["Tamir", "Mikush"]))
        assert round(t["tamir_final_share"] + t["mikush_final_share"], 2) == t["total_amount"]
        assert t["total_amount"] == round(sum(i["net_price"] for i in items), 2)


def test_next_line_discount_is_subtracted_from_parent_and_never_goes_negative():
    items = process_and_enrich_receipt_items([
        {"raw_name": "שוקולד", "gross_price": 12.90, "net_price": 12.90},
        {"raw_name": "מבצע 1+1", "gross_price": -4.90, "net_price": -4.90},
        {"raw_name": "קפה", "gross_price": 5.00, "net_price": 5.00},
        {"raw_name": "הנחה", "gross_price": -9.00, "net_price": -9.00},
    ])
    assert [i["net_price"] for i in items] == [8.0, 0.0]
    assert items[0]["discount_amount"] == 4.9


def test_weighted_produce_price_is_quantity_times_unit_price():
    items = process_and_enrich_receipt_items([{"raw_name": "עגבניות", "quantity": 0.645, "unit_price": 12.90}])
    assert items[0]["gross_price"] == 8.32 and items[0]["net_price"] == 8.32
    assert items[0]["unit"] == "kg"


def test_committed_receipt_ledger_shares_add_up_and_match_preview(api):
    items = [
        {"raw_name": "חלב 3%", "gross_price": 6.90, "net_price": 6.90},
        {"raw_name": "עגבניות שרי", "gross_price": 9.97, "net_price": 9.97},
        {"raw_name": "לחם", "gross_price": 7.03, "net_price": 7.03},
    ]
    preview = api.post("/api/receipts/recalculate", json={"paid_by": "Mikush", "items": items}).json()["totals"]  # items without split_rule count as shared
    r = api.post("/api/receipts/commit", json={"merchant_name": "Shop", "paid_by": "Mikush", "items": items})
    assert r.status_code == 200
    db = api.Session()
    try:
        tx = db.query(LedgerTransaction).one()
        assert round(tx.tamir_share + tx.mikush_share, 2) == round(tx.total_amount, 2) == 23.90
    finally:
        db.close()
    assert preview["total_amount"] == 23.90
    # Mikush paid: Tamir owes his half of the shared staples (6.90 + 7.03 = 13.93, half = 6.96 or 6.97)
    assert _summary(api)["net_balance"] == -r.json()["totals"]["tamir_final_share"]


def test_deposit_follows_the_beverage_owner_after_flip():
    items = [
        {"raw_name": "קולה", "split_rule": "TAMIR_100", "user_flipped": True, "net_price": 7.5},
        {"raw_name": "פיקדון", "is_deposit": True, "split_rule": "SHARED_50_50", "net_price": 0.3},
    ]
    from routers.receipts import ReceiptRecalculatePayload, recalculate_receipt_preview

    out = recalculate_receipt_preview(ReceiptRecalculatePayload(paid_by="Tamir", items=items))
    assert out["items"][1]["split_rule"] == "TAMIR_100"
    assert out["totals"]["tamir_100_total"] == 7.8


# ---------- brain dump expenses ----------
@pytest.mark.parametrize("split,tamir,mikush", [("SHARED_50_50", 22.5, 22.5), ("MIKUSH_100", 0.0, 45.0), ("TAMIR_100", 45.0, 0.0)])
def test_brain_dump_expense_split_rules(api, monkeypatch, split, tamir, mikush):
    import routers.receipts as receipts_router

    monkeypatch.setattr(receipts_router, "parse_brain_dump_with_gemini", lambda **kw: {
        "items_to_add": [], "items_to_check_off": [], "summary_message": "", "parser_mode": "gemini",
        "expenses_to_log": [{"description": "x", "amount": 45, "paid_by": "Tamir", "split_rule": split}],
    })
    assert api.post("/api/brain-dump", json={"text": "x"}).status_code == 200
    db = api.Session()
    try:
        tx = db.query(LedgerTransaction).one()
        assert (tx.tamir_share, tx.mikush_share) == (tamir, mikush)
    finally:
        db.close()


@pytest.mark.parametrize("amount", [0, -20, "abc", None])
def test_brain_dump_ignores_non_positive_or_garbage_amounts(api, monkeypatch, amount):
    import routers.receipts as receipts_router

    monkeypatch.setattr(receipts_router, "parse_brain_dump_with_gemini", lambda **kw: {
        "items_to_add": [], "items_to_check_off": [], "summary_message": "", "parser_mode": "gemini",
        "expenses_to_log": [{"description": "x", "amount": amount, "paid_by": "Tamir"}],
    })
    r = api.post("/api/brain-dump", json={"text": "x"})
    assert r.status_code == 200
    assert r.json()["logged_expenses"] == []


def test_items_without_split_rule_are_counted_as_shared():
    t = calculate_receipt_totals([{"net_price": 10.0}, {"net_price": 4.0, "split_rule": "bogus"}, {"net_price": 6.0, "split_rule": "MIKUSH_100"}])
    assert (t["total_amount"], t["shared_50_50_total"], t["mikush_100_total"]) == (20.0, 14.0, 6.0)
