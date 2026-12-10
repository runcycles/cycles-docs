"""Run inside the accompanying Compose project. Cycles is real, the airline is local."""

from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field
import json
from threading import Barrier, Lock
from time import monotonic
from urllib.error import HTTPError
from urllib.parse import urlencode
from urllib.request import Request, urlopen
from unittest.mock import patch
from uuid import uuid4


ADMIN = "http://admin:7979/v1/admin"
RUNTIME = "http://runtime:7878/v1"
RISK = "RISK_POINTS"
ONE = {"unit": RISK, "amount": 1}
# Both routes have already authenticated this traveler in the fixture.
TRAVELER = "traveler-17"
WINDOW = (TRAVELER, "chicago", "2027-01-15")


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
    tenant = f"travel-{uuid4().hex[:12]}"
    bootstrap = {"X-Admin-API-Key": "local-flight-drill-only"}
    request(f"{ADMIN}/tenants", bootstrap, {"tenant_id": tenant, "name": "Flight drill"})

    def key(name, permissions):
        result = request(f"{ADMIN}/api-keys", bootstrap, {
            "tenant_id": tenant, "name": name, "permissions": permissions,
        })
        return {"X-Cycles-API-Key": result["key_secret"]}

    # Simulate a single UTC admission day. The travel date in WINDOW is independent.
    subject = {"tenant": tenant, "app": TRAVELER, "workflow": "day-2026-12-10"}
    scope = "/".join(f"{kind}:{value}" for kind, value in subject.items())
    request(f"{ADMIN}/budgets", key("setup", ["budgets:write"]), {
        "scope": scope, "unit": RISK, "allocated": {"unit": RISK, "amount": 3},
    })
    headers = key("booking", ["reservations:create", "reservations:commit",
                              "reservations:release", "balances:read"])
    return Ledger(headers, subject, scope)


