"""Оплата клиентов: цена в месяц, начисления по месяцам, отметки об оплате и выписка.

Разработчик задаёт клиенту цену в месяц, с какого месяца считать и до какого числа месяца платить,
и отмечает оплату, когда деньги пришли. Начисления не хранятся: каждый месяц от первого до текущего
стоит столько, сколько стоил по цене, действовавшей в нём (цену поменяли «с марта» — январь и февраль
остались по старой). Платежи гасят месяцы по порядку, от самого старого. Переплата идёт в следующие месяцы.

Суммы в базе — в копейках (целые числа), наружу — в рублях. Таблицы лежат в accounts.db рядом
с пользователями: удалили клиента — удалилась и его история оплат.
"""

import calendar
import re
import sqlite3
import threading
import time
from datetime import date
from pathlib import Path

_SCHEMA = """
CREATE TABLE IF NOT EXISTS billing (
    user_id INTEGER PRIMARY KEY REFERENCES users (id) ON DELETE CASCADE,
    start   TEXT NOT NULL,
    due_day INTEGER NOT NULL DEFAULT 10,
    details TEXT NOT NULL DEFAULT '',
    enabled INTEGER NOT NULL DEFAULT 1,
    updated REAL NOT NULL
);
CREATE TABLE IF NOT EXISTS billing_prices (
    user_id INTEGER NOT NULL REFERENCES users (id) ON DELETE CASCADE,
    month   TEXT NOT NULL,
    amount  INTEGER NOT NULL,
    PRIMARY KEY (user_id, month)
);
CREATE TABLE IF NOT EXISTS payments (
    id      INTEGER PRIMARY KEY AUTOINCREMENT,
    user_id INTEGER NOT NULL REFERENCES users (id) ON DELETE CASCADE,
    date    TEXT NOT NULL,
    amount  INTEGER NOT NULL,
    note    TEXT NOT NULL DEFAULT '',
    created REAL NOT NULL,
    author  TEXT
);
CREATE INDEX IF NOT EXISTS payments_user ON payments (user_id, date);
"""

_MONTH = re.compile(r"^(\d{4})-(0[1-9]|1[0-2])$")
MAX_RUB = 10_000_000
DETAILS_MAX = 2000


class BillingError(ValueError):
    """Неверные данные от разработчика — текст можно показать как есть."""


def parse_month(text: str) -> str:
    if not _MONTH.match(text or ""):
        raise BillingError("Месяц — в виде ГГГГ-ММ")
    return text


def month_of(day: date) -> str:
    return f"{day.year:04d}-{day.month:02d}"


def next_month(month: str) -> str:
    year, number = int(month[:4]), int(month[5:])
    return f"{year + number // 12:04d}-{number % 12 + 1:02d}"


def due_date(month: str, due_day: int) -> date:
    year, number = int(month[:4]), int(month[5:])
    return date(year, number, min(due_day, calendar.monthrange(year, number)[1]))


def kopecks(rubles: float) -> int:
    if not 0 <= rubles <= MAX_RUB:
        raise BillingError(f"Сумма — от 0 до {MAX_RUB:,} ₽".replace(",", " "))
    return round(rubles * 100)


def rubles(amount: int) -> float:
    return amount / 100 if amount % 100 else amount // 100


