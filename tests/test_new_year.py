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


def test_expense_date_sent_with_an_offset_keeps_its_moment(api):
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
