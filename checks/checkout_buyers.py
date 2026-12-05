"""Fixtures and HTTP batches for the isolated 50-buyer checkout memory check."""
import json
import math
import time
import uuid
from collections import Counter
from concurrent.futures import ThreadPoolExecutor
from functools import partial
from http.client import HTTPConnection
from threading import Barrier
from urllib.parse import urlsplit

from checks.checkout_memory import NAMES
from checks.performance import CLIENTS


def batch_stats(replies):
    times = sorted(ms for ms, _, _ in replies)
    return {"requests": len(replies), "p95_ms": times[math.ceil(.95 * len(times)) - 1],
            "response_bytes": sum(len(raw) for _, _, raw in replies)}


class BookingCase:
    def __init__(self, client, buyers, units, paid, shared, *, stock_baskets=None):
        assert len(buyers) == len({b["user"]["id"] for b in buyers}) == CLIENTS
        self.client, self.buyers, self.paid = client, buyers, paid
        self.owner = client.user("Venue organizer")["token"]
        self.org_id = client.org(self.owner)["id"]
        self.events = []
        self.items = []
        prices = [2500 - 250 * i if paid else 0 for i in range(len(units))]
        self.total = sum(n * price for n, price in zip(units, prices))
        self.keys = [uuid.uuid4().hex for _ in buyers]
        self.results = {}
        self.checked_id = None
        buyers_per_event = CLIENTS if shared else 1
        stock = buyers_per_event if stock_baskets is None else stock_baskets
        for _ in range(CLIENTS // buyers_per_event):
            event = client.event(self.org_id, self.owner)["id"]
            items = []
            for name, n, price in zip(NAMES, units, prices):
                # 10 is the API default. The 4 x 25 fixture uses the same organizer
                # setting as the serial benchmark, set when the type is created.
                options = {"max_per_order": 25} if n == 25 else {}
                ticket = client.ticket_type(self.org_id, event, self.owner, name=name,
                                            quantity=n * stock, price_cents=price, **options)
                assert n <= ticket["max_per_order"]
                items.append({"ticket_type_id": ticket["id"], "quantity": n})
            client.publish(self.org_id, event, self.owner)
            self.events.extend([event] * buyers_per_event)
            self.items.extend([items] * buyers_per_event)

    def phases(self):
        yield "create", partial(self.batch, "create")
        if self.paid:
            yield "pay", partial(self.batch, "pay")
        # Change one ticket before replay so the original receipt and current GET
        # are distinguishable for free orders as well. Outside all measured bursts.
        receipt = self.results["pay" if self.paid else "create"][0]
        ticket = receipt["tickets"][0]
        self.client.expect(200, "POST", f"/api/orgs/{self.org_id}/events/{self.events[0]}/check-in",
                           {"code": ticket["code"]}, self.owner)
        self.checked_id = ticket["id"]
        yield "replay", partial(self.batch, "replay")
        yield "detail", partial(self.batch, "detail")

    def request_batch(self, phase):
        url = urlsplit(self.client.base)
        start = Barrier(CLIENTS, timeout=20)

        def request(i):
            headers = {"Authorization": "Bearer " + self.buyers[i]["token"], "Content-Type": "application/json"}
            if phase in ("create", "replay"):
                method, path = "POST", f"/api/events/{self.events[i]}/orders"
                data = {"items": self.items[i]}
                headers["Idempotency-Key"] = self.keys[i]
            else:
                path = "/api/orders/" + self.results["create"][i]["order"]["id"]
                method, data = "GET", None
                if phase == "pay":
                    method, path, data = "POST", path + "/pay", {"card_number": "4242424242424242"}
            payload = json.dumps(data).encode() if data is not None else None
            conn = HTTPConnection(url.hostname, url.port, timeout=20)
            try:
                conn.connect()
                start.wait()
                began = time.perf_counter()
                conn.request(method, path, body=payload, headers=headers)
                response = conn.getresponse()
                raw = response.read()
                ms = 1000 * (time.perf_counter() - began)
                return ms, response.status, raw
            except Exception:
                start.abort()
                raise
            finally:
                conn.close()

        with ThreadPoolExecutor(max_workers=CLIENTS) as pool:
            return list(pool.map(request, range(CLIENTS)))

    def batch(self, phase):
        replies = self.request_batch(phase)
        expected = 201 if phase in ("create", "replay") else 200
        for i, (_, status, _) in enumerate(replies):
            if status != expected:
                raise AssertionError(f"{phase} returned HTTP {status} for buyer {i}")
        self.results[phase] = [json.loads(raw) for _, _, raw in replies]
        return batch_stats(replies)

    def verify(self):
        created = self.results["create"]
        issued = self.results["pay"] if self.paid else created
        order_ids = {reply["order"]["id"] for reply in created}
        assert len(order_ids) == CLIENTS
        assert self.results["replay"] == created
        ticket_ids = set()
        for i, reply in enumerate(self.results["detail"]):
            original = created[i]
            assert original["order"]["status"] == ("pending" if self.paid else "paid")
            if self.paid:
                assert original["tickets"] == []
            order = reply["order"]
            assert order == issued[i]["order"] and order["status"] == "paid"
            assert order["id"] == original["order"]["id"] and order["event_id"] == self.events[i]
            assert order["user_id"] == self.buyers[i]["user"]["id"] and order["total_cents"] == self.total
            tickets = reply["tickets"]
            counts = {line["ticket_type_id"]: line["quantity"] for line in self.items[i]}
            assert Counter(t["ticket_type_id"] for t in issued[i]["tickets"]) == counts
            assert Counter(t["ticket_type_id"] for t in tickets) == counts
            assert {t["id"] for t in tickets} == {t["id"] for t in issued[i]["tickets"]}
            for t in tickets:
                assert t["order_id"] == order["id"] and t["event_id"] == self.events[i]
                assert t["holder_email"] == self.buyers[i]["user"]["email"]
                assert t["status"] == ("checked_in" if t["id"] == self.checked_id else "valid")
                assert t["id"] not in ticket_ids
                ticket_ids.add(t["id"])
        for event, items in dict(zip(self.events, self.items)).items():
            types = self.client.expect(200, "GET", f"/api/events/{event}")["ticket_types"]
            assert {t["id"]: t["remaining"] for t in types} == {line["ticket_type_id"]: 0 for line in items}
        ledger = self.client.expect(200, "GET", f"/api/orgs/{self.org_id}/ledger?limit=100", token=self.owner)
        assert ledger["next_cursor"] is None
        gross = self.total * CLIENTS
        assert ledger["summary"] == {"fees_cents": 0, "tax_cents": 0, "gross_cents": gross, "refunded_cents": 0, "net_cents": gross}
        entries = [(row["order_id"], row["type"], row["amount_cents"]) for row in ledger["items"]]
        assert sorted(entries) == (sorted((oid, "payment", self.total) for oid in order_ids) if self.paid else [])
