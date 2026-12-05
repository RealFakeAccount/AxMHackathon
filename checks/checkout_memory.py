"""Measure valid checkout shapes on a disposable single-worker Compose stack.

Run python3 -m checks.checkout_memory from the repo root (Linux containers).
Only the diagnostic API mounts this file. RSS covers request handling through JSON
serialization; it excludes database/client memory and subsequent socket writes.
"""
import json
import os
import secrets
import statistics
import subprocess
import tempfile
import time
from collections import defaultdict
from pathlib import Path
from urllib.request import Request, urlopen


SHAPES = ((1,), (10, 10), (25, 25, 25, 25))
NAMES = ("Adult", "Youth", "Senior", "Student")
REPEATS = 3


def diagnostic_app():
    import tracemalloc
    from flask import g, request
    from app import create_app

    app = create_app()

    def high_water_kib():
        for line in Path("/proc/self/status").read_text().splitlines():
            if line.startswith("VmHWM:"):
                return int(line.split()[1])
        raise RuntimeError("Linux VmHWM unavailable")

    @app.before_request
    def start_measurement():
        mode = request.headers.get("X-Memory-Probe")
        if mode == "rss":
            # Linux clear_refs=5 resets only this worker's RSS high-water mark.
            Path("/proc/self/clear_refs").write_text("5")
            g.initial_peak = high_water_kib()
        elif mode == "heap":
            tracemalloc.start()

    @app.after_request
    def end_measurement(response):
        mode = request.headers.get("X-Memory-Probe")
        if mode == "rss":
            response.headers["X-Start-KiB"] = str(g.initial_peak)
            response.headers["X-Peak-KiB"] = str(high_water_kib())
        elif mode == "heap":
            _, peak = tracemalloc.get_traced_memory()
            tracemalloc.stop()
            response.headers["X-Traced-Bytes"] = str(peak)
        return response

    return app


def trial(client, token, units, paid, mode, samples):
    count = sum(units)
    shape = "+".join(map(str, units))
    setup = time.perf_counter()
    org = client.org(token)["id"]
    event = client.event(org, token)["id"]
    prices = [2500 - 250 * index if paid else 0 for index in range(len(units))]
    lines = []
    for index, quantity in enumerate(units):
        tt = client.ticket_type(org, event, token, name=NAMES[index], quantity=quantity,
                                price_cents=prices[index], max_per_order=max(10, quantity))
        lines.append({"ticket_type_id": tt["id"], "quantity": quantity})
    client.publish(org, event, token)
    setup_seconds = time.perf_counter() - setup

    def measure(label, method, path, status, body=None, key=None):
        headers = {"Authorization": "Bearer " + token, "X-Memory-Probe": mode, "Content-Type": "application/json"}
        if key:
            headers["Idempotency-Key"] = key
        request = Request(client.base + path, method=method, headers=headers,
                          data=json.dumps(body).encode() if body is not None else None)
        start = time.perf_counter()
        with urlopen(request, timeout=15) as response:
            raw = response.read()
            elapsed_ms = (time.perf_counter() - start) * 1000
            assert response.status == status
            sample = samples[shape, label, mode]
            if mode == "rss":
                before = int(response.headers["X-Start-KiB"])
                peak = int(response.headers["X-Peak-KiB"])
                sample.append((elapsed_ms, len(raw), peak, peak - before))
            else:
                sample.append(int(response.headers["X-Traced-Bytes"]))
        return json.loads(raw)

    kind = "paid" if paid else "free"
    path = f"/api/events/{event}/orders"
    key = secrets.token_hex(16)
    body = {"items": lines}
    created = measure(kind + " create", "POST", path, 201, body, key)
    order_path = "/api/orders/" + created["order"]["id"]
    issued = created
    if paid:
        assert created["order"]["status"] == "pending" and not created["tickets"]
        issued = measure("payment", "POST", order_path + "/pay", 200, {"card_number": "4242424242424242"})
    assert issued["order"]["status"] == "paid"
    assert len({t["id"] for t in issued["tickets"]}) == count
    client.expect(200, "POST", f"/api/orgs/{org}/events/{event}/check-in",
                  {"code": issued["tickets"][0]["code"]}, token)
    assert measure(kind + " replay", "POST", path, 201, body, key) == created
    detail = measure(kind + " detail", "GET", order_path, 200)
    assert len(detail["tickets"]) == count
    assert sum(t["status"] == "checked_in" for t in detail["tickets"]) == 1
    remaining = client.expect(200, "GET", f"/api/events/{event}")["ticket_types"]
    assert len(remaining) == len(lines) and all(t["remaining"] == 0 for t in remaining)
    ledger = client.expect(200, "GET", f"/api/orgs/{org}/ledger", token=token)
    total = sum(price * n for price, n in zip(prices, units))
    assert len(ledger["items"]) == int(paid)
    assert ledger["summary"] == {"fees_cents": 0, "tax_cents": 0, "gross_cents": total, "net_cents": total, "refunded_cents": 0}
    return setup_seconds