@dataclass
class Ledger:
    headers: dict
    subject: dict
    scope: str

    def reserve(self, op):
        started = monotonic()
        hold = request(f"{RUNTIME}/reservations", self.headers, {
            "idempotency_key": f"{op}-reserve", "subject": self.subject,
            "action": {"kind": "booking.hold", "name": "place_flight_hold"},
            "estimate": ONE, "ttl_ms": 60000, "overage_policy": "REJECT",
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


class Inventory:
    def __init__(self):
        self.lock = Lock()
        self.active = {}
        self.placed = {}
        self.outcomes = {}
        self.calls = 0

    def place(self, op, flight, lose_reply):
        with self.lock:
            self.calls += 1
            if WINDOW in self.active:
                self.outcomes[op] = "occupied"
                return "occupied"
            self.active[WINDOW] = op
            self.placed[op] = flight
            self.outcomes[op] = "placed"
        if lose_reply:
            raise TimeoutError("Provider accepted the hold, then its reply was lost")
        return "placed"

    def cancel(self, op):
        with self.lock:
            if self.active.get(WINDOW) == op:
                del self.active[WINDOW]

    def lookup(self, op):
        with self.lock:
            return self.outcomes.get(op, "pending")

    def itinerary(self):
        with self.lock:
            op = self.active.get(WINDOW)
            return self.placed[op] if op else "empty"


@dataclass
class Operation:
    flight: str
    lock: Lock = field(default_factory=Lock)
    rid: str = ""
    result: str = ""


class BookingService:
    def __init__(self, ledger, inventory):
        self.ledger = ledger
        self.inventory = inventory
        self.operations = {}
        self.lock = Lock()

    def place(self, op, flight, lose_reply=False):
        with self.lock:
            entry = self.operations.setdefault(op, Operation(flight))
        with entry.lock:
            if flight != entry.flight:
                raise ValueError("An operation ID cannot change flights")
            if entry.result:
                return entry.result
            if entry.rid:
                # Resolve a previous dispatch by provider operation ID. Unknown
                # stays pending. No second dispatch or speculative release.
                result = self.inventory.lookup(op)
                if result == "pending":
                    return "pending"
            else:
                try:
                    entry.rid = self.ledger.reserve(op)
                except BudgetExceeded:
                    entry.result = "budget unavailable"
                    return entry.result
                try:
                    result = self.inventory.place(op, flight, lose_reply)
                except TimeoutError:
                    return "pending"
            try:
                self.ledger.settle(op, entry.rid, "commit" if result == "placed" else "release")
            except TimeoutError:
                return "pending"
            entry.result = result
            return result


def main():
    ledger = setup()
    inventory = Inventory()
    service = BookingService(ledger, inventory)
    start = Barrier(2)

    def route(name, flight):
        start.wait(timeout=10)
        return name, service.place(name, flight)

    def snapshot(label, expected, expected_itinerary):
        spent, reserved = ledger.balance()
        actual = (len(inventory.active), len(inventory.placed), inventory.calls, spent, reserved)
        itinerary = inventory.itinerary()
        if itinerary != expected_itinerary:
            raise RuntimeError(f"{label}: expected itinerary {expected_itinerary}, got {itinerary}")
        if actual != expected:
            raise RuntimeError(f"{label}: expected {expected}, got {actual}")
        print(f"{label:<20} " + " ".join(f"{n:>8}" for n in actual)
              + f"  {itinerary}")

    print("step                   active   placed    calls    spent reserved  itinerary")
    with ThreadPoolExecutor(max_workers=2) as pool:
        calls = [pool.submit(route, "website", "morning"), pool.submit(route, "api", "afternoon")]
        results = dict(call.result() for call in calls)
    if sorted(results.values()) != ["occupied", "placed"]:
        raise RuntimeError(f"Unexpected route results: {results}")
    winner = next(op for op in results if results[op] == "placed")
    winning_flight = "morning" if winner == "website" else "afternoon"
    snapshot("race", (1, 1, 2, 1, 0), winning_flight)
    inventory.cancel(winner)
    snapshot("cancel winner", (0, 1, 2, 1, 0), "empty")
    if service.place("second", "evening", lose_reply=True) != "pending":
        raise RuntimeError("Expected pending response")
    snapshot("lost reply", (1, 2, 3, 1, 1), "evening")
    inventory.cancel("second")
    snapshot("cancel while pending", (0, 2, 3, 1, 1), "empty")

    # Discard the first successful settlement response at the booking boundary.
    # Both this commit and the recovery replay go to the real Cycles server.
    transport = request
    commits = []

    def drop_first_commit_reply(url, headers, body=None):
        response = transport(url, headers, body)
        if url.endswith("/commit"):
            if response.get("status") != "COMMITTED" or response.get("charged") != ONE:
                raise RuntimeError(f"Unexpected commit response for {url}: {response}")
            commits.append((url, body.copy()))
            if len(commits) == 1:
                raise TimeoutError("Cycles committed the point, then its reply was lost")
        return response

    with patch(f"{__name__}.request", side_effect=drop_first_commit_reply):
        if service.place("second", "evening") != "pending":
            raise RuntimeError("Expected pending settlement")
        snapshot("lost commit reply", (0, 2, 3, 2, 0), "empty")
        if service.place("second", "evening") != "placed":
            raise RuntimeError("Lookup failed to recover the original placement")
    expected_commit = (f"{RUNTIME}/reservations/{service.operations['second'].rid}/commit",
                       {"idempotency_key": "second-commit", "actual": ONE})
    if commits != [expected_commit, expected_commit]:
        raise RuntimeError(f"Expected two identical commits for the evening hold, got {commits}")
    snapshot("commit replay", (0, 2, 3, 2, 0), "empty")
    if service.place("third", "morning") != "placed":
        raise RuntimeError("Third placement should succeed")
    inventory.cancel("third")
    if service.place("fourth", "afternoon") != "budget unavailable":
        raise RuntimeError("Fourth placement should be denied")
    snapshot("fourth refused", (0, 3, 4, 3, 0), "empty")


if __name__ == "__main__":
    main()
