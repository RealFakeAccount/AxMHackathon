"""Judge a committed checkout with fresh, private Compose volumes and ephemeral ports."""
import argparse
import hashlib
import os
import secrets
import subprocess
import sys
import tempfile
import time
from pathlib import Path

if __package__:
    from .client import Client
    from .database_roles import create_legacy_sale, verify_runtime, verify_upgraded_sale
else:
    from client import Client
    from database_roles import create_legacy_sale, verify_runtime, verify_upgraded_sale


def rehearse(repo, checkout, *, upgrade=False):
    project = "gatehousecheck" + secrets.token_hex(6)
    env = dict(os.environ, COMPOSE_PROJECT_NAME=project, GATEHOUSE_API_PORT="0", GATEHOUSE_RECEIVER_PORT="0")
    for key in ("COMPOSE_FILE", "ORDER_HOLD_SECONDS", "WEBHOOK_ALLOWED_HOSTS", "WEBHOOK_RETRY_BASE_SECONDS",
                "GATEHOUSE_URL", "GATEHOUSE_TEST_RECEIVER", "GATEHOUSE_SHORT_HOLD_TEST"):
        env.pop(key, None)
    subprocess.run(["git", "clone", "--quiet", "--no-hardlinks", str(repo), str(checkout)],
                   check=True, timeout=30)
    revision = subprocess.check_output(["git", "rev-parse", "--short", "HEAD"], cwd=checkout, text=True).strip()
    print(f"Checking committed revision {revision}", flush=True)
    base = ["docker", "compose", "-p", project, "-f", "docker-compose.yml"]
    overlay = base + ["-f", "checks/compose.receiver.yml"]

    def command(args, *, timeout=120, capture=False, check=True, stdin_text=None):
        return subprocess.run(args, cwd=checkout, env=env, timeout=timeout,
                              capture_output=capture, text=True, check=check, input=stdin_text)

    def endpoint(service, port, args=base):
        target = command([*args, "port", service, str(port)], capture=True).stdout.strip().splitlines()[0]
        return "http://127.0.0.1:" + target.rsplit(":", 1)[-1]

    def ready():
        client = Client(endpoint("api", 8080))
        deadline = time.monotonic() + 55
        while time.monotonic() < deadline:
            try:
                if client.call("GET", "/api/health") == (200, {"status": "ok"}):
                    return client
            except (TimeoutError, OSError):
                pass
            time.sleep(.1)
        raise AssertionError("Gatehouse did not report ready")

    try:
        start = time.monotonic()
        command([*base, "up", "-d"], timeout=120)
        client = ready()
        elapsed = time.monotonic() - start
        print(f"Fresh clone startup {elapsed:.2f} s", flush=True)
        if elapsed >= 60:
            raise AssertionError("Startup exceeded 60 s")
        # A release pin can otherwise leave the suite green against stale application code.
        release_files = [checkout / "requirements.txt", *checkout.glob("app/**/*.py"), *checkout.glob("db/*.sql")]
        expected = {str(p.relative_to(checkout)): hashlib.sha256(p.read_bytes()).hexdigest() for p in release_files}
        files = command([*base, "exec", "-T", "api", "sh", "-ec",
                         "find app -name '*.py' -exec sha256sum {} + && sha256sum db/*.sql requirements.txt"],
                        capture=True).stdout.splitlines()
        actual = {name: digest for digest, name in (line.split(maxsplit=1) for line in files)}
        assert actual == expected, "The runtime image does not match this checkout. Publish and pin its current source."
        verify_runtime(command, base)
        for service in ("api", "worker"):
            package = command([*base, "exec", "-T", service, "dpkg-query", "-W", "-f=${Version}", "libssl3t64"],
                              capture=True).stdout.strip()
            command([*base, "exec", "-T", service, "dpkg", "--compare-versions", package, "ge", "3.5.10-1~deb13u1"])
            tls = command([*base, "exec", "-T", service, "python", "-c", "import ssl; print(ssl.OPENSSL_VERSION)"],
                          capture=True).stdout.strip()
            driver = command([*base, "exec", "-T", service, "python", "-c",
                              "from importlib.util import find_spec\nfrom psycopg import pq\n"
                              "assert pq.__impl__ == 'c'\n"
                              "assert all(find_spec(m) is None for m in ('pip', 'ensurepip'))\n"
                              "print(pq.version_pretty(pq.version()))"], capture=True).stdout.strip()
            print(f"{service}: libssl3t64 {package}, Python TLS {tls}, system libpq {driver}", flush=True)
        password = secrets.token_urlsafe(32)
        user = client.user("Persistence fixture", password=password)
        org = client.org(user["token"])
        command([*base, "restart"])
        client = ready()
        saved = client.expect(200, "GET", "/api/orgs/" + org["id"], token=user["token"])
        assert saved["org"] == org
        logs = command([*base, "logs", "--no-color"], capture=True).stdout
        assert user["token"] not in logs and password not in logs, "A synthetic credential appeared in logs"
        command([*base, "down", "-v"])
        fixture = create_legacy_sale(checkout, project, command) if upgrade else None
        env.update(ORDER_HOLD_SECONDS="8", GATEHOUSE_TEST_RECEIVER="1", GATEHOUSE_SHORT_HOLD_TEST="1",
                   GATEHOUSE_RESTART_TEST_PROJECT=project)
        command([*overlay, "up", "-d", "--wait"])
        client = ready()
        verify_runtime(command, overlay)
        if fixture is not None:
            verify_upgraded_sale(client, fixture, command, overlay)
        assert client.call("GET", "/api/me", token=user["token"])[0] == 401
        print("Restart preserved the organization and session. Volume reset invalidated the session.", flush=True)
        env["GATEHOUSE_URL"] = client.base
        env["GATEHOUSE_RECEIVER_URL"] = endpoint("receiver", 8090, overlay)
        env["GATEHOUSE_RECEIVER_PORT"] = env["GATEHOUSE_RECEIVER_URL"].rsplit(":", 1)[-1]
        for name in ("webhook_authorization.py", "checkout_transactions.py", "privileged_writes.py",
                     "cancellation_delivery.py", "team_name_compat.py"):
            component = checkout / "checks" / name
            command([*overlay, "exec", "-T", "api", "python", "-"], stdin_text=component.read_text())
        command([sys.executable, "-m", "unittest", "discover", "-v", "-s", "checks", "-t", "."], timeout=200)
        command([sys.executable, "-m", "checks.performance", "--seeded"], timeout=120)
        logs = command([*overlay, "logs", "--no-color", "api", "worker"], capture=True).stdout
        assert all(value not in logs for value in [password, "4242424242424242", "4000000000000002"])
    finally:
        command([*overlay, "down", "-v", "--remove-orphans", "--rmi", "local"], check=False)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--upgrade", action="store_true",
                        help="also upgrade a disposable volume from the original 16.13 release (requires its Git history)")
    args = parser.parse_args()
    with tempfile.TemporaryDirectory(prefix="gatehouse-judge-") as temp:
        rehearse(Path(__file__).resolve().parents[1], Path(temp) / "repo", upgrade=args.upgrade)
