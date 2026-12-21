"""Regression and feature tests for Apartment Hub OPEN-02, OPEN-10, and OPEN-11."""

import datetime
import os
import tempfile

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker

import database
import plants_app
import routers.plants as plants_router_mod
import security
from models.groceries import GroceryItem
from models.meals import Meal, MealIngredient, MealPlan
from models.plants import Plant, PushSubscription, WateringLog


@pytest.fixture
def isolated_env():
    """Creates a throwaway SQLite DB wired into app.dependency_overrides[get_db]."""
    tmp = tempfile.mkdtemp(prefix="apartment_open_")
    db_path = os.path.join(tmp, "open_items.db").replace("\\", "/")
    engine = create_engine(f"sqlite:///{db_path}", connect_args={"check_same_thread": False})
    SessionLocal = sessionmaker(autocommit=False, autoflush=False, bind=engine)
    database.Base.metadata.create_all(bind=engine)

    def _override_get_db():
        db = SessionLocal()
        try:
            yield db
        finally:
            db.close()

    prev = plants_app.app.dependency_overrides.get(database.get_db)
    plants_app.app.dependency_overrides[database.get_db] = _override_get_db
    security.invalidate_session_version_cache()
    try:
        yield SessionLocal, engine
    finally:
        if prev is not None:
            plants_app.app.dependency_overrides[database.get_db] = prev
        else:
            plants_app.app.dependency_overrides.pop(database.get_db, None)
        security.invalidate_session_version_cache()
        engine.dispose()
        try:
            os.remove(os.path.join(tmp, "open_items.db"))
            os.rmdir(tmp)
        except OSError:
            pass


