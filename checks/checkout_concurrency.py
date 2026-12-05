"""Measure checkout on disposable Compose volumes using the standard 4-worker API.

Run from the repository root with python3 -m checks.checkout_concurrency.
Each JSON output line describes one verified case and its 50-buyer HTTP phases.
Use --near-sellout to run two 50-buyer bursts with stock for five complete baskets.
"""
import argparse
import itertools
import json
import os
import secrets
import subprocess
import time
from pathlib import Path

from checks.checkout_buyers import BookingCase
from checks.checkout_memory import SHAPES
from checks.checkout_observer import observe
from checks.checkout_sellout import run_sellout
from checks.client import Client
from checks.performance import CLIENTS, burst


REPLAY_SQL = """
SELECT count(*), sum(pg_column_size(i.response)),
       sum(CASE WHEN o.total_cents = 0 THEN (SELECT count(*) FROM tickets t WHERE t.order_id = o.id) ELSE 0 END)
FROM idempotency i
JOIN orders o ON o.id = coalesce(i.response->>'order_receipt_v2', i.response->>'order_receipt_v1', i.response->'order'->>'id')
JOIN events e ON e.id = o.event_id
WHERE i.operation = 'order' AND e.org_id = :'org';
"""


def warm_api(client, buyers):
    deadline = time.monotonic() + 30
    while time.monotonic() < deadline:
        try:
            if client.call("GET", "/api/health") == (200, {"status": "ok"}):
                break
        except OSError:
            pass
        time.sleep(.1)
    else:
        raise RuntimeError("API did not become ready after restart")
    requests = [("/api/me", buyer["token"], None) for buyer in buyers]
    _, _, replies = burst(client.base, "GET", requests)
    assert {r["user"]["id"] for r in replies} == {b["user"]["id"] for b in buyers}


def run(*, near_sellout=False):
    root = Path(__file__).resolve().parents[1]
    project = "gatehousebuyers" + secrets.token_hex(5)
    env = dict(os.environ, GATEHOUSE_API_PORT="0", ORDER_HOLD_SECONDS="600")
    compose = ["docker", "compose", "-p", project, "-f", str(root / "docker-compose.yml")]

    def command(*args, stdin=None, check=True):
        return subprocess.run([*compose, *args], cwd=root, env=env, input=stdin, text=True,
                              check=check, stdout=subprocess.PIPE, timeout=240).stdout.strip()

    def api_url():
        port = command("port", "api", "8080").rsplit(":", 1)[1]
        return "http://127.0.0.1:" + port

    def sql(query, **params):
        variables = [part for key, value in params.items() for part in ("-v", f"{key}={value}")]
        return command("exec", "-T", "db", "psql", "-XqAt", "-U", "postgres", "-d", "gatehouse",
                       "-v", "ON_ERROR_STOP=1", *variables, stdin=query)

    try:
        command("up", "-d", "--build", "--wait")
        client = Client(api_url())
        buyers = [client.user("Group buyer") for _ in range(CLIENTS)]

        def restart_api():
            command("restart", "api")
            client.base = api_url()
            warm_api(client, buyers)

        if near_sellout:
            run_sellout(client, buyers, restart_api, sql)
            return
        cases = list(itertools.product(SHAPES[1:], (True, False), (True, False)))
        for trial, sequence in enumerate((cases, reversed(cases)), start=1):
            for units, shared, paid in sequence:
                case = BookingCase(client, buyers, units, paid=paid, shared=shared)
                # Start each case with fresh API processes, then warm auth and DB pools
                # with the same 50 buyers. Event and buyer setup is outside the window.
                restart_api()
                api_id = command("ps", "-q", "api")
                phases = {}
                for label, place_orders in case.phases():
                    with observe(api_id) as memory:
                        http = place_orders()
                    assert len(memory["workers_before"]) == 4 and memory["workers_before"] == memory["workers_after"]
                    assert memory["worker_restarts"] == memory["oom_events"] == memory["oom_kills"] == 0
                    phases[label] = dict(http, memory=memory)
                case.verify()
                storage = sql(REPLAY_SQL, org=case.org_id)
                rows, replay_bytes, replay_tickets = map(int, storage.split("|"))
                assert rows == CLIENTS and replay_tickets == (0 if paid else CLIENTS * sum(units))
                result = dict(trial=trial, units=units, events=1 if shared else CLIENTS, paid=paid,
                              buyers=CLIENTS, issued=CLIENTS * sum(units), phases=phases,
                              replay_rows=rows, replay_storage_bytes=replay_bytes, replay_tickets=replay_tickets)
                print(json.dumps(result), flush=True)
    finally:
        command("down", "-v", "--rmi", "local", check=False)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--near-sellout", action="store_true", help="give 50 buyers stock for five baskets")
    run(near_sellout=parser.parse_args().near_sellout)
