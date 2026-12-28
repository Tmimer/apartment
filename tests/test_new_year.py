"""Dates around midnight, month ends and New Year: the database holds UTC, the apartment lives in Israel."""
import csv
import datetime
import io
import json
import os
import sys
import tempfile

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker

import database
import plants_app
import security
from models.groceries import GroceryPurchaseHistory
from test_e2e_hub import live_hub_server  # noqa: F401  (fixture for the browser test)


@pytest.fixture
def api():
    fd, path = tempfile.mkstemp(prefix="new_year_", suffix=".db")
    os.close(fd)
    engine = create_engine(f"sqlite:///{path}", connect_args={"check_same_thread": False})
    Session = sessionmaker(bind=engine, autoflush=False, autocommit=False)
    database.Base.metadata.create_all(bind=engine)

    def _db():
        db = Session()
        try:
            yield db
        finally:
            db.close()

    plants_app.app.dependency_overrides[database.get_db] = _db
    security.invalidate_session_version_cache()
    client = TestClient(plants_app.app)
    assert client.post("/api/auth/login", json={"passcode": security.APP_PASSCODE}).status_code == 200
    try:
        yield client
    finally:
        plants_app.app.dependency_overrides.pop(database.get_db, None)
        security.invalidate_session_version_cache()
        engine.dispose()
        os.remove(path)


@pytest.fixture
def clock(monkeypatch):
    """clock(2026, 12, 31, 22, 30) sets the server's UTC time in every router."""
    def _set(*parts):
        now = datetime.datetime(*parts)
        for name, module in list(sys.modules.items()):
            if (name == "database" or name.startswith("routers.")) and hasattr(module, "utc_now"):
                monkeypatch.setattr(module, "utc_now", lambda: now)
    return _set


def _log_expense(api, description, **extra):
    r = api.post("/api/ledger/transactions", json={
        "description": description, "category": "Rent", "paid_by": "Tamir",
        "total_amount": 100, "split_rule": "SHARED_50_50", **extra,
    })
    assert r.status_code == 200, r.text
    return r.json()["transaction"]


def _month_totals(api):
    months = api.get("/api/ledger/breakdown").json()["available_months"]
    return {m["month"]: m["total"] for m in months}


def _exported(api, month):
    text = api.get(f"/api/ledger/export.csv?month={month}").content.decode("utf-8-sig")
    return {row["Description"]: row["Date"] for row in csv.DictReader(io.StringIO(text))}


def test_expense_just_after_new_year_midnight_counts_in_january(api, clock):
    clock(2026, 12, 31, 21, 59)
    _log_expense(api, "23:59 on 31 December")
    clock(2026, 12, 31, 22, 0)
    _log_expense(api, "00:00 on 1 January")
    clock(2026, 12, 31, 23, 59)
    _log_expense(api, "01:59 on 1 January")

    assert _month_totals(api) == {"2026-12": 100.0, "2027-01": 200.0}
    january = api.get("/api/ledger/breakdown?month=2027-01").json()
    assert january["total_spend"] == 200.0
    assert january["available_months"][0]["label"] == "Jan 2027"
    assert _exported(api, "2026-12") == {"23:59 on 31 December": "2026-12-31"}
    assert _exported(api, "2027-01") == {"00:00 on 1 January": "2027-01-01", "01:59 on 1 January": "2027-01-01"}


def test_month_end_in_summer_time_and_on_29_february(api, clock):
    clock(2026, 7, 31, 20, 59)
    _log_expense(api, "23:59 on 31 July")
    clock(2026, 7, 31, 21, 0)
    _log_expense(api, "00:00 on 1 August")
    clock(2028, 2, 29, 12, 0)
    _log_expense(api, "29 February")
    clock(2028, 2, 29, 22, 0)
    _log_expense(api, "00:00 on 1 March")
    assert _month_totals(api) == {"2026-07": 100.0, "2026-08": 100.0, "2028-02": 100.0, "2028-03": 100.0}


def test_expense_date_sent_with_an_offset_keeps_its_moment(api, clock):
    clock(2027, 1, 2, 9, 0)
    _log_expense(api, "late", transaction_date="2026-12-31T23:30:00+02:00")
    _log_expense(api, "early", transaction_date="2026-12-31T22:30:00Z")
    _log_expense(api, "day only", transaction_date="2026-12-31")
    assert _exported(api, "all") == {"late": "2026-12-31", "early": "2027-01-01", "day only": "2026-12-31"}


