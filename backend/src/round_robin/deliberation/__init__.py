"""The Council's deliberation layer (IMPROVEMENT_PLAN 3.1): the Board, the computed decision rule board-decision-v2, the
evidence pack the seats quote (agenda.py), the verifier of their quotes (quotes.py), the per-stage output contracts
(schemas.py) with their salvage (salvage.py), repair diagnostics (diagnostics.py), the opening packet (packets.py) and the
clerk's packet and minutes (minutes.py), the simulator's scripted seats (simulator.py) with their scripts (scripts.py), and
the protocol specs a council run is to pin (spec.py).

backend/tests/council/test_layering.py keeps this package, and the first-party modules it imports, free of sqlalchemy,
fastapi, httpx, celery and round_robin.database; it may import the domain layer and the decision layer, and neither of
those reaches it.
"""