# ===================== OPEN-11: PLANT REMINDER QUIET HOURS =====================
class TestQuietHours:
    def _seed_due_plant_and_sub(self, db):
        plant = Plant(
            name="Monstera",
            location_group="Apartment",
            initial_interval_hours=48.0,
            last_notified_at=None,
        )
        db.add(plant)
        db.flush()
        db.add(
            WateringLog(
                plant_id=plant.id,
                watered_at=datetime.datetime(2026, 1, 10, 0, 0, 0),
                soil_state="ideal",
            )
        )
        sub = PushSubscription(
            endpoint="https://push.example/sub-1",
            p256dh="p256dh-test",
            auth="auth-test",
        )
        db.add(sub)
        db.commit()
        return plant

    def test_israel_winter_and_summer_dst_quiet_boundaries(self, monkeypatch):
        monkeypatch.setenv("REMINDER_TIMEZONE", "Asia/Jerusalem")
        monkeypatch.setenv("REMINDER_QUIET_START", "22:00")
        monkeypatch.setenv("REMINDER_QUIET_END", "08:00")

        # Winter (Jan 15, 2026 -> IST = UTC+2)
        assert plants_router_mod.is_quiet_hours(datetime.datetime(2026, 1, 15, 19, 59)) is False  # 21:59 IST
        assert plants_router_mod.is_quiet_hours(datetime.datetime(2026, 1, 15, 20, 0)) is True    # 22:00 IST
        assert plants_router_mod.is_quiet_hours(datetime.datetime(2026, 1, 16, 1, 0)) is True     # 03:00 IST
        assert plants_router_mod.is_quiet_hours(datetime.datetime(2026, 1, 16, 5, 59)) is True    # 07:59 IST
        assert plants_router_mod.is_quiet_hours(datetime.datetime(2026, 1, 16, 6, 0)) is False    # 08:00 IST

        # Summer (Jul 15, 2026 -> IDT = UTC+3)
        assert plants_router_mod.is_quiet_hours(datetime.datetime(2026, 7, 15, 18, 59)) is False  # 21:59 IDT
        assert plants_router_mod.is_quiet_hours(datetime.datetime(2026, 7, 15, 19, 0)) is True    # 22:00 IDT
        assert plants_router_mod.is_quiet_hours(datetime.datetime(2026, 7, 16, 4, 59)) is True    # 07:59 IDT
        assert plants_router_mod.is_quiet_hours(datetime.datetime(2026, 7, 16, 5, 0)) is False    # 08:00 IDT

    def test_same_day_window_disabled_and_malformed_fallback(self, monkeypatch):
        monkeypatch.setenv("REMINDER_TIMEZONE", "Asia/Jerusalem")

        # Same-day window 13:00-15:00 IST (11:00-13:00 UTC in January)
        monkeypatch.setenv("REMINDER_QUIET_START", "13:00")
        monkeypatch.setenv("REMINDER_QUIET_END", "15:00")
        assert plants_router_mod.is_quiet_hours(datetime.datetime(2026, 1, 15, 10, 59)) is False
        assert plants_router_mod.is_quiet_hours(datetime.datetime(2026, 1, 15, 11, 0)) is True
        assert plants_router_mod.is_quiet_hours(datetime.datetime(2026, 1, 15, 12, 59)) is True
        assert plants_router_mod.is_quiet_hours(datetime.datetime(2026, 1, 15, 13, 0)) is False

        # Explicitly disabled
        monkeypatch.setenv("REMINDER_QUIET_START", "off")
        assert plants_router_mod.is_quiet_hours(datetime.datetime(2026, 1, 16, 1, 0)) is False

        # Equal start & end disables quiet hours
        monkeypatch.setenv("REMINDER_QUIET_START", "22:00")
        monkeypatch.setenv("REMINDER_QUIET_END", "22:00")
        assert plants_router_mod.is_quiet_hours(datetime.datetime(2026, 1, 16, 1, 0)) is False

        # Malformed values fall back cleanly to 22:00-08:00
        monkeypatch.setenv("REMINDER_QUIET_START", "nonsense")
        monkeypatch.setenv("REMINDER_QUIET_END", "99:99")
        assert plants_router_mod.is_quiet_hours(datetime.datetime(2026, 1, 16, 1, 0)) is True

    def test_night_sweep_defers_until_morning_and_keeps_16h_cooldown(self, isolated_env, monkeypatch):
        SessionLocal, _ = isolated_env
        monkeypatch.setenv("REMINDER_TIMEZONE", "Asia/Jerusalem")
        monkeypatch.setenv("REMINDER_QUIET_START", "22:00")
        monkeypatch.setenv("REMINDER_QUIET_END", "08:00")

        sent_calls = []
        monkeypatch.setattr(
            plants_router_mod,
            "send_push_notification",
            lambda sub, title, body, url="/plants", db=None: (sent_calls.append((title, body)) or True),
        )

        db = SessionLocal()
        try:
            plant = self._seed_due_plant_and_sub(db)

            # 03:00 IST (01:00 UTC) -> deferred, no push, last_notified_at untouched
            res_night = plants_router_mod.check_and_notify_due_plants(db, now=datetime.datetime(2026, 1, 15, 1, 0))
            assert res_night["status"] == "quiet_hours"
            assert res_night["sent"] == 0
            assert len(sent_calls) == 0
            db.refresh(plant)
            assert plant.last_notified_at is None

            # 08:00 IST (06:00 UTC) -> fires immediately
            morning = datetime.datetime(2026, 1, 15, 6, 0)
            res_morning = plants_router_mod.check_and_notify_due_plants(db, now=morning)
            assert res_morning == {"status": "sent", "due_count": 1, "sent": 1}
            assert len(sent_calls) == 1
            db.refresh(plant)
            assert plant.last_notified_at == morning

            # 08:30 IST -> blocked by 16h cooldown
            res_soon = plants_router_mod.check_and_notify_due_plants(db, now=datetime.datetime(2026, 1, 15, 6, 30))
            assert res_soon["status"] == "all_hydrated"
            assert len(sent_calls) == 1

            # 01:00 IST next day (17h after morning) -> cooldown expired, but still quiet hours!
            res_next_night = plants_router_mod.check_and_notify_due_plants(db, now=datetime.datetime(2026, 1, 15, 23, 0))
            assert res_next_night["status"] == "quiet_hours"
            assert len(sent_calls) == 1

            # 08:00 IST next morning -> fires again
            res_next_morning = plants_router_mod.check_and_notify_due_plants(db, now=datetime.datetime(2026, 1, 16, 6, 0))
            assert res_next_morning == {"status": "sent", "due_count": 1, "sent": 1}
            assert len(sent_calls) == 2
        finally:
            db.close()

    def test_manual_test_push_works_during_quiet_hours_and_status_reports_schedule(self, isolated_env, monkeypatch):
        SessionLocal, _ = isolated_env
        monkeypatch.setenv("REMINDER_TIMEZONE", "Asia/Jerusalem")
        monkeypatch.setenv("REMINDER_QUIET_START", "00:00")
        monkeypatch.setenv("REMINDER_QUIET_END", "23:59")
        monkeypatch.setattr(plants_router_mod, "send_push_notification", lambda *a, **kw: True)

        db = SessionLocal()
        try:
            self._seed_due_plant_and_sub(db)
        finally:
            db.close()

        client = TestClient(plants_app.app)
        client.cookies.set(security.COOKIE_NAME, security.create_session_token())

        res_test = client.post("/plants/api/notifications/test")
        assert res_test.status_code == 200
        assert "1 device" in res_test.json()["message"]

        res_status = client.get("/plants/api/notifications/status")
        assert res_status.status_code == 200
        body = res_status.json()
        assert body["enabled"] is True
        assert body["quiet_hours"]["enabled"] is True
        assert body["quiet_hours"]["start"] == "00:00"
        assert body["quiet_hours"]["end"] == "23:59"


