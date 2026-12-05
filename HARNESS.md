# Gatehouse agent setup

The harness README explains how we split the work between agents and how three talks shaped the rules in `AGENTS.md`. [Read the harness overview](harness/README.md) · [Security review](security.md)

During the hackathon we worked directly in Codex. One agent handled the shared database schema, Compose setup, and integration. Three workers handled [identity and events](checks/test_identity_catalog.py), [orders and inventory](checks/test_commerce.py), and [check-in and webhooks](checks/test_operations.py). Each wrote checks against the public API.

Run `python3 -m checks.rehearse` from the repository root to start a fresh clone and replay the Gatehouse checks. It exercises a restart, runs the HTTP tests, and measures latency with 50 concurrent clients. [Rehearsal](checks/rehearse.py) · [Load test](checks/performance.py)
