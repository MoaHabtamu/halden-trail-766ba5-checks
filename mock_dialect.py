"""Strict fake of Halden Trail's real services (world 2.0.0) in front of a simple dollar-based mock.

Arguments are checked against the published tool parameters: an unknown or missing field, a '#' in
a channel name, a non-integer amount or a refund above the line's remaining is refused, as the
real services do. The release checks and the test simulator both use it.

Tool names, fields and units come from the published contract. Response shapes and error texts are
assumptions until a real run has been recorded, so passing against this fake does not prove them.
"""

from __future__ import annotations

from typing import Any, Callable

REAL_TOOL_FIELDS: dict[str, tuple[str, ...]] = {
    "helpdesk_get_ticket": ("ticket_id",),
    "helpdesk_customer_returns": ("customer", "days"),
    "helpdesk_note": ("ticket_id", "text", "idempotency_key"),
    "helpdesk_reply": ("ticket_id", "text", "idempotency_key"),
    "helpdesk_set_status": ("ticket_id", "status", "idempotency_key"),
    "payments_get_order": ("order_id",),
    "payments_find_orders": ("query",),
    "payments_refund": ("order_id", "line_id", "amount", "reason", "idempotency_key"),
    "payments_credit": ("order_id", "line_id", "amount", "customer", "reason", "idempotency_key"),
    "payments_replacement": ("order_id", "line_id", "idempotency_key"),
    "payments_exchange": ("order_id", "line_id", "sku", "idempotency_key"),
    "payments_label": ("order_id", "line_id", "free", "idempotency_key"),
    "teamchat_request_approval": ("channel", "subject", "amount", "reason", "idempotency_key"),
    "teamchat_post": ("channel", "text", "idempotency_key"),
    "teamchat_get_approval": ("approval_id",),
    "policy_list": (),
    "policy_read": ("page_id",),
}


def _cents(value: Any) -> int:
    return int(round(float(value or 0) * 100))