# ===================== OPEN-02: SERVER-SIDE SESSION REVOCATION =====================
class TestSessionRevocation:
    def test_logout_all_invalidates_existing_and_legacy_cookies_immediately(self, isolated_env):
        # Device A logs in (gets v1 token)
        client_a = TestClient(plants_app.app)
        login_a = client_a.post("/api/auth/login", json={"passcode": security.APP_PASSCODE})
        assert login_a.status_code == 200
        token_v1 = client_a.cookies.get(security.COOKIE_NAME)
        assert token_v1 and token_v1.startswith("v1:")

        # Device B holds a pre-upgrade legacy unversioned cookie (still works while version == 1)
        client_b = TestClient(plants_app.app)
        client_b.cookies.set(security.COOKIE_NAME, security._legacy_token())
        assert client_b.get("/api/auth/status").json()["authenticated"] is True
        assert client_b.get("/api/ledger/summary").status_code == 200

        # Unauthenticated caller cannot revoke sessions
        anon = TestClient(plants_app.app)
        assert anon.post("/api/auth/logout-all").status_code == 401

        # Device A revokes all devices
        rev = client_a.post("/api/auth/logout-all")
        assert rev.status_code == 200
        assert rev.json()["session_version"] == 2

        # Both Device A's saved v1 cookie AND Device B's legacy cookie are immediately rejected
        replay_a = TestClient(plants_app.app)
        replay_a.cookies.set(security.COOKIE_NAME, token_v1)
        assert replay_a.get("/api/auth/status").json()["authenticated"] is False
        assert replay_a.get("/api/ledger/summary").status_code == 401
        assert replay_a.get("/plants", follow_redirects=False).status_code == 302

        assert client_b.get("/api/auth/status").json()["authenticated"] is False
        assert client_b.get("/api/ledger/summary").status_code == 401

        # Fresh login issues a v2 cookie that works; v1 still fails
        login_v2 = client_a.post("/api/auth/login", json={"passcode": security.APP_PASSCODE})
        assert login_v2.status_code == 200
        token_v2 = client_a.cookies.get(security.COOKIE_NAME)
        assert token_v2 and token_v2.startswith("v2:")
        assert client_a.get("/api/ledger/summary").status_code == 200
        assert replay_a.get("/api/ledger/summary").status_code == 401

    def test_auth_status_fails_closed_when_db_unreachable(self, monkeypatch):
        security.invalidate_session_version_cache()
        monkeypatch.setattr(security, "get_session_version", lambda **kw: (_ for _ in ()).throw(RuntimeError("db down")))
        client = TestClient(plants_app.app)
        client.cookies.set(security.COOKIE_NAME, security._token_for_version(1))
        res = client.get("/api/auth/status")
        assert res.status_code == 200
        assert res.json()["authenticated"] is False


