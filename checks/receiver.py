"""Test-only webhook sink. A unique URL gives each test an independent attempt history."""
import base64
import json
import re
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

attempts = {}
lock = threading.Lock()
route = re.compile(r"/(deliver|records)/(retry|fail|redirect|ok)/([a-f0-9]{32})")


class Receiver(BaseHTTPRequestHandler):
    def log_message(self, fmt, *args):
        pass

    def do_POST(self):
        match = route.fullmatch(self.path)
        if not match or match[1] != "deliver":
            self.send_error(404)
            return
        size = int(self.headers.get("Content-Length", "0"))
        if not 0 <= size <= 1_048_576:
            self.send_error(413)
            return
        payload = self.rfile.read(size)
        key = (match[2], match[3])
        with lock:
            history = attempts.setdefault(key, [])
            history.append({
                "timestamp": self.headers.get("X-Gatehouse-Timestamp"),
                "signature": self.headers.get("X-Gatehouse-Signature"),
                "raw": base64.b64encode(payload).decode(), "received": time.time(),
            })
            status = 503 if match[2] == "fail" or (match[2] == "retry" and len(history) == 1) else 204
        if match[2] == "redirect":
            self.send_response(302)
            self.send_header("Location", "/deliver/ok/" + match[3])
        else:
            self.send_response(status)
        self.end_headers()

    def do_GET(self):
        match = route.fullmatch(self.path)
        if not match or match[1] != "records":
            self.send_error(404)
            return
        with lock:
            data = json.dumps(attempts.get((match[2], match[3]), [])).encode()
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)


if __name__ == "__main__":
    ThreadingHTTPServer(("0.0.0.0", 8090), Receiver).serve_forever()
