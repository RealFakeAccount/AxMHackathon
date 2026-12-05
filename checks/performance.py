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


def burst(base, method, requests, *, rounds=1):
    url = urlsplit(base)
    start = threading.Barrier(CLIENTS, timeout=15)

    def exercise(request):
        path, token, body = request
        payload = json.dumps(body).encode() if body else None
        conn = http.client.HTTPConnection(url.hostname, url.port, timeout=12)
        headers = {"Content-Type": "application/json"}
        if token:
            headers["Authorization"] = "Bearer " + token
        samples = []
        try:
            for _ in range(rounds):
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
        results = [sample for client_samples in pool.map(exercise, requests) for sample in client_samples]
    times = sorted(elapsed for elapsed, _ in results)
    p95 = times[math.ceil(0.95 * len(times)) - 1]
    return p95, statistics.median(times), [value for _, value in results]


def seed_teams(client, org, owner, event):
    teams = f"/api/orgs/{org}/teams"
    def create(name, parent=None):
        return client.expect(201, "POST", teams, {"name": name, "parent_team_id": parent}, owner)["team"]["id"]

    root = create("Concerts")
    child = create("Local shows", root)
    other = create("Sports")
    lead = client.user("Concerts lead")
    client.expect(201, "POST", f"/api/orgs/{org}/members", {"email": lead["user"]["email"], "role": "staff"}, owner)
    client.expect(201, "POST", f"{teams}/{root}/members", {"user_id": lead["user"]["id"], "role": "lead"}, owner)
    client.expect(200, "PATCH", f"/api/orgs/{org}/events/{event}", {"team_id": child}, owner)
    return lead["token"], other


def seated_promo_burst(client, org, owner, buyers):
    event = client.event(org, owner, tax_rate_bps=1000)["id"]
    admin = f"/api/orgs/{org}/events/{event}"
    labels = [f"B-{i}" for i in range(len(buyers))]
    kind = client.expect(201, "POST", admin + "/ticket-types",
                         {"name": "Balcony", "seats": labels, "price_cents": 101, "fee_cents": 9}, owner)["ticket_type"]
    client.expect(201, "POST", admin + "/promo-codes",
                  {"code": "HALF", "discount_type": "percent", "discount_value": 50, "max_redemptions": len(buyers)}, owner)
    client.publish(org, event, owner)
    requests = [(f"/api/events/{event}/orders", buyer,
                 {"items": [{"ticket_type_id": kind["id"], "seats": [label]}], "promo_code": "half"})
                for buyer, label in zip(buyers, labels)]
    p95, median, replies = burst(client.base, "POST", requests)
    assert len({r["order"]["id"] for r in replies}) == len(buyers)
    assert all(r["order"]["total_cents"] == 66 and r["order"]["status"] == "pending" for r in replies)
    path = f"/api/events/{event}/ticket-types/{kind['id']}/seats?limit=100"
    assert client.expect(200, "GET", path)["items"] == [{"label": label, "status": "held"} for label in labels]
    assert client.expect(200, "GET", admin + "/promo-codes", token=owner)["items"][0]["redemptions"] == len(buyers)
    print(f"{'seated promo':16s} n={len(replies):3d} p50={median:6.1f} ms p95={p95:6.1f} ms", flush=True)
    return p95


def run(seed, rounds):
    client = Client()
    user = client.user("Load buyer")
    token = user["token"]
    buyer_tokens = [client.user("Load buyer")["token"] for _ in range(CLIENTS)]
    organization = client.org(token)
    org = organization["id"]
    event = client.event(org, token)["id"]
    capacity = 20000 if seed else CLIENTS
    kind = client.ticket_type(org, event, token, quantity=capacity)["id"]
    client.publish(org, event, token)
    reads = []
    if seed:
        user_id, email = user["user"]["id"], user["user"]["email"]
        lead, other_team = seed_teams(client, org, token, event)
        sql = Path(__file__).with_name("performance_seed.sql").read_text()
        subprocess.run(["docker", "compose", "exec", "-T", "db", "psql", "-q", "-X", "-U", "postgres",
                        "-d", "gatehouse", "-v", "ON_ERROR_STOP=1", "-v", f"org={org}", "-v", f"event={event}",
                        "-v", f"kind={kind}", "-v", f"buyer={user_id}", "-v", f"email={email}",
                        "-v", f"other_team={other_team}"],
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
            ("lead org orders", f"/api/orgs/{org}/orders", lead, "items"),
            ("lead ledger", f"/api/orgs/{org}/ledger", lead, "summary"),
        ]
    failures = []
    for name, path, auth, field in reads:
        p95, median, results = burst(client.base, "GET", [(path, auth, None)] * CLIENTS, rounds=rounds)
        for value in results:
            assert field in value
            if field == "items" or field == "summary":
                assert len(value["items"]) == 50
            if field == "summary":
                assert value["summary"]["net_cents"] == (12_500_000 if auth == lead else 25_000_000)
            if name == "lead org orders":
                assert all(order["event_id"] == event for order in value["items"])
        print(f"{name:16s} n={len(results):3d} p50={median:6.1f} ms p95={p95:6.1f} ms", flush=True)
        if p95 >= 500:
            failures.append(name)
    before = client.expect(200, "GET", f"/api/events/{event}")["ticket_types"][0]["remaining"]
    write_rounds = rounds if seed else 1
    body = {"items": [{"ticket_type_id": kind, "quantity": 1}]}
    orders = [(f"/api/events/{event}/orders", buyer, body) for buyer in buyer_tokens]
    p95, median, results = burst(client.base, "POST", orders, rounds=write_rounds)
    assert len({r["order"]["id"] for r in results}) == CLIENTS * write_rounds
    after = client.expect(200, "GET", f"/api/events/{event}")["ticket_types"][0]["remaining"]
    assert before - after == CLIENTS * write_rounds
    print(f"{'order creation':16s} n={len(results):3d} p50={median:6.1f} ms p95={p95:6.1f} ms", flush=True)
    if p95 >= 500:
        failures.append("order creation")
    if seed:
        events = client.expect(200, "GET", "/api/events?limit=100&org=" + organization["slug"])["items"]
        others = [e for e in events if e["id"] != event]
        assert len(others) == 99
        orders = []
        remaining = {}
        for other, buyer in zip(others, buyer_tokens):
            detail_path = "/api/events/" + other["id"]
            tt = client.expect(200, "GET", detail_path)["ticket_types"][0]
            orders.append((detail_path + "/orders", buyer, {"items": [{"ticket_type_id": tt["id"], "quantity": 1}]}))
            remaining[detail_path] = tt["remaining"]
        spread_p95, median, results = burst(client.base, "POST", orders)
        assert len({r["order"]["id"] for r in results}) == CLIENTS
        for detail_path, original in remaining.items():
            assert client.expect(200, "GET", detail_path)["ticket_types"][0]["remaining"] == original - 1
        print(f"{'spread orders':16s} n={len(results):3d} p50={median:6.1f} ms p95={spread_p95:6.1f} ms", flush=True)
        if spread_p95 >= 500:
            failures.append("spread orders")
        if seated_promo_burst(client, org, token, buyer_tokens) >= 500:
            failures.append("seated promo")
    if failures:
        raise SystemExit("p95 above target: " + ", ".join(failures))


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("--seeded", action="store_true", help="create the scored-size dataset in local Compose")
    parser.add_argument("--rounds", type=int, default=4, choices=range(1,21))
    args = parser.parse_args()
    run(args.seeded, args.rounds)
