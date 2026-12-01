# Copied unchanged from runcycles/cycles-server-events v0.1.25.32, tools/load-test/dispatch.py
# (Apache License 2.0). Runs inside the Compose project in this directory.
"""Run inside the isolated Compose project. All timings use the driver's monotonic clock."""

import json
import math
import os
import threading
import time
import uuid
from datetime import datetime, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

from redis import Redis


TENANTS = int(os.getenv("LOAD_TENANTS", "8"))
WORK_KEYS = (
    "dispatch:pending", "dispatch:processing", "dispatch:retry",
    "dispatch:recovery:staged", "dispatch:ordering:members", "dispatch:failed",
    "dispatch:send:members", "dispatch:send:ready", "dispatch:sending",
)


class Receiver(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def do_POST(self):
        self.rfile.read(int(self.headers["Content-Length"]))
        with self.server.lock:
            self.server.receipts.append((self.headers["X-Cycles-Event-Id"], time.monotonic()))
        delay_ms = int(self.path.removeprefix("/webhook/"))
        if delay_ms:
            time.sleep(delay_ms / 1000)
        self.send_response(204)
        self.send_header("Content-Length", "0")
        self.end_headers()

    def log_message(self, *args):
        pass


def seed(db, count, slow_ms):
    prefix = uuid.uuid4().hex
    now = datetime.now(timezone.utc).isoformat()
    batch = db.pipeline(transaction=False)
    subscriptions = []
    for index in range(TENANTS):
        tenant = f"tenant_{prefix}_{index}"
        sub = f"sub_{tenant}"
        subscriptions.append((tenant, sub))
        batch.set("webhook:" + sub, json.dumps({
            "subscription_id": sub, "tenant_id": tenant, "status": "ACTIVE",
            "event_types": ["tenant.created"],
            "url": f"http://load:8080/webhook/{slow_ms if index == 0 else 0}",
        }))
        batch.set("webhook:secret:" + sub, "benchmark-secret")
        batch.sadd("webhooks:" + tenant, sub)

    ids = []
    for index in range(count):
        tenant, sub = subscriptions[index % TENANTS]
        suffix = f"{prefix}_{index}"
        event, delivery = "evt_" + suffix, "del_" + suffix
        ids.append((event, delivery))
        batch.set("event:" + event, json.dumps({
            "event_id": event, "event_type": "tenant.created", "category": "tenant",
            "tenant_id": tenant, "timestamp": now, "source": "load-test",
            "data": {"tenant_id": tenant, "new_status": "ACTIVE"},
        }))
        batch.set("delivery:" + delivery, json.dumps({
            "delivery_id": delivery, "subscription_id": sub, "event_id": event,
            "event_type": "tenant.created", "status": "PENDING", "attempts": 0,
            "attempted_at": now,
        }))
    batch.execute()
    return ids


def percentile(values, p):
    return sorted(values)[math.ceil(len(values) * p / 100) - 1]


def trial(db, receiver, label, count, rate, slow_ms):
    ids = seed(db, count, slow_ms)
    with receiver.lock:
        receiver.receipts.clear()
    started = time.monotonic()
    enqueued = {}
    for index, (event, delivery) in enumerate(ids):
        if rate:
            remaining = started + index / rate - time.monotonic()
            if remaining > 0:
                time.sleep(remaining)
        enqueued[event] = time.monotonic()
        db.lpush("dispatch:pending", delivery)

    offered_until = time.monotonic()
    # Bound a stalled run while allowing every slow request its full delay.
    deadline = offered_until + 60 + count * (0.15 + slow_ms / (1000 * TENANTS))
    while db.exists(*WORK_KEYS):
        if db.llen("dispatch:failed") or time.monotonic() > deadline:
            raise RuntimeError(f"{label} failed to drain: {db.llen('dispatch:pending')} pending, "
                               f"{db.llen('dispatch:failed')} quarantined")
        time.sleep(0.02)
    drained = time.monotonic()

    with receiver.lock:
        receipts = list(receiver.receipts)
    expected = [event for event, _ in ids]
    actual = [event for event, _ in receipts]
    if sorted(actual) != sorted(expected):
        raise ValueError(f"{label}: missing, duplicated or unexpected webhook IDs")
    tenant_by_event = {event: index % TENANTS for index, event in enumerate(expected)}
    for tenant in range(TENANTS):
        observed = [event for event in actual if tenant_by_event[event] == tenant]
        if observed != expected[tenant::TENANTS]:
            raise ValueError(f"{label}: out-of-order requests for tenant {tenant}")
    for row in db.mget(["delivery:" + delivery for _, delivery in ids]):
        data = json.loads(row)
        if (data["status"], data["attempts"], data["response_status"]) != ("SUCCESS", 1, 204):
            raise ValueError(f"{label}: unexpected final delivery state: {data}")

    # Exclude tenant zero in both samples. Time stops when the receiver
    # has read the POST, before any artificial delay or Redis acknowledgement.
    healthy_ms = [(received - enqueued[event]) * 1000 for event, received in receipts
                  if tenant_by_event[event] != 0]
    healthy_received = [received for event, received in receipts if tenant_by_event[event] != 0]
    result = {
        "trial": label, "count": count, "target_per_s": rate, "slow_ms": slow_ms, "tenants": TENANTS,
        "healthy_received_per_s": round(len(healthy_received) / (max(healthy_received) - started), 2),
        "healthy_pending_at_last_enqueue": sum(t > offered_until for t in healthy_received),
        "offered_per_s": round((count - 1) / (enqueued[expected[-1]] - enqueued[expected[0]]), 2),
        "completed_per_s": round(count / (drained - started), 2),
        "healthy_p50_ms": round(percentile(healthy_ms, 50), 1),
        "healthy_p95_ms": round(percentile(healthy_ms, 95), 1),
        "healthy_p99_ms": round(percentile(healthy_ms, 99), 1),
        "pending_receipt_at_last_enqueue": sum(t > offered_until for _, t in receipts),
        "drain_after_input_s": round(drained - offered_until, 2),
    }
    print(json.dumps(result), flush=True)
    target_ms = float(os.getenv("LOAD_HEALTHY_P95_LIMIT_MS", "0"))
    if label != "warmup" and target_ms > 0 and percentile(healthy_ms, 95) > target_ms:
        raise ValueError(f"{label}: healthy p95 exceeds {target_ms} ms")


def main():
    count = int(os.environ["LOAD_COUNT"])
    rate = float(os.environ["LOAD_RATE"])
    repeats = int(os.environ["LOAD_REPEATS"])
    slow_ms = int(os.environ["LOAD_SLOW_MS"])
    if not 2 <= TENANTS <= count or not math.isfinite(rate) or rate < 0 or repeats < 1 or not 0 < slow_ms < 30000:
        raise ValueError("Require 2 <= tenants <= count, finite rate >= 0, repeats >= 1 and 0 < slow_ms < 30000")
    db = Redis(host="redis", decode_responses=True, socket_timeout=5)
    db.set("config:webhook-security", '{"allow_http":true,"blocked_cidr_ranges":[]}')
    with ThreadingHTTPServer(("", 8080), Receiver) as receiver:
        receiver.receipts = []
        receiver.lock = threading.Lock()
        threading.Thread(target=receiver.serve_forever, daemon=True).start()
        try:
            trial(db, receiver, "warmup", max(32, TENANTS), 0, 0)
            for repeat in range(1, repeats + 1):
                # Alternate phase order to reduce bias from JVM warmup.
                for delay in ((0, slow_ms) if repeat % 2 else (slow_ms, 0)):
                    trial(db, receiver, f"{repeat}-{'mixed' if delay else 'fast'}", count, rate, delay)
        finally:
            receiver.shutdown()
            db.close()


if __name__ == "__main__":
    main()
