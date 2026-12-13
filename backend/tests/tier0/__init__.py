"""Tier 0: the realistic fake-model meeting benchmark (audit fix #2, IMPROVEMENT_PLAN section 5.8).

Synthetic meetings run through the production request builders, HTTP adapters,
worker, budget ledger and saved-report path. Only the network is replaced: each
provider's HTTP endpoint is an ``httpx.MockTransport`` whose fake adviser reads
the real request body, follows the real instructions and answers at natural
length with provider-shaped raw payloads. Every meeting has an independent
answer key, so the benchmark measures meeting outcomes and decision quality,
and ``--check`` fails when they move away from the recorded baseline, when a
meeting crashes, when the instruction text the adapters send changes, or when
the chaos suite (two meetings in one database through the production
dispatcher) lets a fault in one meeting reach the other.

Run it with ``python -m backend.tests.tier0 --check --samples 100``; see
``backend/tests/tier0/README.md``.
"""
