# Gatehouse

Gatehouse is a multi-tenant ticketing API. Organizers publish events and ticket types, buyers reserve and pay for tickets, and venue staff check attendees in. The API listens on port 8080.

## Run

From the repository root, run:

```sh
docker compose up
```

In another terminal, check readiness:

```sh
curl -fsS http://localhost:8080/api/health
# {"status":"ok"}
```

Compose builds the Python services, initializes PostgreSQL 16.16 and starts the API after the migration service exits successfully. A multi-architecture image digest pins the tested database build. Named volumes retain data and the generated application credential across restarts. On a disposable instance, `docker compose down -v` removes project volumes and the next startup creates an empty database.

## A complete sale

With Gatehouse running, this example uses the standalone HTTP client shipped with the checks. Run it from the repository root using Python 3.9 or later.

```sh
python3 - <<'PY'
from uuid import uuid4
from checks.client import Client

api = Client()
organizer = api.user("Venue owner")["token"]
buyer = api.user("Ticket buyer")["token"]
org = api.org(organizer)["id"]
show = api.event(org, organizer)["id"]
admission = api.ticket_type(org, show, organizer, price_cents=2500)["id"]
api.publish(org, show, organizer)

purchase = api.expect(201, "POST", f"/api/events/{show}/orders",
                      {"items": [{"ticket_type_id": admission, "quantity": 1}]},
                      buyer, {"Idempotency-Key": uuid4().hex})
order_id = purchase["order"]["id"]
sale = api.expect(200, "POST", f"/api/orders/{order_id}/pay",
                  {"card_number": "4242424242424242"}, buyer)
ledger = api.expect(200, "GET", f"/api/orgs/{org}/ledger", token=organizer)
print(sale["order"]["status"], len(sale["tickets"]), ledger["summary"]["net_cents"])
PY
# paid 1 2500
```

## Architecture

Flask and Gunicorn serve HTTP. Psycopg pools PostgreSQL connections per process. The API and background worker share the same Python code and Dockerfile. The worker runs hold expiry and webhook delivery independently. The Dockerfile pins the Python 3.12.16 base by digest, installs Debian security updates, and checks the OpenSSL version against DSA-6682-1. The build compiles Psycopg against Debian’s libpq, so it loads the same patched OpenSSL library that handles webhook HTTPS. The build removes pip and its bundled installer after installing the application dependencies. The API and worker connect as `gatehouse_app` on the private Compose network. A one-shot migration service uses a private Unix socket shared with the database. It runs with a read-only filesystem and no network interface beyond loopback. It connects as `postgres` for role setup and legacy ownership transfer, closes that connection, and applies versioned SQL in a new session as `gatehouse_migrator`. The API and worker receive only the runtime credential.

To upgrade an existing Compose deployment, run `docker compose up -d --build --wait` from its original project directory. Compose reuses its existing data and credential volumes. Grants are applied to the existing tables, including the ledger and migration history.

| Module | Responsibility |
| --- | --- |
| `app/identity.py`, `app/common.py` | Accounts, expiring bearer sessions, memberships, tenant visibility, common errors and signed keyset cursors |
| `app/catalog.py` | Event publication, time-zone conversion, ticket types and availability |
| `app/commerce.py`, `app/inventory.py` | Orders, idempotent responses, inventory holds, ticket issuance, refunds, ledger and FIFO promotion |
| `app/attendees.py` | Check-in, search, CSV import/export and covers |
| `app/webhooks.py`, `app/worker.py` | Transactional delivery records, network policy, signing, attempts and retry scheduling |
| `db/`, `app/migrate.py` | Schema, constraints, indexes, database bootstrap and versioned migrations |

Every operation that changes an event’s inventory takes a lock on its event row. Availability, orders, ticket issuance, money and pending webhook deliveries change within the same transaction. An allocation constraint prevents reserved and issued tickets from exceeding capacity. A unique payment index guards against duplicate charges. On the ledger, the runtime role has only `SELECT` and `INSERT`. The migration role owns the table and its append-only trigger. Refunds and expiry promote the FIFO waitlist before released inventory becomes publicly available.

## Verification

Run the committed-checkout rehearsal from the repository root:

```sh
python3 -m checks.rehearse
```

It clones the current commit locally and assigns a private Compose project and ephemeral host ports. It checks startup, restart and volume reset, verifies database privileges and the installed OpenSSL package on both runtime services, and tests webhook registration across an owner demotion. It then runs the HTTP suite with short holds and a synthetic webhook receiver and benchmarks the seven scored routes. Cleanup removes the rehearsal’s project and volumes.