@pytest.mark.parametrize("timezone", ["Asia/Jerusalem", "America/New_York"])
def test_splitwise_calendar_dates_are_not_shifted(api, monkeypatch, timezone):
    monkeypatch.setenv("REMINDER_TIMEZONE", timezone)
    r = api.post("/api/ledger/import-splitwise", json={"csv_content": (
        "Date,Description,Category,Cost,Currency,Tamir,Mikush\n"
        "2026-12-31,Old year,Groceries,10.00,ILS,5.00,-5.00\n"
        "2027-01-01,New year,Groceries,20.00,ILS,10.00,-10.00\n"
    )})
    assert r.status_code == 200
    assert _month_totals(api) == {"2026-12": 10.0, "2027-01": 20.0}


def test_rescanned_receipt_warning_names_the_local_day(api, clock):
    text = "Corner Shop\nMilk 7.50\nBread 12.90"
    clock(2026, 12, 31, 22, 30)
    items = api.post("/api/receipts/parse", json={"receipt_text": text}).json()["items"]
    r = api.post("/api/receipts/commit", json={"merchant_name": "Corner Shop", "paid_by": "Tamir", "items": items})
    assert r.status_code == 200, r.text
    clock(2027, 1, 3, 9, 0)
    warnings = api.post("/api/receipts/parse", json={"receipt_text": text}).json()["warnings"]
    assert any("already added on 01/01/2027" in w for w in warnings), warnings


def _commit(api, name, **extra):
    r = api.post("/api/receipts/commit", json={
        "merchant_name": name, "paid_by": "Tamir", "items": [{"name": "Milk", "net_price": 100, "split_rule": "SHARED_50_50"}], **extra,
    })
    assert r.status_code == 200, r.text
    return r.json()


def test_receipt_from_december_added_in_january_counts_in_december(api, clock):
    clock(2027, 1, 2, 9, 0)
    _commit(api, "party", purchase_date="2026-12-31")
    _commit(api, "today", purchase_date="2027-01-02")
    summary = _commit(api, "no date")["summary"]
    assert _month_totals(api) == {"2026-12": 100.0, "2027-01": 200.0}
    assert _exported(api, "all") == {"🧾 party": "2026-12-31", "🧾 today": "2027-01-02", "🧾 no date": "2027-01-02"}
    # Who owes whom does not depend on the date
    assert summary["net_balance"] == 150.0


@pytest.mark.parametrize("day", ["2027-01-03", "", None])
def test_no_date_or_tomorrow_on_a_phone_further_east_means_now(api, clock, day):
    clock(2027, 1, 2, 9, 0)
    _commit(api, "now", purchase_date=day)
    _log_expense(api, "expense", transaction_date=day)
    assert _exported(api, "all") == {"🧾 now": "2027-01-02", "expense": "2027-01-02"}


@pytest.mark.parametrize("wrong", ["2027-01-04", "2025-12-31", "0026-12-27", "2027-02-29", "yesterday"])
def test_impossible_purchase_dates_are_refused_and_nothing_is_saved(api, clock, wrong):
    clock(2027, 1, 2, 9, 0)
    r = api.post("/api/receipts/commit", json={
        "merchant_name": "odd", "paid_by": "Tamir", "purchase_date": wrong,
        "items": [{"name": "Milk", "net_price": 100, "split_rule": "SHARED_50_50"}],
    })
    assert r.status_code == 422, r.text
    assert _exported(api, "all") == {}


def test_expense_in_the_year_26_is_refused(api):
    r = api.post("/api/ledger/transactions", json={
        "description": "typed 27/12/26", "category": "Rent", "paid_by": "Tamir", "total_amount": 100,
        "split_rule": "SHARED_50_50", "transaction_date": "0026-12-27",
    })
    assert r.status_code == 422, r.text
    assert _exported(api, "all") == {}


