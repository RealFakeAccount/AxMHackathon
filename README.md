# Gatehouse

Gatehouse is a multi-tenant ticketing API. Organizers publish events and ticket types, buyers reserve and pay for tickets, and venue staff check attendees in. The API listens on port 8080. The [API contract](Build%20spec.md) defines the endpoints, roles, and response formats. The [security review](security.md) covers the controls, review tools, and dependency findings.

## Run

Start all services from the repository root.

```sh
docker compose up
```

Check readiness in another terminal.

```sh
curl -fsS http://localhost:8080/api/health
# {"status":"ok"}
```

Compose pulls the public Gatehouse runtime from GHCR and PostgreSQL 16.16 from Docker Hub. Both images are pinned by digest and support Linux AMD64 and ARM64. The API, worker and migration service use the same runtime. The API starts after migrations succeed. Named volumes retain data and the generated application credential across restarts. On a disposable instance, `docker compose down -v` removes project volumes and the next startup creates an empty database.

To run changes to application code or migrations from your own checkout, use the local build override.

```sh
docker compose -f docker-compose.yml -f compose.build.yml up --build
```

## A complete sale

This example creates a venue and a buyer, publishes a show with one $25 ticket, pays for it, and reads the venue’s net ledger total in cents. With Gatehouse running, execute it from the repository root using Python 3.9 or later. [HTTP client](checks/client.py)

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

## How a ticket sale works

1. **Reserve.** Checkout combines duplicate ticket-type lines and checks the buyer’s idempotency key. For a free basket of up to 100 tickets with plentiful stock and no pending orders at the event, buyers prepare tickets concurrently under a shared event lock. Each transaction then locks its ticket types in ID order, rechecks the sale window and stock, and commits the entire basket. Larger baskets and other orders take an exclusive event lock and clear expired holds before reserving stock. A positive total starts as `pending`. Repeating a successful request returns the original receipt. [Order handler](app/commerce.py) · [Inventory](app/inventory.py)
2. **Pay.** The payment handler takes a shared lock on the event. Buyers can pay different reserved orders at the same time. For a pending, unexpired order, a successful mock payment marks it paid, issues a ticket per unit, writes one payment entry, and queues deliveries for subscribed webhooks. These writes commit together. A zero-price order issues its tickets at reservation time and has no payment ledger entry. [Payment handler](app/commerce.py) · [Transaction handling](app/db.py)
3. **Admit or release.** At the door, staff scan a ticket code to mark it checked in. When a hold expires or a refund releases inventory, queued buyers receive the released units in the order they joined. The worker sends webhook deliveries independently of the HTTP request. [Check-in](app/attendees.py) · [Inventory](app/inventory.py) · [Worker](app/worker.py)

Near sellout, checkout reserves stock before issuing tickets. If concurrent free orders start with plentiful stock and then compete for the last units, a failed basket rolls back its tickets, stock changes and idempotency record together. A database constraint keeps the allocated count between zero and capacity, and a unique index allows one payment entry per order. [Database constraints](db/001_gatehouse.sql) · [Last-ticket test](checks/test_sale.py) · [Checkout transaction tests](checks/checkout_transactions.py)

## Runtime and source map

The [Teams addendum](Addendum%20A%20-%20Teams.md) defines inherited event access across up to five team levels. A lead can refund orders and see ledger entries for events in their subtree. Lead-created webhooks follow that scope at the time each event fires. [Team management](app/teams.py) · [Event permissions](app/team_access.py)

[Addendum B](Addendum%20B%20-%20Promo%20codes%2C%20transfers%2C%20seats%20and%20fees.md) adds event promo codes, per-ticket fees and tax, reserved seats, and holder-to-holder transfers. Checkout captures the price breakdown and selected seats. A transfer rotates the admission code. An ordinary refund returns the discounted price and tax, while cancelling the event also returns retained fees.

