import argparse
import json
import re
from contextlib import closing
from dataclasses import dataclass
from pathlib import Path
from urllib.error import URLError
from urllib.request import Request, urlopen

from shop import STATUS, certificate, connect, orders, refund_denial, search_docs, write_refund

TOOLS = {
    "list_orders": "Показать список заказов покупателя.",
    "order_status": "Показать статус или прогресс конкретного заказа.",
    "prepare_refund": "Проверить и подготовить возврат по конкретному заказу.",
    "certificate": "Выдать сертификат по заказу или сообщить, что он уже выдан.",
    "search_docs": "Ответить на общий вопрос о курсе или правилах магазина.",
    "support": "Обращение не по теме магазина, перенос или скидка на оплаченный заказ.",
}
EMAIL = re.compile(r"[\w.+-]+@[a-z0-9.-]+\.[a-z]{2,}", re.I | re.ASCII)
ORDER_ID = re.compile(r"\bA-\d+\b", re.I | re.ASCII)


@dataclass
class Reply:
    code: str
    text: str
    data: dict | None = None


def local_plan(text, context, feedback):
    """Простой базовый планировщик для запуска без модели."""
    query = text.casefold()
    remaining = ORDER_ID.sub("", EMAIL.sub("", query)).strip(" .!?,")
    if not remaining and context["waiting_for"]:
        return context["waiting_for"], None
    if re.search(r"перенос|перенес|скидк|погод", query):
        return "support", None
    if context["has_order"] and re.search(r"возврат|верн|верну", query):
        return "prepare_refund", None
    if context["has_order"] and "сертификат" in query:
        return "certificate", None
    if context["has_order"]:
        return "order_status", None
    if re.search(r"мои заказы|список заказов|все заказы|найди заказ|покажи заказы", query):
        return "list_orders", None
    if re.search(r"хочу вернуть|оформи возврат|верни деньг", query):
        return "prepare_refund", None
    if re.search(r"выдай сертификат|оформи сертификат", query):
        return "certificate", None
    if re.search(r"статус|где мой заказ", query):
        return "order_status", None
    if re.search(r"курс|sql|python|возврат|сертификат|лекци|llm", query):
        return "search_docs", None
    return "support", None


def ollama_planner(model):
    def plan(text, context, feedback):
        payload = {
            "model": model,
            "stream": False,
            "options": {"temperature": 0},
            "messages": [
                {"role": "system", "content": (
                    "Выбери один инструмент магазина. Список инструментов: "
                    + json.dumps(TOOLS, ensure_ascii=False)
                    + ". Если клиент прислал только номер или email, продолжи waiting_for. "
                    "Общие вопросы о правилах направляй в search_docs, запросы действий "
                    "по заказу направляй в соответствующий инструмент."
                )},
                {"role": "user", "content": json.dumps(
                    {"message": text, "context": context, "feedback": feedback}, ensure_ascii=False
                )},
            ],
            "format": {
                "type": "object",
                "required": ["tool"],
                "properties": {"tool": {"type": "string", "enum": list(TOOLS)}},
            },
        }
        request = Request(
            "http://127.0.0.1:11434/api/chat",
            data=json.dumps(payload).encode("utf-8"),
            headers={"Content-Type": "application/json"},
        )
        with urlopen(request, timeout=60) as response:
            result = json.load(response)
        usage = {"input": result.get("prompt_eval_count"), "output": result.get("eval_count")}
        try:
            decision = json.loads(result["message"]["content"])
        except (json.JSONDecodeError, KeyError, TypeError):
            decision = {}
        return decision.get("tool") if isinstance(decision, dict) else None, usage

    return plan


