"""Start a bounded set of local operations together and report observed latency."""
import math
import statistics
import threading
import time
from concurrent.futures import ThreadPoolExecutor


def race(clients, operation):
    """Call operation(index) once per client. Give each I/O call its own timeout."""
    if not 2 <= clients <= 32:
        raise ValueError("Choose 2–32 concurrent clients.")
    ready = threading.Barrier(clients, timeout=10)

    def timed(index):
        ready.wait()
        start = time.perf_counter()
        value = operation(index)
        return value, (time.perf_counter() - start) * 1000

    with ThreadPoolExecutor(max_workers=clients) as pool:
        samples = list(pool.map(timed, range(clients)))
    latencies = sorted(duration for _, duration in samples)
    p95 = latencies[math.ceil(0.95 * clients) - 1]
    print(f"{clients} concurrent calls: p50={statistics.median(latencies):.1f}ms, p95={p95:.1f}ms")
    return [value for value, _ in samples]
