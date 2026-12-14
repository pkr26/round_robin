"""Round Robin's own domain errors, and how the run state machine classifies every other error.

A domain error is a decision the product took, such as a budget denial. Its message is a stable code that is safe to
store and show, never private text. It is never a ValueError: pydantic's ValidationError and every other ValueError
mean malformed data or a broken invariant, so a handler that maps domain errors to stop reasons must not swallow them,
and a handler for malformed inputs must not relabel a domain decision (complexity-metrics-1; IMPROVEMENT_PLAN 3.4).

The product's own ValueError subclasses (ClaimRejected, CalculationError, UnreadableReport, StorageFailure and others)
stay ValueErrors on purpose, because each means malformed data. So do the handlers that read stored data and map a
ValueError to an integrity stop reason, such as evidence_integrity_failed.
"""


class RoundRobinError(Exception):
    """Base class of the product's domain errors; ``str(error)`` is a stable code, never private text."""


#: Raised by the environment rather than by a run's own saved state, so the same transition can succeed when it is
#: tried again: the caller leaves the run for a later attempt instead of stopping it (docs/adr/0003).
ENVIRONMENT_ERRORS = (OSError, MemoryError)