class Billing:
    def __init__(self, accounts_db: Path) -> None:
        """accounts_db — база аккаунтов (таблица users уже создана)."""
        self._db = sqlite3.connect(accounts_db, check_same_thread=False, timeout=10)
        self._db.row_factory = sqlite3.Row
        self._db.execute("PRAGMA foreign_keys = ON")
        self._db.executescript(_SCHEMA)
        self._lock = threading.RLock()

    def close(self) -> None:
        with self._lock:
            self._db.close()

    def _rows(self, sql: str, params: tuple = ()) -> list[sqlite3.Row]:
        with self._lock:
            return self._db.execute(sql, params).fetchall()

    def _write(self, sql: str, params: tuple = ()) -> sqlite3.Cursor:
        with self._lock:
            try:
                cursor = self._db.execute(sql, params)
            except sqlite3.Error:
                self._db.rollback()
                raise
            self._db.commit()
            return cursor

    def _settings(self, user_id: int) -> sqlite3.Row | None:
        rows = self._rows("SELECT * FROM billing WHERE user_id = ?", (user_id,))
        return rows[0] if rows else None

    # --- разработчик ---

    def configure(self, user_id: int, *, start: str, due_day: int, details: str = "", enabled: bool = True,
                  price: float | None = None, price_from: str | None = None) -> None:
        """Условия оплаты; price — новая цена в месяц с месяца price_from (по умолчанию — с первого месяца,
        если цены ещё не было, иначе с текущего)."""
        start = parse_month(start)
        if not 1 <= due_day <= 28:
            raise BillingError("Платить до — числа от 1 до 28")
        details = details.strip()
        if len(details) > DETAILS_MAX:
            raise BillingError(f"Как оплатить — не длиннее {DETAILS_MAX} символов")
        amount = kopecks(price) if price is not None else None
        since = parse_month(price_from) if price_from else None
        with self._lock:
            has_price = bool(self._rows("SELECT 1 FROM billing_prices WHERE user_id = ? LIMIT 1", (user_id,)))
            if amount is None and not has_price:
                raise BillingError("Укажите цену в месяц")
            try:
                self._db.execute(
                    "INSERT INTO billing (user_id, start, due_day, details, enabled, updated) VALUES (?, ?, ?, ?, ?, ?) "
                    "ON CONFLICT (user_id) DO UPDATE SET start = excluded.start, due_day = excluded.due_day, "
                    "details = excluded.details, enabled = excluded.enabled, updated = excluded.updated",
                    (user_id, start, due_day, details, int(enabled), time.time()))
                if amount is not None:
                    since = since or (start if not has_price else month_of(date.today()))
                    self._db.execute("INSERT OR REPLACE INTO billing_prices (user_id, month, amount) VALUES (?, ?, ?)",
                                     (user_id, since, amount))
                self._db.commit()
            except sqlite3.Error:
                self._db.rollback()
                raise

    def add_payment(self, user_id: int, day: date, amount: float, note: str = "", author: str | None = None) -> dict:
        if self._settings(user_id) is None:
            raise BillingError("Сначала задайте клиенту цену")
        value = kopecks(amount)
        if value <= 0:
            raise BillingError("Сумма оплаты — больше нуля")
        if day > date.today():
            raise BillingError("Оплата не может быть из будущего")
        cursor = self._write("INSERT INTO payments (user_id, date, amount, note, created, author) VALUES (?, ?, ?, ?, ?, ?)",
                             (user_id, day.isoformat(), value, note.strip()[:200], time.time(), author))
        return {"id": cursor.lastrowid, "date": day.isoformat(), "amount": rubles(value), "note": note.strip()[:200]}

    def remove_payment(self, user_id: int, payment_id: int) -> bool:
        return self._write("DELETE FROM payments WHERE id = ? AND user_id = ?", (payment_id, user_id)).rowcount == 1

    # --- выписка ---

    def summary(self, user_id: int, today: date | None = None) -> dict | None:
        """Коротко для списка клиентов и меню: долг и просрочка; None — оплата не настроена или выключена."""
        statement = self.statement(user_id, today)
        if statement is None or not statement["enabled"]:
            return None
        out = {key: statement[key] for key in ("price", "due", "due_date", "overdue", "credit")}
        out["blocked"] = statement["overdue"] > 0  # просрочил — сайт, статистика и виджет закрыты до оплаты
        return out

    def blocked(self, user_id: int, today: date | None = None) -> bool:
        summary = self.summary(user_id, today)
        return bool(summary and summary["blocked"])

    def statement(self, user_id: int, today: date | None = None) -> dict | None:
        settings = self._settings(user_id)
        if settings is None:
            return None
        today = today or date.today()
        prices = [(r["month"], r["amount"]) for r in
                  self._rows("SELECT month, amount FROM billing_prices WHERE user_id = ? ORDER BY month", (user_id,))]
        payments = self._rows("SELECT * FROM payments WHERE user_id = ? ORDER BY date, id", (user_id,))
        due_day = settings["due_day"]

        def price_in(month: str) -> int:
            current = 0
            for since, amount in prices:
                if since <= month:
                    current = amount
            return current

        months = []
        month, last = settings["start"], month_of(today)
        while month <= last:
            months.append({"month": month, "charged": price_in(month), "due": due_date(month, due_day)})
            month = next_month(month)

        left = paid_total = sum(p["amount"] for p in payments)
        due = overdue = 0
        first_unpaid: date | None = None
        for m in months:
            m["paid"] = min(m["charged"], left)
            left -= m["paid"]
            owed = m["charged"] - m["paid"]
            late = owed > 0 and today > m["due"]
            m["status"] = "free" if not m["charged"] else "paid" if not owed else "overdue" if late else "due"
            due += owed
            overdue += owed if late else 0
            if owed and first_unpaid is None:
                first_unpaid = m["due"]
        # переплата закрывает следующие месяцы: до какого оплачено
        covered = months[-1]["month"] if months and not due else None
        ahead = next_month(last) if months else settings["start"]
        credit = left
        while covered is not None and left and price_in(ahead) and left >= price_in(ahead):
            left -= price_in(ahead)
            covered, ahead = ahead, next_month(ahead)

        charged_total = sum(m["charged"] for m in months)
        coming = max(settings["start"], next_month(last))
        return {
            "enabled": bool(settings["enabled"]),
            "start": settings["start"],
            "due_day": due_day,
            "details": settings["details"],
            "price": rubles(price_in(max(last, settings["start"]))),
            "prices": [{"month": m, "amount": rubles(a)} for m, a in prices],
            "charged": rubles(charged_total),
            "paid": rubles(paid_total),
            "due": rubles(due),
            "due_date": first_unpaid.isoformat() if first_unpaid else None,
            "overdue": rubles(overdue),
            "credit": rubles(credit),
            "paid_until": covered,
            "next": {"month": coming, "amount": rubles(price_in(coming)), "due": due_date(coming, due_day).isoformat()},
            "months": [{"month": m["month"], "charged": rubles(m["charged"]), "paid": rubles(m["paid"]),
                        "status": m["status"], "due": m["due"].isoformat()} for m in reversed(months)],
            "payments": [{"id": p["id"], "date": p["date"], "amount": rubles(p["amount"]), "note": p["note"]}
                         for p in reversed(payments)],
            "today": today.isoformat(),
        }
