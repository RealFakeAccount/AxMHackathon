"""Run from the repository root, against a local disposable Compose stack."""
import argparse
import http.client
import json
import math
import statistics
import subprocess
import threading
import time
import uuid
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from urllib.parse import urlsplit

from checks.client import Client

CLIENTS = 50


def burst(base, method, path, token=None, body=None, *, rounds=1):
    url = urlsplit(base)
    payload = json.dumps(body).encode() if body else None
    start = threading.Barrier(CLIENTS, timeout=15)

    def exercise(_):
        conn = http.client.HTTPConnection(url.hostname, url.port, timeout=12)
        headers = {"Content-Type": "application/json"}
        if token:
            headers["Authorization"] = "Bearer " + token
        samples = []
        try:
            for wave in range(rounds):
                if method == "POST":
                    headers["Idempotency-Key"] = uuid.uuid4().hex
                start.wait()
                began = time.monotonic()
                conn.request(method, path, body=payload, headers=headers)
                response = conn.getresponse()
                raw = response.read()
                elapsed = (time.monotonic() - began) * 1000
                value = json.loads(raw)
                expected = 201 if method == "POST" else 200
                if response.status != expected:
                    start.abort()
                    raise AssertionError(f"{method} {path} returned {response.status}: {value.get('error')}")
                samples.append((elapsed, value))
        finally:
            conn.close()
        return samples

    with ThreadPoolExecutor(max_workers=CLIENTS) as pool:
        results = [sample for client_samples in pool.map(exercise, range(CLIENTS)) for sample in client_samples]
    times = sorted(elapsed for elapsed, _ in results)
    p95 = times[math.ceil(0.95 * len(times)) - 1]
    return p95, statistics.median(times), [value for _, value in results]


def run(seed, rounds):
    client = Client()
    user = client.user("Load buyer")
    token = user["token"]
    org = client.org(token)["id"]
    event = client.event(org, token)["id"]
    capacity = 20000 if seed else CLIENTS
    kind = client.ticket_type(org, event, token, quantity=capacity)["id"]
    client.publish(org, event, token)
    reads = []
    if seed:
        user_id, email = user["user"]["id"], user["user"]["email"]
        sql = Path(__file__).with_name("performance_seed.sql").read_text()
        subprocess.run(["docker", "compose", "exec", "-T", "db", "psql", "-q", "-X", "-U", "postgres",
                        "-d", "gatehouse", "-v", "ON_ERROR_STOP=1", "-v", f"org={org}", "-v", f"event={event}",
                        "-v", f"kind={kind}", "-v", f"buyer={user_id}", "-v", f"email={email}"],
                       input=sql, text=True, check=True, timeout=90)
        ledger = client.expect(200, "GET", f"/api/orgs/{org}/ledger", token=token)
        assert ledger["summary"]["gross_cents"] == 25_000_000
        order_id = ledger["items"][0]["order_id"]
        reads = [
            ("public list", "/api/events", None, "items"),
            ("public detail", f"/api/events/{event}", None, "event"),
            ("order detail", f"/api/orders/{order_id}", token, "order"),
            ("org orders", f"/api/orgs/{org}/orders", token, "items"),
            ("attendees", f"/api/orgs/{org}/events/{event}/attendees", token, "items"),
            ("ledger", f"/api/orgs/{org}/ledger", token, "summary"),
        ]
    failures = []
    for name, path, auth, field in reads:
        p95, median, results = burst(client.base, "GET", path, auth, rounds=rounds)
        for value in results:
            assert field in value
            if field == "items" or field == "summary":
                assert len(value["items"]) == 50
            if field == "summary":
                assert value["summary"]["net_cents"] == 25_000_000
        print(f"{name:16s} n={len(results):3d} p50={median:6.1f} ms p95={p95:6.1f} ms", flush=True)
        if p95 >= 500:
            failures.append(name)
    before = client.expect(200, "GET", f"/api/events/{event}")["ticket_types"][0]["remaining"]
    write_rounds = rounds if seed else 1
    p95, median, results = burst(client.base, "POST", f"/api/events/{event}/orders", token,
                                 {"items": [{"ticket_type_id": kind, "quantity": 1}]}, rounds=write_rounds)
    assert len({r["order"]["id"] for r in results}) == CLIENTS * write_rounds
    after = client.expect(200, "GET", f"/api/events/{event}")["ticket_types"][0]["remaining"]
    assert before - after == CLIENTS * write_rounds
    print(f"{'order creation':16s} n={len(results):3d} p50={median:6.1f} ms p95={p95:6.1f} ms", flush=True)
    if p95 >= 500:
        failures.append("order creation")
    if failures:
        raise SystemExit("p95 above target: " + ", ".join(failures))


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("--seeded", action="store_true", help="create the scored-size dataset in local Compose")
    parser.add_argument("--rounds", type=int, default=4, choices=range(1,21))
    args = parser.parse_args()
    run(args.seeded, args.rounds)
