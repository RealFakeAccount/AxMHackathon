# Checkout with 50 concurrent buyers

On December 5, 2026, 50 distinct buyers completed every valid checkout in both passes. Across 800 orders, Gatehouse issued 48,000 tickets and recorded the expected inventory, ownership and ledger totals. All four Gunicorn workers survived every measured batch. The API cgroup recorded zero out-of-memory events.

| Tickets per buyer | Events | Highest sampled API memory¹ | Largest rise in one batch¹ | Free checkout p95, passes 1 / 2 | Payment p95, passes 1 / 2 |
| --- | ---: | ---: | ---: | ---: | ---: |
| 10 Adult + 10 Youth | 1 | 158.1 MiB | 16.0 MiB | 293.0 / 311.5 ms | 161.0 / 179.0 ms |
| 10 Adult + 10 Youth | 50 | 151.1 MiB | 13.0 MiB | 81.7 / 72.2 ms | 65.1 / 64.9 ms |
| 25 each of 4 types | 1 | 159.5 MiB | 21.5 MiB | 491.8 / 509.8 ms | 346.3 / 347.3 ms |
| 25 each of 4 types | 50 | 161.2 MiB | 19.4 MiB | 111.5 / 105.2 ms | 79.0 / 76.9 ms |

¹ Peaks and rises cover creation, payment, replay and order detail. Peak means the highest sampled memory for the entire API container. Rise is relative to the baseline immediately before each batch. The largest absolute value and the largest rise can occur in different batches.

## What the finding means

The run confirms a checkout scaling cost. A free 20-ticket order returned 9,744 bytes and retained an average of 3.1 KiB of compressed JSONB for replay. A free 100-ticket order returned 47,040 bytes and retained 12.6 KiB on average. Paid reservations saved the smaller pending-order response and issued tickets at payment. Ticket-table storage and table/index overhead are additional. [Issuance](../../app/inventory.py) · [Order creation, replay and retrieval](../../app/commerce.py)

The largest measured latency was for 50 buyers requesting free 100-ticket orders at one event. The per-event inventory lock serializes those writes. The same baskets across 50 events finished faster. One shared-event pass crossed 500 ms. The brief specifies its own seeded dataset for judging p95. [Performance requirement](../../Build%20spec.md)

These results support keeping the finding open for fulfillment cost and replay storage. Memory exhaustion was not observed at these sizes. The run gives no failure threshold for other order sizes or sustained traffic. The default per-type limit stayed at 10. The four-type fixture used the same organizer-configured limit of 25 as the serial check.

## Reproduce

Run `python3 -m checks.checkout_concurrency` from the repository root with Docker Compose. Each JSON line is one verified case. The disposable stack used the same ten API filesystem layers as the running deployment and the normal four workers with twelve threads each.

Each case starts fresh API processes, warms authentication with the 50 buyers and then releases 50 connected clients together per phase. Free orders issue tickets at creation. Paid orders have separate reservation and payment batches. Both cases replay the original receipt and fetch current order detail after a check-in. The second pass reverses the case order.

A separate Linux container samples the API cgroup about every 5 ms. The figures include the master, all API workers, cache charged to the container and any API health probes. They exclude PostgreSQL and the HTTP clients. A brief peak can fall between samples. The kernel's lifetime peak stayed at its pre-batch value in all 56 windows. PostgreSQL replay size comes from `pg_column_size` on the stored response. [Raw measurements](checkout-50-buyers.jsonl) · [Benchmark](../../checks/checkout_concurrency.py)
