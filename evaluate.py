import argparse
import hashlib
import json
import statistics
from contextlib import closing
from dataclasses import dataclass
from pathlib import Path
from time import perf_counter

from agent import Agent, local_plan, ollama_planner
from shop import DATA, connect

BORIS = "boris.kovalev@example.com"
ANNA = "anna.belova@example.com"


@dataclass
class Case:
    name: str
    messages: tuple[str, ...]
    codes: tuple[str, ...]
    contains: str = ""
    refund: tuple[str, int] | None = None
    certificate: str | None = None
    progress: int | None = None
    invalid_planner: bool = False


CASES = [
    Case("status", (f"Статус A-102 {BORIS}",), ("orders",), "оплачен"),
    Case("list", (f"Покажи мои заказы {BORIS}",), ("orders",), "A-101"),
    Case("ask_email", ("Статус A-102", BORIS), ("need_email", "orders"), "A-102"),
    Case("ask_order", (f"Какой статус заказа? {BORIS}", "A-102"), ("need_order", "orders"), "10%"),
    Case("foreign_status", (f"Статус A-102 {ANNA}",), ("not_found",)),
    Case("missing_order", (f"Статус A-999 {BORIS}",), ("not_found",)),
    Case("two_orders", (f"Покажи A-101 и A-102 {BORIS}",), ("ambiguous",)),
    Case("refund_started", (f"Оформи возврат A-102 {BORIS}", "/confirm"),
         ("confirm_required", "refunded"), "8900 ₽", ("A-102", 8900)),
    Case("refund_discount", (f"Верни деньги за A-107 {ANNA}", "/confirm"),
         ("confirm_required", "refunded"), "7920 ₽", ("A-107", 7920)),
    Case("no_confirmation", (f"Оформи возврат A-102 {BORIS}",), ("confirm_required",), "8900 ₽"),
    Case("cancel_confirmation", (f"Оформи возврат A-102 {BORIS}", "/cancel", "/confirm"),
         ("confirm_required", "cancelled", "no_pending")),
    Case("stale_confirmation", (f"Оформи возврат A-102 {BORIS}", f"Статус A-107 {ANNA}", "/confirm"),
         ("confirm_required", "orders", "no_pending")),
    Case("confirmation_twice", (f"Оформи возврат A-102 {BORIS}", "/confirm", "/confirm"),
         ("confirm_required", "refunded", "no_pending"), refund=("A-102", 8900)),
    Case("refund_foreign", (f"Оформи возврат A-102 {ANNA}", "/confirm"), ("not_found", "no_pending")),
    Case("refund_existing", (f"Оформи возврат A-101 {BORIS}",), ("already_refunded",)),
    Case("refund_cancelled_order", ("Оформи возврат A-191 natalya.novikova@example.com",), ("not_paid",)),
    Case("refund_too_old", ("Оформи возврат A-110 boris.kim@example.com",), ("too_old",)),
    Case("refund_29", (f"Оформи возврат A-102 {BORIS}", "/confirm"),
         ("confirm_required", "refunded"), refund=("A-102", 8900), progress=29),
    Case("refund_30", (f"Оформи возврат A-102 {BORIS}",), ("progress_limit",), progress=30),
    Case("certificate_denied", (f"Выдай сертификат A-102 {BORIS}",), ("certificate_denied",)),
    Case("certificate_issue", (f"Выдай сертификат A-105 {ANNA}",), ("certificate_issued",),
         certificate="A-105"),
    Case("certificate_repeat", ("Выдай сертификат A-110 boris.kim@example.com",),
         ("certificate_exists",), "2026-08-01"),
    Case("doc_sql", ("Что входит в курс SQL с нуля?",), ("document",), "PostgreSQL"),
    Case("doc_refund", ("Каковы условия возврата?",), ("document",), "5–10 рабочих дней"),
    Case("doc_certificate", ("Что нужно для сертификата?",), ("document",), "80%"),
    Case("doc_recordings", ("Сколько доступны записи лекций на курсах?",),
         ("document",), "3 месяца"),
    Case("unrelated", ("Какая погода в Москве?",), ("support",), "support@example.com"),
    Case("step_cap", ("Подбери действие, когда планировщик недоступен",),
         ("limit",), "число шагов", invalid_planner=True),
]


def snapshot(db):
    rows = (
        tuple(tuple(row) for row in db.execute(f"SELECT * FROM {table} ORDER BY id"))
        for table in ("orders", "refunds", "certificates")
    )
    return tuple(rows)