Compose starts four services. PostgreSQL stores the event catalog, holds, tickets, ledger and webhook queue. A one-shot migration service prepares the schema before Gunicorn starts serving the Flask app. Each Gunicorn process has its own Psycopg connection pool. The worker uses the same application code and polls independently for expired holds and due webhook deliveries. [Compose services](docker-compose.yml) · [Flask entry point](app/__init__.py) · [Connection handling](app/db.py)

| Area | Implementation |
| --- | --- |
| Accounts and organizations | Registration, sessions and membership changes live in [identity](app/identity.py). [Shared request helpers](app/common.py) handle authentication, tenant visibility, validation and signed pagination cursors. |
| Catalog | [Catalog routes](app/catalog.py) manage draft and published events, local time conversion, ticket types and availability. |
| Checkout and accounting | [Commerce routes](app/commerce.py) handle requests. [Inventory operations](app/inventory.py) reserve units, issue tickets, apply refunds and promote the waitlist. |
| Venue operations | [Attendee routes](app/attendees.py) handle check-in, attendee search, CSV imports and exports, and event covers. |
| Delivery and background work | [Webhook code](app/webhooks.py) queues, signs and records deliveries. The [worker](app/worker.py) runs the delivery and expiry loops. |
| Database | The [migration runner](app/migrate.py) applies numbered [SQL migrations](db/). The API and worker use a separate runtime database role. |

To upgrade an existing release, run these commands from the original Compose project directory. Pull the pinned images while the old services are serving, then stop the old API and worker before migrating. Both processes must understand team permissions, seat reservations, pricing and ticket-code rotation before traffic resumes.

```sh
docker compose pull
docker compose stop api worker
docker compose up -d --wait
```

Compose reuses the existing data and credential volumes. Deploy the API and worker together. After Addendum B has processed sales or transfers, any rollback must use a version that understands captured prices, seat assignments, code redaction and team permissions. Older order readers can expose a transferred ticket’s live admission code to its previous holder.

## Verification

Rehearse the committed checkout from the repository root.

```sh
python3 -m checks.rehearse
```

It clones the current commit locally and assigns a private Compose project and ephemeral host ports. It checks startup, restart and volume reset, verifies database privileges and the installed OpenSSL package on both runtime services, and tests webhook registration across an owner demotion. It then runs the HTTP suite with short holds and a synthetic webhook receiver and benchmarks the seven scored routes. Cleanup removes the rehearsal’s project and volumes.

The rehearsal and checkout benchmarks exercise the image pinned in Compose. The rehearsal checks that the packaged application files, migrations and pinned Python dependencies match the checkout. To publish a runtime update, push a new `runtime-v*` Git tag, then copy the image index digest from the publisher’s job summary into the Compose file. Test the updated pin before promoting it to `main`.

