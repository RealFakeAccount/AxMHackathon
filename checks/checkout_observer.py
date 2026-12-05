"""Sample a Gunicorn API container from a separate, read-only Linux cgroup."""
import json
import os
import select
import subprocess
import sys
from contextlib import contextmanager
from pathlib import Path


def sample():
    proc = Path("/proc")
    if (proc / "1/comm").read_text().strip() != "gunicorn":
        raise RuntimeError("Expected the Gunicorn master at PID 1")
    target = (proc / "1/cgroup").read_text().strip()
    if not target.startswith("0::/") or target == (proc / "self/cgroup").read_text().strip():
        raise RuntimeError("Expected a separate observer cgroup and cgroup v2")
    group = Path("/sys/fs/cgroup") / target.removeprefix("0::/")
    current = group / "memory.current"
    lifetime = group / "memory.peak"
    children = proc / "1/task/1/children"
    page_size = os.sysconf("SC_PAGE_SIZE")

    def oom_counts():
        return {key: int(value) for key, value in
                (line.split() for line in (group / "memory.events").read_text().splitlines())}

    def worker_sample():
        workers = {}
        for pid in children.read_text().split():
            try:
                workers[int(pid)] = int((proc / pid / "statm").read_text().split()[1]) * page_size
            except FileNotFoundError:
                continue  # A worker exited between reading the child list and its memory usage.
        return workers

    events = oom_counts()
    kernel_before = int(lifetime.read_text())
    first = worker_sample()
    if not first:
        raise RuntimeError("Expected at least one Gunicorn worker")
    before = int(current.read_text())
    peak = before
    worker_peak = max(first.values())
    seen = set(first)
    count = 1
    print("ready", flush=True)
    while True:
        stop, _, _ = select.select([sys.stdin], [], [], 0.005)
        after = int(current.read_text())
        workers = worker_sample()
        peak = max(peak, after)
        worker_peak = max(worker_peak, max(workers.values(), default=0))
        seen.update(workers)
        count += 1
        if stop:
            break
    kernel_after = int(lifetime.read_text())
    final_events = oom_counts()
    print(json.dumps({
        "before_bytes": before, "peak_bytes": peak, "after_bytes": after,
        "samples": count, "interval_ms": 5,
        "kernel_peak_before_bytes": kernel_before, "kernel_peak_after_bytes": kernel_after,
        "max_worker_rss_bytes": worker_peak, "max_worker_rss_before_bytes": max(first.values()),
        "max_worker_rss_after_bytes": max(workers.values(), default=0), "workers_before": sorted(first),
        "workers_after": sorted(workers), "worker_restarts": len(seen - first.keys()),
        "oom_kills": final_events["oom_kill"] - events["oom_kill"],
        "oom_events": final_events["oom"] - events["oom"],
    }))


@contextmanager
def observe(container_id):
    """Fill the yielded dict at exit. peak_bytes is sampled, memory.peak is lifetime."""
    image = subprocess.check_output(["docker", "inspect", "--format", "{{.Image}}", container_id],
                                    text=True, timeout=10).strip()
    command = ["docker", "run", "--rm", "-i", "--pull", "never", "--network", "none",
               "--pid", f"container:{container_id}", "--cgroupns", "host", "--read-only",
               "--cap-drop", "ALL", "--security-opt", "no-new-privileges",
               "--mount", f"type=bind,source={Path(__file__).resolve()},target=/observer.py,readonly",
               "--entrypoint", "python", image, "-I", "/observer.py"]
    result = {}
    with subprocess.Popen(command, stdin=subprocess.PIPE, stdout=subprocess.PIPE, text=True) as process:
        if not select.select([process.stdout], [], [], 30)[0]:
            process.terminate()
            raise TimeoutError("Waiting for the checkout memory observer")
        if process.stdout.readline().strip() != "ready":
            raise RuntimeError("Checkout memory observer exited during startup")
        try:
            yield result
        finally:
            output, _ = process.communicate("\n", timeout=15)
            if process.returncode:
                raise RuntimeError(f"Checkout memory observer exited {process.returncode}")
            result.update(json.loads(output))


if __name__ == "__main__":
    sample()