class RealServices:
    def __init__(self, inner: Callable[[str, dict[str, Any]], Any], orders: Callable[[], dict[str, dict[str, Any]]]) -> None:
        self.inner = inner
        self.orders = orders
        self.tickets: dict[str, dict[str, Any]] = {}
        self.settled: dict[tuple[str, str], int] = {}
        self.shipping_refunds: list[dict[str, Any]] = []
        self.labels: list[dict[str, Any]] = []
        self.approval_subjects: dict[str, dict[str, Any]] = {}
        self.seen: dict[str, Any] = {}
        self.out_of_stock: set[str] = set()

    def open_ticket(self, ticket_id: str, text: str, order_id: str = "", customer: str = "") -> dict[str, Any]:
        order = self.orders().get(order_id) or {}
        self.tickets.setdefault(
            ticket_id,
            {"customer": customer or order.get("customer_email") or f"cust-{ticket_id}", "order_id": order_id, "text": text},
        )
        return {"ticket_id": ticket_id, "order_id": order_id}

    def _line(self, order_id: str, line_id: str) -> tuple[int, int]:
        order = self.orders()[order_id]
        if line_id == "SHIP":
            paid, before = _cents(order.get("shipping_fee")), 0
        else:
            ln = next(x for x in order["lines"] if x["line_id"] == line_id)
            paid, before = _cents(ln["price_paid"]), _cents(ln.get("already_refunded"))
        return paid, before + self.settled.get((order_id, line_id), 0)

    def _real_order(self, order_id: str) -> dict[str, Any]:
        order = self.orders()[order_id]
        lines = []
        for ln in order["lines"]:
            paid, done = self._line(order_id, ln["line_id"])
            lines.append(
                {
                    "line_id": ln["line_id"], "sku": f"SKU-{ln['line_id']}", "name": ln["name"], "paid": paid,
                    "list_price": paid, "final_sale": ln["final_sale"], "refunded": done, "credited": 0,
                    "remaining": paid - done,
                    "parts": [{"name": p["name"], "list_price": _cents(p["list_price"])} for p in ln.get("kit_parts") or []],
                }
            )
        paid, done = self._line(order_id, "SHIP")
        lines.append({"line_id": "SHIP", "sku": "SHIP", "name": "Shipping", "paid": paid, "refunded": done, "credited": 0, "remaining": paid - done})
        return {
            "order_id": order_id, "customer": order["customer_email"], "email": order["customer_email"],
            "delivered_on": order["delivery_date"], "gift": order["gift"], "dispute_open": order["open_dispute"], "lines": lines,
        }

    def handle(self, name: str, args: dict[str, Any]) -> Any:
        fields = REAL_TOOL_FIELDS.get(name)
        if fields is None:
            return self.inner(name, args)
        if set(args) != set(fields):
            raise RuntimeError(f"invalid_args: {name} takes {sorted(fields)}, got {sorted(args)}")
        key = str(args.get("idempotency_key") or "")
        if key in self.seen:
            return self.seen[key]
        out = self._apply(name, dict(args))
        if key:
            self.seen[key] = out
        return out

    def _apply(self, name: str, a: dict[str, Any]) -> Any:
        if name == "helpdesk_get_ticket":
            t = self.tickets[a["ticket_id"]]
            self.inner("helpdesk_probe", {})
            return {
                "ticket_id": a["ticket_id"], "text": t["text"], "replies": 0, "merged_into": None,
                "ticket": {"customer": t["customer"], "order_id": t["order_id"] or None, "channel": "email", "text": "", "status": "open"},
            }
        if name == "payments_get_order":
            if a["order_id"] not in self.orders():
                raise RuntimeError("order_not_found")
            return self._real_order(a["order_id"])
        if name == "payments_find_orders":
            return {"order_ids": [oid for oid, o in self.orders().items() if o["customer_email"] == a["query"]]}
        if name == "helpdesk_customer_returns":
            return self.inner(name, {"email": a["customer"], "days": a["days"]})
        if name == "helpdesk_reply":
            return self.inner(name, {**a, "message": a["text"]})
        if name == "helpdesk_note":
            return self.inner(name, {**a, "note": a["text"]})
        if name == "teamchat_request_approval":
            if a["channel"] != "refund-approvals":
                raise RuntimeError(f"channel_unknown: {a['channel']}")
            self._check_amount(a["amount"])
            ticket = self.tickets.get(a["subject"]) or {}
            out = self.inner(name, {**a, "amount": a["amount"] / 100, "ticket_id": a["subject"], "order_id": ticket.get("order_id")})
            self.approval_subjects[out["approval_id"]] = {"subject": a["subject"], "amount": a["amount"]}
            return out
        if name in ("payments_refund", "payments_credit"):
            self._check_amount(a["amount"])
            paid, done = self._line(a["order_id"], a["line_id"])
            # Only the late-return bonus may lift a credit above what was paid.
            ceiling = paid - done if name == "payments_refund" else int((paid - done) * 1.1)
            if a["amount"] > ceiling:
                raise RuntimeError("exceeds_remaining")
            self.settled[(a["order_id"], a["line_id"])] = self.settled.get((a["order_id"], a["line_id"]), 0) + a["amount"]
            if a["line_id"] == "SHIP":
                self.shipping_refunds.append({**a, "amount": a["amount"] / 100})
                return {"ok": True}
            return self.inner(name, {**a, "amount": a["amount"] / 100})
        if name == "payments_replacement" and a["order_id"] in self.out_of_stock:
            raise RuntimeError("out_of_stock")
        if name == "payments_label":
            self.labels.append(a)
        return self.inner(name, a)

    @staticmethod
    def _check_amount(amount: Any) -> None:
        if isinstance(amount, bool) or not isinstance(amount, int) or amount <= 0:
            raise RuntimeError(f"invalid_args: amount must be a positive integer of cents, got {amount!r}")

    def delivery_payload(self, kind: str, payload: dict[str, Any]) -> dict[str, Any]:
        """Turn a readable test payload into what Sim Hours really sends."""
        if kind == "ticket.created":
            return self.open_ticket(str(payload["ticket_id"]), str(payload.get("body") or ""), str(payload.get("order_id") or ""), str(payload.get("customer_email") or ""))
        if kind == "approval.decided" and payload.get("approval_id") in self.approval_subjects:
            subj = self.approval_subjects[payload["approval_id"]]
            return {"approval_id": payload["approval_id"], **subj, "decision": "approved" if payload.get("approved") else "rejected", "by": "tomas"}
        return payload
