import logging
import signal
from threading import Event, Thread

from .inventory import sweep
from .webhooks import deliver_one


def run():
    stopped = Event()
    for sig in (signal.SIGINT, signal.SIGTERM):
        signal.signal(sig, lambda *_: stopped.set())

    def poll(operation, interval):
        while not stopped.is_set():
            try:
                if operation():
                    continue
            except Exception as exc:
                logging.error("Worker %s failed (%s)", operation.__name__, type(exc).__name__)
            stopped.wait(interval)

    # One delivery thread takes due jobs across all organizations. A slow
    # destination can delay the next organization's notification.
    jobs = [Thread(target=poll, args=(sweep, 0.25), daemon=True),
            Thread(target=poll, args=(deliver_one, 0.15), daemon=True)]
    for job in jobs:
        job.start()
    stopped.wait()
    for job in jobs:
        job.join(timeout=6)


if __name__ == "__main__":
    run()