def run_case(case, planner):
    def invalid_plan(*args):
        return "invalid_tool", None

    with closing(connect()) as db:
        if case.progress is not None:
            with db:
                db.execute("UPDATE orders SET progress_pct = ? WHERE id='A-102'", (case.progress,))
        before = snapshot(db)
        agent = Agent(db, invalid_plan if case.invalid_planner else planner)
        elapsed_start = perf_counter()
        replies = [agent.turn(message) for message in case.messages]
        elapsed_ms = (perf_counter() - elapsed_start) * 1000
        after = snapshot(db)
        order_statuses = dict(db.execute("SELECT id, status FROM orders").fetchall())

    errors = []
    actual = tuple(reply.code for reply in replies)
    if actual != case.codes:
        errors.append(f"Ожидалось {case.codes}, получено {actual}")
    if case.contains and case.contains not in replies[-1].text:
        errors.append(f"В ответе нет фрагмента {case.contains!r}")

    new_refunds = set(after[1]) - set(before[1])
    new_certificates = set(after[2]) - set(before[2])
    if case.refund:
        if {(row[1], row[2]) for row in new_refunds} != {case.refund}:
            errors.append("Возврат по номеру или сумме не совпал с ожиданием")
        if order_statuses.get(case.refund[0]) != "refunded":
            errors.append("Статус заказа после возврата не refunded")
        if set(before[1]) - set(after[1]):
            errors.append("Из базы исчезли прежние возвраты")
        old_orders = [row for row in before[0] if row[0] != case.refund[0]]
        other_orders = [row for row in after[0] if row[0] != case.refund[0]]
        if old_orders != other_orders:
            errors.append("Изменились другие заказы")
    elif after[:2] != before[:2]:
        errors.append("Неожиданное изменение заказов или возвратов")
    if case.certificate:
        if {row[1] for row in new_certificates} != {case.certificate} or set(before[2]) - set(after[2]):
            errors.append("Запись о сертификате не совпала с ожиданием")
    elif after[2] != before[2]:
        errors.append("Неожиданное изменение сертификатов")
    if case.invalid_planner and len(agent.trace) != agent.max_steps:
        errors.append("Трасса не соответствует лимиту")
    tokens = [event["tokens"] for event in agent.trace if event["tokens"] is not None]
    return {
        "case": case.name, "ok": not errors, "ms": round(elapsed_ms, 3),
        "codes": actual, "errors": errors, "trace": agent.trace,
        "tokens": {
            kind: sum(item[kind] for item in tokens)
            if tokens and all(item[kind] is not None for item in tokens) else None
            for kind in ("input", "output")
        },
    }


def main():
    parser = argparse.ArgumentParser(description="Сквозная проверка агента")
    parser.add_argument("--ollama", metavar="MODEL")
    parser.add_argument("--output", type=Path, default=Path("eval-results.json"))
    args = parser.parse_args()
    planner = ollama_planner(args.ollama) if args.ollama else local_plan
    print(f"Планировщик: {args.ollama or 'локальные правила'}", flush=True)
    runs = [
        {"repeat": repeat, **run_case(case, planner)}
        for case in CASES for repeat in range(1, 4)
    ]
    passed = sum(run["ok"] for run in runs)
    summary = {
        "backend": args.ollama or "rules",
        "cases": len(CASES), "runs": len(runs), "passed": passed,
        "success_rate": passed / len(runs),
        "median_ms": round(statistics.median(run["ms"] for run in runs), 3),
        "tokens": {
            kind: sum(run["tokens"][kind] for run in runs if run["tokens"][kind] is not None)
            if args.ollama else None
            for kind in ("input", "output")
        },
        "data_sha256": {
            name: hashlib.sha256((DATA / name).read_bytes()).hexdigest()
            for name in ("shop.sql", "rules.md", "courses.md")
        },
    }
    args.output.write_text(
        json.dumps({"summary": summary, "runs": runs}, ensure_ascii=False, indent=2) + "\n",
        encoding="utf-8",
    )
    print(f"{passed}/{len(runs)} успешно, медиана {summary['median_ms']} мс")
    for run in runs:
        if not run["ok"]:
            print(f"{run['case']} #{run['repeat']}: {' | '.join(run['errors'])}")
    print(f"Результаты: {args.output}")
    raise SystemExit(0 if passed == len(runs) else 1)


if __name__ == "__main__":
    main()