def run():
    from checks.client import Client

    root = Path(__file__).resolve().parents[1]
    project = "gatehousememory" + secrets.token_hex(5)
    env = dict(os.environ, GATEHOUSE_API_PORT="0", ORDER_HOLD_SECONDS="600")
    samples = defaultdict(list)
    setup_seconds = 0
    with tempfile.TemporaryDirectory(prefix="gatehouse-memory-") as tmp:
        override = Path(tmp) / "probe.json"
        override.write_text(json.dumps({"services": {"api": {
            "command": ["gunicorn", "--bind", "0.0.0.0:8080", "--no-control-socket", "--worker-class", "gthread",
                        "--workers", "1", "--threads", "1", "memory_probe:diagnostic_app()"],
            "volumes": [f"{Path(__file__).resolve()}:/srv/gatehouse/memory_probe.py:ro"],
        }}}))
        compose = ["docker", "compose", "-p", project, "-f", "docker-compose.yml", "-f", str(override)]

        def cmd(args, *, check=True):
            return subprocess.run(compose + args, cwd=root, env=env, check=check, text=True, timeout=180)

        try:
            cmd(["up", "-d", "--build", "--wait", "api"])
            port = subprocess.check_output(compose + ["port", "api", "8080"], cwd=root, env=env,
                                           text=True, timeout=10).strip().rsplit(":", 1)[-1]
            cmd(["exec", "-T", "api", "python", "-c", "import ssl, sys; print(sys.version.split()[0], ssl.OPENSSL_VERSION)"])
            client = Client("http://127.0.0.1:" + port)
            token = client.user("Group purchaser")["token"]
            for mode in ("rss", "heap"):
                for repeat in range(REPEATS):
                    # Alternate booking sizes to avoid systematically measuring the largest last.
                    shapes = SHAPES if repeat % 2 == 0 else reversed(SHAPES)
                    for units in shapes:
                        for paid in (True, False):
                            setup_seconds += trial(client, token, units, paid, mode, samples)
        finally:
            cmd(["down", "-v", "--rmi", "local"], check=False)
    print(f"Fixture creation: {setup_seconds:.2f}s total for {REPEATS * len(SHAPES) * 4} bookings")
    print("Three samples per cell; wall time median, sizes and memory maxima.")
    print("units          operation     wall_ms   body_B  peak_RSS_MiB  RSS_rise_KiB  traced_peak_KiB")
    for units in SHAPES:
        shape = "+".join(map(str, units))
        for label in ("paid create", "payment", "paid replay", "paid detail", "free create", "free replay", "free detail"):
            times, sizes, peaks, rises = zip(*samples[shape, label, "rss"])
            traced = max(samples[shape, label, "heap"]) / 1024
            print(f"{shape:14} {label:11} {statistics.median(times):8.2f} {max(sizes):8} "
                  f"{max(peaks)/1024:13.2f} {max(rises):13} {traced:16.1f}")


if __name__ == "__main__":
    run()