To also rehearse an in-place upgrade, run `python3 -m checks.rehearse --upgrade` from a clone with the original release in its Git history. It creates a paid ticket on a disposable 16.13 instance, upgrades that volume to 16.16, verifies the session, ticket and migration history, and issues a refund using the restricted runtime role.

For a quick check against the running development service:

```sh
python3 -m unittest -v checks.test_sale
python3 -m checks.performance
```

The performance checks create disposable test records. The full benchmark seeds one organization with 100 events, 10,000 tickets and 5,000 ledger entries. Each timed operation uses HTTP. See [HARNESS.md](HARNESS.md) for the test map and [DECISIONS.md](DECISIONS.md) for behavior the brief leaves open.

Run `python3 -m checks.checkout_memory` to measure valid single-ticket and multi-type bookings on a disposable, single-worker API. The check measures free checkout, paid checkout, idempotent replay and order retrieval. It samples worker RSS and Python allocations in separate passes and verifies inventory, ticket issuance and ledger totals after each booking.

### Recorded local run

On December 5, 2026, `python3 -m checks.rehearse --upgrade` passed all 24 HTTP tests in 46.53 seconds on commit `6129661`. The separate webhook regression check verified that the organization lock survives through registration and that an owner demoted during destination validation receives 403. Fresh-clone startup took 5.83 seconds with cached image layers and new database volumes.

The rehearsal verified the runtime grants on a fresh database and after upgrading a populated 16.13 volume to 16.16. The original session, paid order, ticket and migration timestamps survived. An owner issued a refund after the upgrade and the ledger balanced. Both runtime services connected over TCP as `gatehouse_app`. The test also verified persistence across a restart, state reset after volume removal, and webhook retry continuity across a worker restart.

The running API and worker shared identical filesystem layers. Their Debian OpenSSL package was `3.5.10-1~deb13u1`, the fixed version for DSA-6682-1. Python and Debian libpq 17.12 loaded the same system TLS libraries. APT reported zero pending upgrades. OSV-Scanner 2.3.8 matched 91 advisory groups across 97 Debian packages and zero across 13 Python distributions. OSV listed no Debian 13 fixed version for those matches. Application reachability was outside this package scan. [Debian advisory](https://security-tracker.debian.org/tracker/DSA-6682-1)

| Route | p95 with 50 concurrent clients |
| --- | ---: |
| Public event list | 29.7 ms |
| Public event detail | 28.5 ms |
| Order detail | 37.9 ms |
| Organization orders | 31.6 ms |
| Attendees | 36.2 ms |
| Ledger | 41.7 ms |
| Order creation, one event | 110.9 ms |

Each route had 200 timed requests on the seeded fixture. A separate burst of 50 orders across 50 events recorded a p95 of 47.9 ms. These measurements came from the local Docker Desktop environment.

### Checkout memory on valid orders

The December 5 diagnostic ran 36 bookings on one Gunicorn worker with one serving thread. Each size had three paid and three free bookings per measurement pass. The 100-ticket case used an organizer-configured per-type limit of 25.

| Tickets per type | Largest request RSS increase | Peak traced Python allocations | Median free checkout | Free checkout response |
| --- | ---: | ---: | ---: | ---: |
| 1 | 4 KiB | 66.3 KiB | 4.17 ms | 843 B |
| 10 Adult + 10 Youth | 12 KiB | 66.3 KiB | 5.91 ms | 9,824 B |
| 25 each of 4 types | 56 KiB | 220.2 KiB | 8.64 ms | 47,440 B |

The highest worker RSS observed during a measured request was 50.07 MiB. RSS growth depends on memory the worker can reuse. These serial measurements cover the API through response serialization. A separate 50-buyer check measured the full API container during concurrent checkout, payment, replay and order retrieval. [Concurrent checkout results](docs/benchmarks/checkout-concurrency.md)

## Configuration and limits

| Setting | Default | Effect |
| --- | --- | --- |
| `ORDER_HOLD_SECONDS` | 600 | Lifetime of a pending order |
| `WEBHOOK_RETRY_BASE_SECONDS` | 2 | Initial retry delay in seconds |
| `WEBHOOK_ALLOWED_HOSTS` | empty | Exact, case-insensitive hostnames exempt from the private-address restriction |
| `GATEHOUSE_API_PORT` | 8080 | Host loopback port used by Compose |

Payments follow the organizer’s mock-card contract. Inventory writes to one popular event serialize. Webhook delivery can repeat after an uncertain acknowledgment, so consumers should deduplicate using the signed event ID. Deployment latency depends on host resources and the image cache. The local checks cover the kickoff brief. Organizers run the hidden suite and provide any subsequent addenda.