def test_both_forms_agree_on_the_day_on_a_phone_abroad(api, clock):
    clock(2027, 1, 1, 1, 0)  # 20:00 on 31 December in New York, 03:00 on 1 January in Israel
    _commit(api, "receipt", purchase_date="2026-12-31")
    _log_expense(api, "expense", transaction_date="2026-12-31")
    assert _exported(api, "all") == {"🧾 receipt": "2026-12-31", "expense": "2026-12-31"}


def test_the_running_low_history_gets_the_purchase_day(api, clock):
    clock(2027, 1, 20, 9, 0)
    _commit(api, "late", purchase_date="2026-12-31")
    db = next(plants_app.app.dependency_overrides[database.get_db]())
    assert [row.purchased_at.date().isoformat() for row in db.query(GroceryPurchaseHistory).all()] == ["2026-12-31"]
    db.close()


def test_new_year_night_offers_the_local_day(api, clock):
    clock(2026, 12, 31, 22, 30)  # 00:30 on 1 January
    _commit(api, "first of the year", purchase_date="2027-01-01")
    _commit(api, "yesterday", purchase_date="2026-12-31")
    assert _exported(api, "all") == {"🧾 first of the year": "2027-01-01", "🧾 yesterday": "2026-12-31"}


@pytest.mark.parametrize("line, offered", [
    ("תאריך: 31/12/2026", "2026-12-31"), ("31.12.26 18:45", "2026-12-31"), ("18:45 31/12/26", "2026-12-31"), ("Date 2026-12-31", "2026-12-31"),
    ("תאריך הדפסה: 31/12/2026", "2026-12-31"), ("שעה: 18:45 תאריך: 31/12/2026", "2026-12-31"), ("בתאריך 31/12/2026", "2026-12-31"),
    ("\u200f31/12/2026", "2026-12-31"), ("תאריך עסקה: 31/12/26 18:45", "2026-12-31"), ("31/12/2026, 18:45", "2026-12-31"),
    ("31/12/2026 18:45 קופה 3", "2026-12-31"),
    ("תאריך: 31/12/2025", None), ("תאריך: 03/01/2027", None),
])
def test_date_line_in_pasted_text_is_the_date_and_not_an_item(api, clock, line, offered):
    clock(2027, 1, 2, 9, 0)
    parsed = api.post("/api/receipts/parse", json={"receipt_text": f"Corner Shop\n{line}\nMilk 7.50"}).json()
    assert parsed["receipt_date"] == offered
    assert parsed["totals"]["total_amount"] == 7.5


def test_an_item_that_only_looks_a_bit_like_a_date_stays_an_item(api):
    parsed = api.post("/api/receipts/parse", json={"receipt_text": "Corner Shop\nMilk 3% 7.50\nBeer 12/6 24.90\n45.13.26 9.90\n1.5.10 9.90\nקבלה 31/12/26 45.90\nDate syrup 12.00"}).json()
    assert parsed["totals"]["total_amount"] == 110.1
    assert parsed["receipt_date"] is None


def test_plant_chart_labels_use_the_local_day(api, clock):
    clock(2026, 12, 31, 22, 30)
    plant = api.post("/plants/api/plants", json={"name": "Fern"}).json()
    for watered_at in ("2026-12-28T22:30:00Z", "2026-12-31T22:30:00Z"):
        r = api.post(f"/plants/api/water/{plant['id']}", json={"soil_state": "ideal", "watered_at": watered_at})
        assert r.status_code == 200, r.text
    chart = api.get(f"/plants/api/plants/{plant['id']}").json()["sparkline"]
    assert [point["watered_at"] for point in chart] == ["Jan 01"]