For runtime-v1.0.0, fresh native runners reached the health endpoint in 9.21 seconds on AMD64 and 12.70 seconds on ARM64. Both times include anonymous image pulls, database initialization and migrations. Each runner used an empty Docker store and passed two checkout tests after startup. [Native cold-start run](https://github.com/RealFakeAccount/AxMHackathon/actions/runs/47565182094)

To also rehearse an in-place upgrade, run `python3 -m checks.rehearse --upgrade` from a clone with the original release in its Git history. It creates a paid ticket on a disposable 16.13 instance, upgrades that volume to 16.16, verifies the session, ticket and migration history, and issues a refund using the restricted runtime role.

For a quick check, run these commands against the development service.

```sh
python3 -m unittest -v checks.test_sale
python3 -m checks.performance
```

The performance checks create disposable test records. The full benchmark seeds one organization with 100 events, 10,000 tickets and 5,000 ledger entries. It also measures order and ledger reads as a team lead who can see half of the seeded orders. After the scored workload, 50 buyers claim distinct seats at one event using the same limited promo. The check verifies ticket prices, held seats and the redemption count. Each timed operation uses HTTP. See the [harness overview](harness/README.md) and the [organizer rulings and design decisions](DECISIONS.md).

Run `python3 -m checks.checkout_memory` to measure valid single-ticket and multi-type bookings on a disposable, single-worker API. The check measures free checkout, paid checkout, idempotent replay and order retrieval. It samples worker RSS and Python allocations in separate passes and verifies inventory, ticket issuance and ledger totals after each booking.

### Recorded local run

On December 5, 2026, `python3 -m checks.rehearse --upgrade` passed 34 HTTP tests and 12 database component tests on commit `41c5a7c`. The HTTP suite took 49.38 seconds. The checks covered inherited team access, webhook recipients after team changes, and refund authorization after an event moved. Fresh-clone startup took 6.44 seconds with cached image layers and new database volumes.

The rehearsal verified the runtime grants on a fresh database and after upgrading a populated 16.13 volume to 16.16. The original session, paid order, ticket and migration timestamps survived. Old order receipts still replayed exactly after payment or ticket check-in. An owner issued a refund after the upgrade and the ledger balanced. Both runtime services connected over TCP as `gatehouse_app`. The test also verified persistence across a restart, state reset after volume removal, and webhook retry continuity across a worker restart.

| Route | p95 with 50 concurrent clients |
| --- | ---: |
| Public event list | 23.9 ms |
| Public event detail | 21.9 ms |
| Order detail | 34.0 ms |
| Organization orders | 49.8 ms |
| Attendees | 42.2 ms |
| Ledger | 44.6 ms |
| Team lead’s organization orders | 40.2 ms |
| Team lead’s ledger | 33.2 ms |
| Order creation, one event | 89.0 ms |

Each route had 200 timed requests on the seeded fixture. A separate burst of 50 orders across 50 events recorded a p95 of 51.6 ms. These measurements came from the local Docker Desktop environment.

### Checkout memory on valid orders

Before the checkout optimization, the December 5 diagnostic ran 36 bookings on one Gunicorn worker with one serving thread. Each size had three paid and three free bookings per measurement pass. The 100-ticket case used an organizer-configured per-type limit of 25.

| Tickets per type | Largest request RSS increase | Peak traced Python allocations | Median free checkout | Free checkout response |
| --- | ---: | ---: | ---: | ---: |
| 1 | 4 KiB | 66.3 KiB | 4.17 ms | 843 B |
| 10 Adult + 10 Youth | 12 KiB | 66.3 KiB | 5.91 ms | 9,824 B |
| 25 each of 4 types | 56 KiB | 220.2 KiB | 8.64 ms | 47,440 B |

The highest worker RSS observed during a measured request was 50.07 MiB. RSS growth depends on memory the worker can reuse. The 50-buyer benchmark compares the baseline and optimized versions on the same orders and reports checkout latency, replay storage and full API-container memory. Reproduce it with `python3 -m checks.checkout_concurrency`. [Concurrent checkout results](docs/benchmarks/checkout-concurrency.md)

## Configuration and limits

| Setting | Default | Effect |
| --- | --- | --- |
| `ORDER_HOLD_SECONDS` | 600 | Lifetime of a pending order |
| `WEBHOOK_RETRY_BASE_SECONDS` | 2 | Initial retry delay in seconds |
| `WEBHOOK_ALLOWED_HOSTS` | empty | Exact, case-insensitive hostnames exempt from the private-address restriction |
| `GATEHOUSE_API_PORT` | 8080 | Host loopback port used by Compose |

Payments follow the organizer’s mock-card contract. Seated and promo checkouts serialize inventory changes per event. Eligible free general-admission orders can prepare tickets in parallel. Webhook delivery can repeat after an uncertain acknowledgment, so consumers should deduplicate using the signed event ID. Deployment latency depends on host resources and the image cache. The local checks cover the kickoff brief and both addenda. Organizers run the hidden suite.
