# Checkout with 50 concurrent buyers

## Teams addendum

At revision `41c5a7c`, the 50-buyer run completed all 800 orders and issued 48,000 tickets. All 56 batches matched the earlier optimized run’s HTTP response byte totals. Each replay record occupied 65 bytes. Peak sampled API-container memory was 168.5 MiB, with zero worker restarts or out-of-memory events. [Raw measurements](checkout-50-buyers-teams.jsonl)

For 50 buyers each checking out 100 free tickets at the same event, p95 was 513.6 and 514.3 ms across the two passes. This exceeded 500 ms in both passes. The brief measures its latency target on the seeded workload, where same-event order creation took 89.0 ms p95. [Seeded results](../../README.md#recorded-local-run)

## After the checkout change

Both runs used 50 distinct buyers per batch, two basket shapes, one or 50 events, and two passes in opposite case order. All 800 orders completed and issued 48,000 tickets. Every one of the 56 measured batches returned the same total HTTP response bytes as its baseline counterpart. Every worker survived, with zero out-of-memory events. The application revision was `2e01941`. The untimed storage query recognizes both receipt formats.

| Same-event operation | Tickets per buyer | Baseline p95, passes 1 / 2 | Optimized p95, passes 1 / 2 |
| --- | ---: | ---: | ---: |
| Free checkout | 20 | 293.0 / 311.5 ms | 245.3 / 244.2 ms |
| Free checkout | 100 | 491.8 / 509.8 ms | 392.0 / 428.0 ms |
| Paid reservation | 20 | 165.7 / 173.3 ms | 142.0 / 146.0 ms |
| Paid reservation | 100 | 212.9 / 181.3 ms | 147.5 / 143.7 ms |
| Payment | 20 | 161.0 / 179.0 ms | 65.0 / 65.7 ms |
| Payment | 100 | 346.3 / 347.3 ms | 84.5 / 81.6 ms |

Each new order stored a **65-byte** JSONB value for idempotent replay. The earlier values averaged 3,153 bytes for a free 20-ticket order and 12,929 bytes for a free 100-ticket order. Paid reservations went from 616 and 856 bytes respectively to 65 bytes. These figures measure the response column only. The original order, ticket rows, indexes and idempotency key still occupy space.

Gatehouse saves the order ID in the reservation transaction, then formats the receipt after releasing the inventory lock. Paid orders already hold their inventory, so different buyers can settle them concurrently. An order retry reconstructs its original status, prices, ticket codes and issuance state. Existing full receipts retain their original contents and size.

Reconstruction adds read work. Replaying a free 100-ticket order at the shared event took 89.0 / 76.2 ms p95, versus 72.1 / 68.3 ms before. Across 50 separate events, 100-ticket free checkout improved from 111.5 / 105.2 ms to 100.8 / 101.3 ms, while payment rose from 79.0 / 76.9 ms to 89.1 / 84.1 ms. Across all phases and layouts, the highest sampled API-container memory fell from 161.2 to 153.9 MiB. The largest rise during one batch fell from 21.5 to 19.7 MiB. [Baseline measurements](checkout-50-buyers.jsonl) · [Optimized measurements](checkout-50-buyers-optimized.jsonl)

## Baseline

On December 5, 2026, 50 distinct buyers completed every valid checkout in both passes. Across 800 orders, Gatehouse issued 48,000 tickets and recorded the expected inventory, ownership and ledger totals. All four Gunicorn workers survived every measured batch. The API cgroup recorded zero out-of-memory events.

| Tickets per buyer | Events | Highest sampled API memory¹ | Largest rise in one batch¹ | Free checkout p95, passes 1 / 2 | Payment p95, passes 1 / 2 |
| --- | ---: | ---: | ---: | ---: | ---: |
| 10 Adult + 10 Youth | 1 | 158.1 MiB | 16.0 MiB | 293.0 / 311.5 ms | 161.0 / 179.0 ms |
| 10 Adult + 10 Youth | 50 | 151.1 MiB | 13.0 MiB | 81.7 / 72.2 ms | 65.1 / 64.9 ms |
| 25 each of 4 types | 1 | 159.5 MiB | 21.5 MiB | 491.8 / 509.8 ms | 346.3 / 347.3 ms |
| 25 each of 4 types | 50 | 161.2 MiB | 19.4 MiB | 111.5 / 105.2 ms | 79.0 / 76.9 ms |

¹ Peaks and rises cover creation, payment, replay and order detail. Peak means the highest sampled memory for the entire API container. Rise is relative to the baseline immediately before each batch. The largest absolute value and the largest rise can occur in different batches.

### What the baseline established

The run confirms a checkout scaling cost. A free 20-ticket order returned 9,744 bytes and retained an average of 3.1 KiB of compressed JSONB for replay. A free 100-ticket order returned 47,040 bytes and retained 12.6 KiB on average. Paid reservations saved the smaller pending-order response and issued tickets at payment. Ticket-table storage and table/index overhead are additional. [Issuance](../../app/inventory.py) · [Order creation, replay and retrieval](../../app/commerce.py)

The largest measured latency was for 50 buyers requesting free 100-ticket orders at one event. The per-event inventory lock serializes those writes. The same baskets across 50 events finished faster. One shared-event pass crossed 500 ms. The brief specifies its own seeded dataset for judging p95. [Performance requirement](../../Build%20spec.md)

The baseline showed why fulfillment latency and duplicate replay storage warranted work. Neither run established a memory-exhaustion threshold for larger orders or sustained traffic. The default per-type limit stayed at 10 throughout. The four-type fixture used the same organizer-configured limit of 25 as the serial check.

## Reproduce

Run `python3 -m checks.checkout_concurrency` from the repository root with Docker Compose. Each JSON line is one verified case. The disposable stack used the same ten API filesystem layers as the running deployment and the normal four workers with twelve threads each.

Run `python3 -m checks.checkout_concurrency --near-sellout` for two 50-buyer bursts at one event with stock for five complete baskets. Each basket requests 25 free tickets of each of four types. The check verifies the five receipts, the 45 sold-out responses, exact replay after check-in, and final inventory. It measures p95 latency and the database write-ahead log bytes generated during checkout.

Each case starts fresh API processes, warms authentication with the 50 buyers and then releases 50 connected clients together per phase. Free orders issue tickets at creation. Paid orders have separate reservation and payment batches. Both cases replay the original receipt and fetch current order detail after a check-in. The second pass reverses the case order.

A separate Linux container samples the API cgroup about every 5 ms. The figures include the master, all API workers, cache charged to the container and any API health probes. They exclude PostgreSQL and the HTTP clients. A brief peak can fall between samples. The kernel's lifetime peak stayed at its pre-batch value in all 56 windows. PostgreSQL replay size comes from `pg_column_size` on the stored response. [Raw measurements](checkout-50-buyers.jsonl) · [Benchmark](../../checks/checkout_concurrency.py)
