"""Local mail fixtures with real Cycles ledgers. Run via the accompanying Compose file."""

from dataclasses import dataclass, field
from email.message import EmailMessage
from itertools import count
import json
from time import monotonic
from urllib.error import HTTPError
from urllib.parse import urlencode
from urllib.request import Request, urlopen
from uuid import uuid4


ADMIN = "http://admin:7979/v1/admin"
RUNTIME = "http://runtime:7878/v1"
RISK = "RISK_POINTS"
ONE = {"unit": RISK, "amount": 1}


class BudgetExceeded(Exception):
    pass


def request(url, headers, body=None):
    data = None if body is None else json.dumps(body).encode()
    req = Request(url, data, {**headers, "Content-Type": "application/json"})
    try:
        with urlopen(req, timeout=10) as response:
            return json.load(response)
    except HTTPError as exc:
        error = json.load(exc)
        if exc.code == 409 and error.get("error") == "BUDGET_EXCEEDED":
            raise BudgetExceeded from exc
        raise RuntimeError(f"{req.get_method()} "
                           f"{url}: HTTP {exc.code} {error.get('error')}") from exc


def setup():
    tenant = f"mail-{uuid4().hex[:12]}"
    bootstrap = {"X-Admin-API-Key": "local-mail-drill-only"}
    request(f"{ADMIN}/tenants", bootstrap, {"tenant_id": tenant, "name": "Mail drill"})

    def key(name, permissions):
        result = request(f"{ADMIN}/api-keys", bootstrap, {
            "tenant_id": tenant, "name": name, "permissions": permissions,
        })
        return {"X-Cycles-API-Key": result["key_secret"]}

    funding = key("setup", ["budgets:write"])
    runtime = key("support", ["reservations:create", "reservations:commit",
                              "reservations:release", "balances:read"])
    ledgers = {}
    for case_id in ("case-a", "case-b"):
        subject = {"tenant": tenant, "app": "support", "workflow": case_id}
        scope = "/".join(f"{kind}:{value}" for kind, value in subject.items())
        request(f"{ADMIN}/budgets", funding, {
            "scope": scope, "unit": RISK, "allocated": {"unit": RISK, "amount": 2},
        })
        ledgers[case_id] = Ledger(runtime, subject, scope)
    return ledgers


@dataclass
class Ledger:
    headers: dict
    subject: dict
    scope: str

    def reserve(self, op):
        started = monotonic()
        hold = request(f"{RUNTIME}/reservations", self.headers, {
            "idempotency_key": f"{op}-reserve", "subject": self.subject,
            "action": {"kind": "message.email", "name": "support_auto_reply"},
            "estimate": ONE, "ttl_ms": 30000, "overage_policy": "REJECT",
        })
        rid = hold["reservation_id"]
        if (hold.get("decision") != "ALLOW" or hold.get("caps")
                or hold.get("remaining_ttl_ms", 0) / 1000 - (monotonic() - started) < 5):
            self.settle(op, rid, "release")
            raise RuntimeError("The fixture needs an uncapped, live reservation")
        return rid

    def settle(self, op, rid, action):
        body = {"idempotency_key": f"{op}-{action}"}
        if action == "commit":
            body["actual"] = ONE
        result = request(f"{RUNTIME}/reservations/{rid}/{action}", self.headers, body)
        expected = "COMMITTED" if action == "commit" else "RELEASED"
        if result.get("status") != expected:
            raise RuntimeError(f"Unresolved {action} for {rid}")

    def balance(self):
        result = request(f"{RUNTIME}/balances?{urlencode(self.subject)}", self.headers)
        row, = [r for r in result["balances"] if r["scope_path"] == self.scope]
        return row["spent"]["amount"], row["reserved"]["amount"]



def message(text, auto_submitted=None):
    mail = EmailMessage()
    if auto_submitted is not None:
        mail["Auto-Submitted"] = auto_submitted
    mail.set_content(text)
    return mail


@dataclass
class SupportCase:
    """One pre-routed case in one mailbox. The event loop delivers serially."""
    case_id: str
    ledger: Ledger
    seen: set  # Shared by all cases in this simulated mailbox.
    outbox: list = field(default_factory=list)
    drafts: list = field(default_factory=list)

    def receive(self, provider_id, mail):
        if provider_id in self.seen:
            return "duplicate"

        # Conservative fixture policy: only a missing field or one plain 'no'
        # proceeds. Other values, duplicates and unusual syntax are suppressed.
        markers = mail.get_all("Auto-Submitted", [])
        if markers and [str(value).strip().lower() for value in markers] != ["no"]:
            self.seen.add(provider_id)
            return "suppressed"

        reply = message("The warehouse is checking.", "auto-replied")
        operation = f"{self.case_id}-{provider_id}"
        try:
            rid = self.ledger.reserve(operation)
        except BudgetExceeded:
            self.drafts.append(reply)
            result = "draft"
        else:
            self.outbox.append(reply)  # Local mail sink accepts immediately.
            self.ledger.settle(operation, rid, "commit")
            result = "sent"
        self.seen.add(provider_id)
        return result


def acknowledge(reply, mark):
    """Model a partner that acknowledges every accepted support reply."""
    if reply["Auto-Submitted"] != "auto-replied":
        raise RuntimeError("The support reply must identify itself as automatic")
    return message("Thanks. Please keep me posted.", "auto-replied" if mark else None)


def verify(case, label, actual, expected):
    spent, reserved = case.ledger.balance()
    observed = (actual, len(case.outbox), len(case.drafts), spent, reserved)
    if observed != expected:
        raise RuntimeError(f"{case.case_id} {label}: expected {expected}, got {observed}")
    print(case.case_id, label, *observed, sep=" | ")


def main():
    ledgers = setup()
    print("case | incoming message | decision | sent | drafts | spent | reserved")
    mailbox_ids = count(1)
    seen_ids = set()
    for case_id, mark in (("case-a", True), ("case-b", False)):
        case = SupportCase(case_id, ledgers[case_id], seen_ids)
        original_id = f"mail-{next(mailbox_ids)}"
        original = message("Did my replacement ship?")
        verify(case, "customer question", case.receive(original_id, original),
               ("sent", 1, 0, 1, 0))
        verify(case, "redelivery", case.receive(original_id, original),
               ("duplicate", 1, 0, 1, 0))
        reply = acknowledge(case.outbox[-1], mark)
        decision = case.receive(f"mail-{next(mailbox_ids)}", reply)
        if mark:
            verify(case, "marked acknowledgment", decision, ("suppressed", 1, 0, 1, 0))
        else:
            verify(case, "unmarked acknowledgment", decision, ("sent", 2, 0, 2, 0))
            next_id = f"mail-{next(mailbox_ids)}"
            next_reply = acknowledge(case.outbox[-1], mark=False)
            verify(case, "next acknowledgment", case.receive(next_id, next_reply),
                   ("draft", 2, 1, 2, 0))
            verify(case, "draft event redelivered", case.receive(next_id, next_reply),
                   ("duplicate", 2, 1, 2, 0))


if __name__ == "__main__":
    main()
