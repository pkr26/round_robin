"""The Council's domain layer (IMPROVEMENT_PLAN 3.1): the Frame a meeting decides, exact money and the quote calculator.

The calculator and money are the legacy core's own objects, re-exported unchanged (IMPROVEMENT_PLAN 3.2, "Keep
(harvest)"). backend/tests/council/test_layering.py keeps this package, and the first-party modules it imports, free of
sqlalchemy, fastapi, httpx, celery and round_robin.database, and keeps it from importing deliberation/ or decision/.
"""