class Agent:
    def __init__(self, db, planner=local_plan, max_steps=3):
        self.db = db
        self.planner = planner
        self.max_steps = max_steps
        self.email = None
        self.order_id = None
        self.waiting_for = None
        self.pending_refund = None
        self.trace = []

    def turn(self, text):
        command = text.strip().casefold()
        if command in {"/confirm", "/cancel"}:
            pending, self.pending_refund = self.pending_refund, None
            if not pending:
                return Reply("no_pending", "Нет возврата, ожидающего подтверждения.")
            if command == "/cancel":
                self.trace.append({"tool": "cancel_refund", "tokens": None, "result": "cancelled"})
                return Reply("cancelled", "Возврат отменён. Заказ не изменился.")
            reply = Reply(*write_refund(self.db, *pending))
            self.trace.append({"tool": "write_refund", "tokens": None, "result": reply.code})
            return reply
        self.pending_refund = None

        emails = set(match.lower() for match in EMAIL.findall(text))
        order_ids = set(match.upper() for match in ORDER_ID.findall(text))
        if len(emails) > 1 or len(order_ids) > 1:
            return Reply("ambiguous", "Укажите один email и один номер заказа.")
        if emails:
            email = emails.pop()
            if email != self.email and self.waiting_for is None:
                self.order_id = None
            self.email = email
        if order_ids:
            self.order_id = order_ids.pop()

        context = {
            "has_order": ORDER_ID.search(text) is not None,
            "waiting_for": self.waiting_for,
        }
        feedback = None
        for step in range(1, self.max_steps + 1):
            tool, tokens = self.planner(text, context, feedback)
            if not isinstance(tool, str) or tool not in TOOLS:
                feedback = "Выбери имя инструмента из списка."
                self.trace.append({"step": step, "tool": None, "tokens": tokens, "result": "invalid"})
                continue
            reply = self.run_tool(tool, text)
            self.trace.append({"step": step, "tool": tool, "tokens": tokens, "result": reply.code})
            return reply
        return Reply("limit", "Не удалось выбрать действие за отведённое число шагов.")

    def run_tool(self, tool, question):
        self.waiting_for = None
        if tool == "support":
            return Reply("support", "Напишите на support@example.com.")
        if tool == "search_docs":
            match = search_docs(question)
            if match is None:
                return Reply("no_source", "В документах ответа нет. Напишите на support@example.com.")
            filename, title, excerpt = match
            return Reply("document", f"{title}\n{excerpt}\nИсточник: {filename}", {"source": title})
        if not self.email:
            self.waiting_for = tool
            return Reply("need_email", "Укажите email, который использовали при покупке.")
        if tool != "list_orders" and not self.order_id:
            self.waiting_for = tool
            return Reply("need_order", "Укажите номер заказа, например A-102.")
        if tool == "certificate":
            return Reply(*certificate(self.db, self.email, self.order_id))
        rows = orders(self.db, self.email, None if tool == "list_orders" else self.order_id)
        if not rows:
            return Reply("not_found", "Заказы для этого email не найдены.")
        if tool in {"order_status", "list_orders"}:
            lines = [
                f"{row['id']} · {row['title']} · {STATUS[row['status']]} · прогресс {row['progress_pct']}%"
                for row in rows
            ]
            return Reply("orders", "\n".join(lines), {"ids": [row["id"] for row in rows]})
        order = rows[0]
        denial = refund_denial(self.db, order)
        if denial:
            return Reply(*denial)
        self.pending_refund = (self.email, order["id"], order["amount"])
        return Reply(
            "confirm_required",
            f"Возврат по {order['id']} на {order['amount']} ₽ доступен. "
            "Введите /confirm для подтверждения или /cancel для отмены.",
            {"amount": order["amount"]},
        )


def main():
    parser = argparse.ArgumentParser(description="Агент поддержки магазина курсов")
    parser.add_argument("--ollama", metavar="MODEL", help="локальная модель Ollama")
    parser.add_argument("--db", default=":memory:", help="путь для постоянной учебной базы")
    parser.add_argument("--trace", type=Path, help="записать трассу чата в JSON Lines")
    args = parser.parse_args()
    planner = ollama_planner(args.ollama) if args.ollama else local_plan
    print(f"Магазин курсов · {args.ollama or 'локальные правила'} · /exit для выхода")
    with closing(connect(args.db)) as db:
        agent = Agent(db, planner)
        while True:
            try:
                question = input("Вы: ").strip()
            except (EOFError, KeyboardInterrupt):
                break
            if question == "/exit":
                break
            if not question:
                continue
            try:
                print("Агент:", agent.turn(question).text)
            except (URLError, TimeoutError) as error:
                print(f"Агент: не удалось обратиться к Ollama ({error}).")
        if args.trace:
            args.trace.write_text(
                "".join(json.dumps(step, ensure_ascii=False) + "\n" for step in agent.trace),
                encoding="utf-8",
            )


if __name__ == "__main__":
    main()
