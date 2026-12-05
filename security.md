# Gatehouse security

**December 5, 2026 at 17:21 UTC · Revision `1481a97` · Linux ARM64**

OSV returned **zero advisory matches for the 13 pinned Python packages**. The running application image still matched **91 advisory groups**, and the PostgreSQL image matched **87**. Three Debian packages fell inside the seven-day release window. All three deliver the OpenSSL security update we chose to ship. [Current findings](docs/security/osv-findings.tsv) · [Package ages](docs/security/package-ages.tsv)

## How we review

We use Daybreak for repository review and STAN’s in-house tool, Mr.Robot, for source and dependency triage. Mr.Robot uses OSV-Scanner to look up dependency advisories. Its AI reviewers assess whether the application can reach flagged code and group alerts that share a root cause. We review the evidence and decide which issues to file. [Interactive Mr.Robot demo](https://app.supademo.com/demo/cmuet9bhk002hzl0j2f2vdedq?utm_source=link)

The Gatehouse evidence below comes from two local code reviews at `89e84d0` and `4d5644f`, a clean-clone rehearsal of `6129661`, and direct OSV scans. The rehearsal passed all 24 HTTP tests, the database-role and upgrade checks, and a separate webhook authorization regression. [Rehearsal](checks/rehearse.py) · [Recorded application results](README.md#recorded-local-run)

## What changed after review

| Finding | Change and verification |
| --- | --- |
| The initial deployment used PostgreSQL 16.13, and the API’s database role owned tables, including the ledger. | The database now runs 16.16 with a separate schema owner. The runtime role can read and append ledger entries. Only the database and migration job mount the privileged Unix socket. The upgrade check preserved an existing paid order, issued a refund, and reconciled the ledger on PostgreSQL 16.16. [Runtime grants](db/003_runtime_permissions.sql) · [Database-role checks](checks/database_roles.py) |
| An owner could lose their role while a webhook destination was being validated. | After validation, registration takes a shared organization lock and rechecks the caller’s current permissions. An import can hold the same lock. A demoted owner who still leads a team can create a lead-scoped subscription. A caller with neither permission receives `403`. [Registration code](app/webhooks.py) · [Regression check](checks/webhook_authorization.py) |
| A membership change could commit between a permission check and a catalog edit, publication, refund, or webhook deletion. | Each write now takes a shared organization lock, reads the caller’s current role, and holds the lock through commit. Membership changes take a conflicting lock. The regression checks both orderings, including cover replacement and the refunds issued on event cancellation. [Authorization check](app/team_access.py) · [Regression tests](checks/privileged_writes.py) |
| The application image shipped an older interpreter, vulnerable OpenSSL packages, and pip. | The runtime now uses CPython 3.12.16 and system libpq 17.12. Psycopg links to the patched system TLS library. The build removes pip and its bundled installer, and checks the Debian OpenSSL package version. The rehearsal verifies the installed versions and driver in both API and worker. [Dockerfile](Dockerfile) · [Debian advisory](https://security-tracker.debian.org/tracker/DSA-6682-1) |

## Controls in the application

| Boundary | What the code enforces | Evidence |
| --- | --- | --- |
| Accounts and organizations | Passwords use scrypt. The database stores a digest of each expiring bearer token. Logout revokes the session. Organization lookups hide other tenants’ records, and membership changes preserve the last owner. | [Identity and scope checks](checks/test_identity_catalog.py) |
| Orders and money | An event lock serializes inventory changes. Idempotent writes, a unique payment entry per order, and an append-only ledger keep concurrent sales and refunds consistent. | [Sale and payment race](checks/test_sale.py) · [Refund reconciliation](checks/test_commerce.py) |
| Webhook delivery | Gatehouse checks resolved destinations at registration and delivery, connects to a checked address, and treats redirects as failures. It signs the exact payload and omits ticket codes. Operators can exempt specific hosts via `WEBHOOK_ALLOWED_HOSTS`, which defaults to empty. | [Delivery code](app/webhooks.py) · [Delivery checks](checks/test_operations.py) |
| Attendee data, uploads and logs | Import size and row limits bound CSV processing. Exports escape formula-like fields. The cover route checks image contents and event visibility. The rehearsal checks service logs for the synthetic password, token and mock card values used by the fixture. | [Attendee routes](app/attendees.py) · [Operations checks](checks/test_operations.py) · [Log checks](checks/rehearse.py) |

## Capacity covered by tests

The checkout benchmark exercises 50 concurrent buyers with up to 100 tickets per order. Receipt size and ticket-table work still grow with the number of tickets. Sustained traffic and larger baskets remain unmeasured. [Checkout measurements](docs/benchmarks/checkout-concurrency.md)

Webhook tests cover signatures, retries and worker restart. All organizations share one delivery thread, so a slow destination can delay other tenants. Login tests cover the per-email failure window. Cross-tenant delivery latency, sustained registration or login traffic across many emails, and slow HTTP request bodies remain unmeasured. Compose binds the API to loopback by default. [Delivery tests](checks/test_operations.py) · [Login tests](checks/test_identity_catalog.py) · [Deployment](docker-compose.yml)

## Dependency evidence

The wheel builder resolves isolated build tools online. The seven-day inventory covers the pinned application packages and the shipped images. Build-tool versions can change between builds. [Wheel build](Dockerfile)

OSV-Scanner 2.3.8 checked all reported advisories, including ones the distribution marks unimportant. The API, worker, and migration images share all ten filesystem layers. Counts below are distinct OSV advisory groups within each scan. One group can include several CVEs. Package matching alone cannot establish application reachability.

| Current scope | Inventory | Result |
| --- | --- | --- |
| Exact application lockfile | 13 Python pins | 0 groups |
| Shared application filesystem | 97 Debian packages and 13 Python distributions | 91 groups, all in Debian. OSV returned no Debian 13 fix boundary for these matches. |
| PostgreSQL image | 45 Alpine packages and 4 Go components in `gosu` | 87 groups. For example, Alpine lists a BusyBox fix at `1.37.0-r32`; the image contains `1.37.0-r31`. [Upstream advisory](https://osv.dev/vulnerability/ALPINE-CVE-2026-140044) |

**Seven-day check.** This is for preventing supply chain attack. Of 163 current inventory entries, 160 were older than the November 28 cutoff at 17:21:50 UTC. The Debian ARM64 builds of `libssl3t64`, `openssl`, and `openssl-provider-legacy` at `3.5.10-1~deb13u1` were first seen in the archive on December 4. We retained them because Debian identifies that version as the security fix. All 13 Python pins cleared seven days. The age table gives each version, the basis for its date, and its source. [Age evidence](docs/security/package-ages.tsv) · [Debian fix](https://security-tracker.debian.org/tracker/DSA-6682-1) [Python security release](https://www.python.org/downloads/release/python-31216/) · [PostgreSQL 16 security table](https://www.postgresql.org/support/security/16/)
