import re
import sqlite3
from pathlib import Path

DATA = Path(__file__).with_name("data")
TODAY = "2026-12-15"
PAYMENT_CUTOFF = "2026-12-01"
STATUS = {"paid": "оплачен", "refunded": "возвращён", "cancelled": "отменён"}


def connect(path=":memory:"):
    db = sqlite3.connect(path)
    db.row_factory = sqlite3.Row
    try:
        if not db.execute("SELECT 1 FROM sqlite_master WHERE name='orders'").fetchone():
            db.executescript((DATA / "shop.sql").read_text(encoding="utf-8"))
        db.execute("PRAGMA foreign_keys = ON")
    except Exception:
        db.close()
        raise
    return db


def orders(db, email, order_id=None):
    rows = db.execute(
        """SELECT o.id, c.title, o.status, o.amount, o.progress_pct,
                  o.created_at, c.start_date
           FROM orders AS o
           JOIN customers AS u ON u.id = o.customer_id
           JOIN courses AS c ON c.id = o.course_id
           WHERE u.email = ? COLLATE NOCASE AND (? IS NULL OR o.id = ?)
           ORDER BY o.id""",
        (email, order_id, order_id),
    )
    return [dict(row) for row in rows]


def refund_denial(db, order):
    if order["status"] == "refunded" or db.execute(
        "SELECT 1 FROM refunds WHERE order_id = ?", (order["id"],)
    ).fetchone():
        return "already_refunded", "По этому заказу возврат уже оформлен."
    if order["status"] != "paid":
        return "not_paid", "Заказ отменён. Оплаты для возврата нет."
    if order["start_date"] > TODAY:
        return None
    if order["created_at"] < PAYMENT_CUTOFF:
        return "too_old", "Курс начался, а заказ оплачен до 1 декабря 2026 года."
    if order["progress_pct"] >= 30:
        return "progress_limit", "Курс начался и пройдено 30% или больше."
    return None


def write_refund(db, email, order_id, quoted_amount):
    with db:
        db.execute("BEGIN IMMEDIATE")
        rows = orders(db, email, order_id)
        if not rows:
            return "not_found", "Заказ для этого email не найден."
        order = rows[0]
        denial = refund_denial(db, order)
        if denial:
            return denial
        if order["amount"] != quoted_amount:
            return "quote_changed", "Сумма изменилась. Запросите возврат заново."
        db.execute(
            "INSERT INTO refunds(order_id, amount, created_at, reason) VALUES (?, ?, ?, ?)",
            (order_id, quoted_amount, TODAY, "Запрос покупателя"),
        )
        db.execute("UPDATE orders SET status='refunded' WHERE id = ?", (order_id,))
    return (
        "refunded",
        f"Возврат по {order_id} оформлен на {quoted_amount} ₽. "
        "Деньги поступят на карту за 5–10 рабочих дней.",
    )


def certificate(db, email, order_id):
    with db:
        db.execute("BEGIN IMMEDIATE")
        rows = orders(db, email, order_id)
        if not rows:
            return "not_found", "Заказ для этого email не найден."
        order = rows[0]
        existing = db.execute(
            "SELECT created_at FROM certificates WHERE order_id = ?", (order_id,)
        ).fetchone()
        if existing:
            return "certificate_exists", f"Сертификат по {order_id} выдан {existing[0]}."
        if order["status"] != "paid" or order["progress_pct"] < 80:
            return "certificate_denied", "Нужны оплаченный заказ и прогресс от 80%."
        db.execute(
            "INSERT INTO certificates(order_id, created_at) VALUES (?, ?)", (order_id, TODAY)
        )
    return "certificate_issued", f"Сертификат по {order_id} выдан {TODAY}."


def terms(text):
    return {
        word[:5] for word in re.findall(r"[a-zа-яё]{3,}", text.casefold())
        if word not in {"как", "что", "для", "где", "какой", "какая", "какие", "или", "есть"}
    }


def search_docs(question):
    query = terms(question)
    candidates = []
    for filename in ("rules.md", "courses.md"):
        source = (DATA / filename).read_text(encoding="utf-8")
        for section in re.split(r"^## ", source, flags=re.MULTILINE)[1:]:
            title, _, body = section.partition("\n")
            score = 4 * len(query & terms(title)) + len(query & terms(body))
            if score:
                candidates.append((score, filename, title, body.strip()))
    if not candidates:
        return None
    _, filename, title, body = max(candidates, key=lambda match: match[0])
    return filename, title, body
