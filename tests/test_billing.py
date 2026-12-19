"""Оплата клиентов: начисления по месяцам, платежи, выписка; кто что видит."""

import sys
from datetime import date
from pathlib import Path

import pytest

from track_seeds.server.auth import AccountStore
from track_seeds.server.billing import Billing, BillingError

sys.path.insert(0, str(Path(__file__).parent))
from test_access import ADMIN_PW, OUTSIDE, browser, login, site  # noqa: F401 — site: фикстура
from test_server import video  # noqa: F401 — фикстура для site

DEC3 = date(2026, 12, 3)


@pytest.fixture
def ledger(tmp_path):
    accounts = AccountStore(tmp_path)
    client = accounts.create_user("vladelec", "Владелец", "Seeds-2026!")
    billing = Billing(accounts.path)
    yield billing, client["id"], accounts
    billing.close()
    accounts.close()


def test_months_are_charged_and_paid_oldest_first(ledger):
    billing, uid, _ = ledger
    billing.configure(uid, start="2026-10", due_day=10, price=5000)
    billing.add_payment(uid, date(2026, 10, 5), 5000, "перевод")
    s = billing.statement(uid, DEC3)
    assert [(m["month"], m["charged"], m["paid"], m["status"]) for m in s["months"]] == [
        ("2026-12", 5000, 0, "due"),  # до 10 декабря ещё не просрочен
        ("2026-11", 5000, 0, "overdue"),
        ("2026-10", 5000, 5000, "paid"),
    ]
    assert s["due"] == 10000 and s["overdue"] == 5000 and s["due_date"] == "2026-11-10" and s["credit"] == 0
    assert s["paid_until"] is None and s["next"] == {"month": "2027-01", "amount": 5000, "due": "2027-01-10"}

    # часть суммы — гасит самый старый долг
    billing.add_payment(uid, date(2026, 12, 2), 7500)
    s = billing.statement(uid, DEC3)
    assert [(m["paid"], m["status"]) for m in s["months"]] == [(2500, "due"), (5000, "paid"), (5000, "paid")]
    assert s["due"] == 2500 and s["overdue"] == 0 and s["due_date"] == "2026-12-10"


def test_price_change_keeps_old_months_and_prepayment_covers_ahead(ledger):
    billing, uid, _ = ledger
    billing.configure(uid, start="2026-10", due_day=10, price=5000)
    billing.configure(uid, start="2026-10", due_day=10, price=6000, price_from="2026-12")
    billing.add_payment(uid, date(2026, 12, 1), 30000)
    s = billing.statement(uid, DEC3)
    assert [m["charged"] for m in s["months"]] == [6000, 5000, 5000]
    assert s["price"] == 6000 and s["due"] == 0 and s["credit"] == 14000
    assert s["paid_until"] == "2027-02"  # 14 000 — ещё два месяца по 6 000
    assert [p["month"] for p in s["prices"]] == ["2026-10", "2026-12"]


def test_start_in_the_future_and_kopecks(ledger):
    billing, uid, _ = ledger
    billing.configure(uid, start="2027-01", due_day=28, price=4999.5)
    s = billing.statement(uid, DEC3)
    assert s["months"] == [] and s["due"] == 0 and s["next"] == {"month": "2027-01", "amount": 4999.5, "due": "2027-01-28"}


def test_wrong_input_is_refused(ledger):
    billing, uid, _ = ledger
    with pytest.raises(BillingError, match="цену"):
        billing.configure(uid, start="2026-12", due_day=10)
    for kwargs in ({"start": "2026-13", "due_day": 10, "price": 1}, {"start": "2026-12", "due_day": 31, "price": 1},
                   {"start": "2026-12", "due_day": 10, "price": -5}):
        with pytest.raises(BillingError):
            billing.configure(uid, **kwargs)
    with pytest.raises(BillingError, match="цену"):
        billing.add_payment(uid, DEC3, 100)
    billing.configure(uid, start="2026-12", due_day=10, price=5000)
    with pytest.raises(BillingError):
        billing.add_payment(uid, DEC3, 0)
    with pytest.raises(BillingError, match="будущего"):
        billing.add_payment(uid, date(2099, 1, 1), 100)