def test_hub_shows_server_times_on_the_phone_clock(live_hub_server):  # noqa: F811
    from playwright.sync_api import expect, sync_playwright

    base_url, _ = live_hub_server
    new_year = "2025-12-31T22:30:00"  # 00:30 on 1 January in Israel; the server sends UTC without a "Z"

    with sync_playwright() as p:
        try:
            browser = p.chromium.launch(headless=True)
        except Exception as exc:
            if "Executable doesn't exist" in str(exc) or "playwright install" in str(exc):
                pytest.skip("Playwright Chromium browser not installed")
            raise
        # The service worker would fetch the API itself, past page.route() below
        context = browser.new_context(timezone_id="Asia/Jerusalem", locale="en-US", service_workers="block")
        page = context.new_page()
        assert page.request.post(f"{base_url}/api/auth/login", data={"passcode": "apartment123"}).status == 200

        plant_id = page.request.post(f"{base_url}/plants/api/plants", data={"name": "Fern"}).json()["id"]
        page.request.post(f"{base_url}/plants/api/water/{plant_id}", data={"soil_state": "ideal", "watered_at": new_year + "Z"})
        page.request.post(f"{base_url}/api/ledger/transactions", data={
            "description": "Rent", "category": "Rent", "paid_by": "Tamir", "total_amount": 100, "split_rule": "SHARED_50_50",
        })
        page.request.post(f"{base_url}/api/ledger/settle", data={"settled_by": "Tamir"})
        task_id = page.request.get(f"{base_url}/maintenance/api/tasks").json()["tasks"][0]["id"]
        page.request.post(f"{base_url}/maintenance/api/complete/{task_id}")

        # The settle-up and the task happened "now", so move them to New Year's night on the way to the page
        def _at_new_year(route):
            body = route.fetch().json()
            for row in body.get("settlement_history", []):
                row["settled_at"] = new_year
            for row in body.get("tasks", []):
                row["due_date"] = new_year
            route.fulfill(status=200, content_type="application/json", body=json.dumps(body))

        page.route("**/api/ledger/summary", _at_new_year)
        page.route("**/maintenance/api/tasks", _at_new_year)

        page.goto(f"{base_url}/ledger", wait_until="networkidle")
        expect(page.locator("#settlement-history-list")).to_contain_text("2026-01-01")
        page.locator("#nav-btn-maintenance").click()
        expect(page.locator(f"#maintenance-card-{task_id}")).to_contain_text("Due Jan 1")
        page.evaluate(f"openHistoryModal({plant_id})")
        expect(page.locator("#history-items-list .history-date").first).to_contain_text("Jan 1, 12:30 AM")
        browser.close()


def test_hub_date_fields(live_hub_server):  # noqa: F811
    """An expense can be given an earlier day, and a pasted receipt brings its own."""
    from playwright.sync_api import expect, sync_playwright

    base_url, _ = live_hub_server
    israel = datetime.timezone(datetime.timedelta(hours=2))
    today = datetime.datetime.now(datetime.timezone.utc).astimezone(israel).date()
    earlier = today - datetime.timedelta(days=40)

    with sync_playwright() as p:
        try:
            browser = p.chromium.launch(headless=True)
        except Exception as exc:
            if "Executable doesn't exist" in str(exc) or "playwright install" in str(exc):
                pytest.skip("Playwright Chromium browser not installed")
            raise
        context = browser.new_context(timezone_id="Asia/Jerusalem", locale="en-US", service_workers="block", viewport={"width": 390, "height": 844})
        page = context.new_page()
        assert page.request.post(f"{base_url}/api/auth/login", data={"passcode": "apartment123"}).status == 200
        page.goto(f"{base_url}/ledger", wait_until="networkidle")

        page.evaluate("openAddExpenseModal('Other')")
        assert page.input_value("#tx-input-date") == page.evaluate("localToday()")
        # Every field ends inside a phone's screen, also with the longest category
        page.select_option("#tx-input-category", "Date Night / Takeout")
        assert page.evaluate("Math.max(...[...document.querySelectorAll('#ledger-expense-modal .form-control')].map(e => e.getBoundingClientRect().right))") <= 390
        page.fill("#tx-input-desc", "Cash, long ago")
        page.fill("#tx-input-amount", "31")
        # Typed on a keyboard: a two-digit year is the year 26, and a date without its year is no date at all
        told = []
        page.on("dialog", lambda d: (told.append(d.message), d.accept()))
        page.fill("#tx-input-date", "0026-12-27")
        page.evaluate("submitLedgerExpense()")
        page.fill("#tx-input-date", "")
        page.focus("#tx-input-date")
        page.keyboard.type("1227")
        page.evaluate("submitLedgerExpense()")
        assert len(told) == 2 and all("full year" in t for t in told), told
        expect(page.locator("#ledger-expense-modal")).to_be_visible()
        page.fill("#tx-input-date", earlier.isoformat())
        page.evaluate("submitLedgerExpense()")
        expect(page.locator("#ledger-expense-modal")).not_to_be_visible()

        page.evaluate("openModal('receipt-scanner-modal')")
        page.evaluate("""(text) => { document.getElementById('receipt-text-input').value = text; return parseReceiptTextFromModal(); }""",
                      f"Corner Shop\n{earlier.strftime('%d/%m/%Y')}\nMilk 7.50")
        expect(page.locator("#receipt-date")).to_be_visible()
        assert page.input_value("#receipt-date") == earlier.isoformat()
        page.evaluate("commitReviewedReceipt()")
        expect(page.locator("#receipt-scanner-modal")).not_to_be_visible()

        rows = list(csv.DictReader(io.StringIO(page.request.get(f"{base_url}/api/ledger/export.csv?month=all").body().decode("utf-8-sig"))))
        dates = {r["Description"]: r["Date"] for r in rows}
        assert dates["Cash, long ago"] == earlier.isoformat()
        assert dates["🧾 Corner Shop"] == earlier.isoformat()
        browser.close()


