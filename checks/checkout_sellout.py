"""The near-sellout fixture for checks.checkout_concurrency --near-sellout."""
import json
from collections import Counter

from checks.checkout_buyers import BookingCase, batch_stats


def run_sellout(client, buyers, restart_api, sql):
    stock_baskets = 5
    units = (25, 25, 25, 25)
    for trial in (1, 2):
        case = BookingCase(client, buyers, units, paid=False, shared=True, stock_baskets=stock_baskets)
        event = case.events[0]
        restart_api()
        start_lsn = sql("SELECT pg_current_wal_insert_lsn()")
        replies = case.request_batch("create")
        wal_bytes = int(sql("SELECT pg_wal_lsn_diff(pg_current_wal_insert_lsn(), :'start'::pg_lsn)",
                            start=start_lsn))

        expected_statuses = {201: stock_baskets, 409: len(buyers) - stock_baskets}
        assert Counter(status for _, status, _ in replies) == expected_statuses
        winners = {}
        ticket_ids = set()
        expected_types = {item["ticket_type_id"]: item["quantity"] for item in case.items[0]}
        for i, (_, status, raw) in enumerate(replies):
            receipt = json.loads(raw)
            if status == 409:
                assert receipt["error"]["code"] == "sold_out"
                continue
            order, tickets = receipt["order"], receipt["tickets"]
            assert order["user_id"] == buyers[i]["user"]["id"] and order["event_id"] == event
            assert order["status"] == "paid" and order["total_cents"] == 0
            assert Counter(t["ticket_type_id"] for t in tickets) == expected_types
            assert client.expect(200, "GET", f"/api/orders/{order['id']}", token=buyers[i]["token"]) == receipt
            winners[order["id"]] = receipt
            for ticket in tickets:
                assert ticket["holder_email"] == buyers[i]["user"]["email"] and ticket["order_id"] == order["id"]
                assert ticket["id"] not in ticket_ids
                ticket_ids.add(ticket["id"])

        # Change a ticket before replay. Successful responses must still match byte for byte.
        scanned = next(iter(winners.values()))["tickets"][0]
        client.expect(200, "POST", f"/api/orgs/{case.org_id}/events/{event}/check-in",
                      {"code": scanned["code"]}, case.owner)
        replays = case.request_batch("replay")
        for (_, status, raw), (_, replay_status, replay_raw) in zip(replies, replays):
            assert replay_status == status
            if status == 201:
                assert replay_raw == raw
            else:
                assert json.loads(replay_raw)["error"]["code"] == "sold_out"
        orders = client.expect(200, "GET", f"/api/orgs/{case.org_id}/orders?limit=100", token=case.owner)
        assert len(winners) == stock_baskets and orders["next_cursor"] is None
        assert {o["id"] for o in orders["items"]} == set(winners)
        stored = int(sql("SELECT count(*) FROM tickets WHERE event_id=:'event'", event=event))
        assert stored == len(ticket_ids) == stock_baskets * sum(units)
        types = client.expect(200, "GET", f"/api/events/{event}")["ticket_types"]
        assert {t["id"]: t["remaining"] for t in types} == dict.fromkeys(expected_types, 0)
        print(json.dumps(dict(trial=trial, units=units, buyers=len(buyers), created=stock_baskets,
                              sold_out=len(buyers) - stock_baskets, issued=stored, wal_bytes=wal_bytes,
                              create=batch_stats(replies), replay=batch_stats(replays))), flush=True)