def test_deleting_the_client_deletes_the_history(ledger):
    billing, uid, accounts = ledger
    billing.configure(uid, start="2026-12", due_day=10, price=5000)
    billing.add_payment(uid, DEC3, 5000)
    accounts.delete_user(uid)
    assert billing.statement(uid) is None and billing._rows("SELECT * FROM payments") == []


def test_owner_account_with_billing_before_first_sign_in(site):  # noqa: F811 — фикстура из test_access
    app, _ = site
    admin = browser(app)
    login(admin, "admin", ADMIN_PW)
    created = admin.post("/api/admin/users", json={"name": "Владелец мельниц", "username": "vladelec"})
    assert created.status_code == 200, created.text
    uid, code = created.json()["user"]["id"], created.json()["code"]
    assert admin.post("/api/admin/users", json={"name": "Ещё", "username": "vladelec"}).status_code == 409

    # цену и оплату — до того, как клиент зашёл
    today = date.today()
    month = f"{today.year:04d}-{today.month:02d}"
    r = admin.put(f"/api/admin/billing/{uid}", json={"start": month, "due_day": 10, "price": 5000,
                                                    "details": "Перевод по номеру телефона"})
    assert r.status_code == 200, r.text
    assert r.json()["statement"]["due"] == 5000
    assert admin.put(f"/api/admin/billing/{uid}", json={"start": "2026-1", "price": 1}).status_code == 422
    paid = admin.post(f"/api/admin/billing/{uid}/payments", json={"date": today.isoformat(), "amount": 5000,
                                                                  "note": "наличными"}).json()["statement"]
    assert paid["due"] == 0 and paid["payments"][0]["note"] == "наличными"
    users = {u["username"]: u for u in admin.get("/api/admin/users").json()}
    assert users["vladelec"]["billing"]["due"] == 0 and users["admin"]["billing"] is None

    # клиент по ссылке задаёт пароль — логин уже есть
    phone = browser(app, OUTSIDE)
    info = phone.get("/api/auth/invite", params={"code": code}).json()
    assert info["reset"] and info["first"] and info["username"] == "vladelec"
    me = phone.post("/api/auth/register", json={"code": code, "username": "", "name": "", "password": "Melnica-2026"})
    assert me.status_code == 200, me.text
    assert me.json()["billing"]["due"] == 0 and me.json()["billing"]["price"] == 5000
    mine = phone.get("/api/billing").json()
    assert mine["user"]["username"] == "vladelec" and mine["statement"]["details"] == "Перевод по номеру телефона"
    # чужое и настройки оплаты — только разработчику
    assert phone.get(f"/api/admin/billing/{uid}").status_code == 403
    assert phone.put(f"/api/admin/billing/{uid}", json={"start": month, "price": 0}).status_code == 403
    assert phone.post(f"/api/admin/billing/{uid}/payments", json={"date": today.isoformat(), "amount": 1}).status_code == 403

    # оплата выключена — страницы у клиента нет, история цела
    payment_id = mine["statement"]["payments"][0]["id"]
    admin.put(f"/api/admin/billing/{uid}", json={"start": month, "due_day": 10, "enabled": False}).raise_for_status()
    assert phone.get("/api/billing").status_code == 404 and phone.get("/api/auth/me").json()["billing"] is None
    statement = admin.get(f"/api/admin/billing/{uid}").json()["statement"]
    assert not statement["enabled"] and statement["paid"] == 5000
    assert admin.delete(f"/api/admin/billing/{uid}/payments/{payment_id}").json()["statement"]["paid"] == 0
    assert admin.delete(f"/api/admin/billing/{uid}/payments/{payment_id}").status_code == 404
    assert admin.get("/api/admin/billing/1").status_code == 404  # разработчику оплату не выставить



def test_overdue_client_is_blocked_until_paid(ledger):
    billing, uid, _ = ledger
    billing.configure(uid, start="2026-11", due_day=10, price=5000)
    assert not billing.blocked(uid, date(2026, 11, 10))
    assert billing.blocked(uid, date(2026, 11, 11))
    billing.add_payment(uid, date(2026, 11, 1), 5000)
    assert not billing.blocked(uid, date(2026, 12, 10)) and billing.blocked(uid, date(2026, 12, 11))
