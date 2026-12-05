"""Measure repo-root Compose startup on an empty native Docker daemon."""
import argparse
import json
import platform
import subprocess
import time
import unittest
from urllib.error import URLError
from urllib.request import urlopen


def output(*command):
    return subprocess.check_output(command, text=True).strip()


def verify_stack(arch):
    for service in ("db", "migrate", "api", "worker"):
        container_id = output("docker", "compose", "ps", "-aq", service)
        container = json.loads(output("docker", "inspect", container_id))[0]
        image_platform = output("docker", "image", "inspect", "-f", "{{.Os}}/{{.Architecture}}", container["Image"])
        if image_platform != f"linux/{arch}":
            raise RuntimeError(f"{service} ran on {image_platform}")
        state = container["State"]
        if service == "migrate":
            if state["Status"] != "exited" or state["ExitCode"] != 0:
                raise RuntimeError("Migration did not exit successfully")
        elif state["Status"] != "running":
            raise RuntimeError(f"{service} did not stay running")


def measure(arch):
    if platform.machine() != {"amd64": "x86_64", "arm64": "aarch64"}[arch]:
        raise RuntimeError(f"Expected a native {arch} runner, found {platform.machine()}")
    if output("docker", "image", "ls", "-aq") or output("docker", "volume", "ls", "-q"):
        raise RuntimeError("Cold startup requires an empty Docker image store and no volumes")

    start = time.monotonic()
    with subprocess.Popen(["docker", "compose", "up", "-d"]) as up:
        while time.monotonic() - start < 180:
            try:
                with urlopen("http://127.0.0.1:8080/api/health", timeout=1) as response:
                    if response.status == 200 and json.load(response) == {"status": "ok"}:
                        break
            except (URLError, OSError, ValueError):
                pass
            if up.poll() not in (None, 0):
                raise RuntimeError(f"Compose failed with exit code {up.returncode}")
            time.sleep(0.1)
        else:
            up.terminate()
            raise RuntimeError("Health endpoint unavailable after 180 seconds")
        elapsed = time.monotonic() - start
        print(f"Linux {arch} cold startup took **{elapsed:.2f} seconds** (limit <60 seconds).", flush=True)
        if up.wait(timeout=90):
            raise RuntimeError("Compose failed after the health check")

    verify_stack(arch)
    suite = unittest.defaultTestLoader.loadTestsFromNames([
        "checks.test_sale.LastTicketTest.test_last_ticket_and_double_payment_balance",
        "checks.test_addendum_b.AddendumBSale.test_seated_promo_transfer_refund_and_event_cancellation",
    ])
    if not unittest.TextTestRunner(verbosity=2).run(suite).wasSuccessful():
        raise RuntimeError("HTTP smoke tests failed")
    if elapsed >= 60:
        raise RuntimeError(f"Cold startup exceeded the 60-second target on {arch}")


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("arch", choices=("amd64", "arm64"))
    measure(parser.parse_args().arch)