# ===================== OPEN-10: REPLACE MODE ON WEEK-TO-GROCERIES EXPORT =====================
class TestMealPlanExportModes:
    def _seed_week_plan(self, db, double_batch=False):
        meal = Meal(title="Shakshuka", prep_time_min=20, created_by="Tamir")
        db.add(meal)
        db.flush()
        db.add_all([
            MealIngredient(meal_id=meal.id, ingredient_name="Onion", amount=3.0, unit="pcs", category="Produce"),
            MealIngredient(meal_id=meal.id, ingredient_name="Olive Oil", amount=None, unit=None, category="Pantry"),
        ])
        db.add(MealPlan(day_of_week="Sunday", meal_id=meal.id, is_leftovers=False, is_double_batch=double_batch))
        db.commit()
        return meal

    def test_default_add_mode_and_idempotent_replace_mode(self, isolated_env):
        SessionLocal, _ = isolated_env
        db = SessionLocal()
        try:
            self._seed_week_plan(db)
            # Pre-existing unrelated item, different-unit item, and unitless item with numeric amount
            db.add_all([
                GroceryItem(name="Dish Soap", amount=1.0, unit="bottle", category="Household", is_checked=False),
                GroceryItem(name="Onion", amount=1.0, unit="kg", category="Produce", is_checked=False),
                GroceryItem(name="Olive Oil", amount=2.0, unit=None, category="Pantry", is_checked=False),
            ])
            db.commit()
        finally:
            db.close()

        client = TestClient(plants_app.app)
        client.cookies.set(security.COOKIE_NAME, security.create_session_token())

        # 1. Empty POST (backward compat) uses 'add' mode: creates Onion 3 pcs
        r1 = client.post("/meals/api/export-to-groceries")
        assert r1.status_code == 200
        assert r1.json()["mode"] == "add"

        # 2. Second 'add' POST sums Onion 3 + 3 = 6 pcs
        r2 = client.post("/meals/api/export-to-groceries", json={"mode": "add"})
        assert r2.status_code == 200
        assert r2.json()["mode"] == "add"

        db = SessionLocal()
        try:
            onion_pcs = db.query(GroceryItem).filter(GroceryItem.name == "Onion", GroceryItem.unit == "pcs").one()
            assert onion_pcs.amount == 6.0
        finally:
            db.close()

        # 3. 'replace' mode resets Onion back to the week's exact planned amount (3.0) and is idempotent
        r3 = client.post("/meals/api/export-to-groceries", json={"mode": "replace"})
        assert r3.status_code == 200
        assert r3.json()["mode"] == "replace"
        assert "replaced" in r3.json()["message"]

        r4 = client.post("/meals/api/export-to-groceries", json={"mode": "replace"})
        assert r4.status_code == 200

        db = SessionLocal()
        try:
            onion_pcs = db.query(GroceryItem).filter(GroceryItem.name == "Onion", GroceryItem.unit == "pcs").one()
            onion_kg = db.query(GroceryItem).filter(GroceryItem.name == "Onion", GroceryItem.unit == "kg").one()
            soap = db.query(GroceryItem).filter(GroceryItem.name == "Dish Soap").one()
            oil = db.query(GroceryItem).filter(GroceryItem.name == "Olive Oil").one()
            assert onion_pcs.amount == 3.0
            assert onion_kg.amount == 1.0      # different unit untouched
            assert soap.amount == 1.0          # unrelated item untouched
            assert oil.amount == 2.0           # amount=None ingredient does not wipe numeric amount

            # Flip to double batch -> replace updates Onion to 6.0 (not 9.0)
            plan = db.query(MealPlan).filter(MealPlan.day_of_week == "Sunday").one()
            plan.is_double_batch = True
            db.commit()
        finally:
            db.close()

        r5 = client.post("/meals/api/export-to-groceries", json={"mode": "replace"})
        assert r5.status_code == 200
        db = SessionLocal()
        try:
            onion_pcs = db.query(GroceryItem).filter(GroceryItem.name == "Onion", GroceryItem.unit == "pcs").one()
            assert onion_pcs.amount == 6.0
        finally:
            db.close()

        # 4. Invalid mode rejected cleanly with 422
        r_bad = client.post("/meals/api/export-to-groceries", json={"mode": "overwrite"})
        assert r_bad.status_code == 422


def test_hub_and_login_templates_contain_new_controls():
    root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    hub = open(os.path.join(root, "templates", "hub.html"), encoding="utf-8").read()
    login = open(os.path.join(root, "templates", "login.html"), encoding="utf-8").read()
    assert 'id="export-week-modal"' in hub
    assert 'name="export-week-mode" value="add" checked' in hub
    assert 'name="export-week-mode" value="replace"' in hub
    assert "isExportingWeekToGroceries" in hub
    assert 'id="btn-logout-all-devices"' in hub
    assert "handleLogoutAllDevices" in hub
    assert "Quiet hours:" in hub
    assert "logged_out" in login