def _import_csv(api, *rows):
    lines = "".join(f"{day},{name},Food,{cost},ILS,{cost / 2},-{cost / 2}\n" for day, name, cost in rows)
    r = api.post("/api/ledger/import-splitwise", json={"csv_content": "Date,Description,Category,Cost,Currency,Tamir,Mikush\n" + lines})
    assert r.status_code == 200, r.text
    return r.json()


@pytest.mark.parametrize("days, expected", [
    (["01/02/2027", "31/01/2027"], ["2027-02-01", "2027-01-31"]),  # saved by an Israeli Excel
    (["02/01/2027", "01/31/2027"], ["2027-02-01", "2027-01-31"]),  # saved by an American one
    (["1/2/27", "3/2/27"], ["2027-02-01", "2027-02-03"]),  # nothing gives the order away: day first
    (["1.2.2027", "31-12-2026"], ["2027-02-01", "2026-12-31"]),
    (["2027-02-01", "2027-02-01 18:45:00"], ["2027-02-01", "2027-02-01"]),
])
def test_splitwise_file_saved_by_excel_keeps_its_days(api, days, expected):
    assert _import_csv(api, (days[0], "first", 10), (days[1], "second", 20))["imported_count"] == 2
    assert _exported(api, "all") == dict(zip(("first", "second"), expected))


def test_splitwise_rows_without_a_readable_date_are_named_not_saved_as_today(api):
    r = _import_csv(api, ("2027-02-01", "fine", 10), ("yesterday", "vague", 20), ("", "empty", 30), ("31/02/2027", "impossible", 40), ("0026-12-31", "old", 50))
    assert r["imported_count"] == 1 and _exported(api, "all") == {"fine": "2027-02-01"}
    assert r["skipped_unreadable_date"] == ["vague (yesterday)", "empty (no date)", "impossible (31/02/2027)", "old (0026-12-31)"]
    assert "add them by hand: vague (yesterday)" in r["message"]


def test_the_same_splitwise_file_saved_again_by_excel_adds_nothing(api):
    assert _import_csv(api, ("2026-12-31", "rent", 100), ("2027-01-02", "milk", 10))["imported_count"] == 2
    again = _import_csv(api, ("31/12/2026", "rent", 100), ("02/01/2027", "milk", 10), ("03/01/2027", "bread", 12))
    assert (again["imported_count"], again["skipped_duplicates"]) == (1, 2)


def test_rows_imported_before_with_a_slash_date_are_still_known(api):
    import hashlib
    from models.ledger import LedgerTransaction
    db = next(plants_app.app.dependency_overrides[database.get_db]())
    db.add(LedgerTransaction(
        description="rent", category="Food", paid_by="Tamir", total_amount=100, split_rule="SHARED_50_50", tamir_share=50,
        mikush_share=50, source_type="splitwise_csv", is_settled=False, transaction_date=datetime.datetime(2026, 12, 31),
        external_hash=hashlib.sha256("31/12/2026|rent|100.00|50.00|-50.00".encode()).hexdigest(),
    ))
    db.commit(); db.close()
    assert _import_csv(api, ("31/12/2026", "rent", 100))["skipped_duplicates"] == 1
