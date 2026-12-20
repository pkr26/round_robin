"""The worker's adapter-registry conformance check: what worker/tasks.py ``execute_step`` does with an adapter of its
``adapter_registry`` and with the request it builds, run here on one adapter and one request, with the worker's own
helpers where it has them. Not a test module: the tests import it, and it imports no test module.

``problems(adapter, request, answered)`` goes through the following in this order and lists, in words, each that the
pair breaks (the line numbers are worker/tasks.py's at this item's base). It goes no further after a bound that raises
or is not a finite Decimal of at least 0, a sending floor that does not fit the request, or a call of ``generate`` that
raises, and it runs ``answered`` only on a result with no other problem:

- ``conservative_bound(request)`` returns a finite Decimal of at least 0, which the ledger reserves and the attempt
  saves as text (:459, :476, :481), or raises ProviderFailure, which the worker settles (:486-490);
- the adapter's ``model`` is nonblank text, which the worker saves with the attempt's configuration (:467), and its
  ``provider`` one of PROVIDERS;
- ``request.packet()`` and that configuration, with ``_request_shape``, give a digest under the worker's own
  ``_saved_packet_digest`` (:463-471);
- the stage's sending floor (``sending_floor``) is finite, more than 0 and at most the request's timeout; the calls below
  take the request shortened to that floor with ``dataclasses.replace(request, timeout_seconds=...)``, as the worker
  shortens it (:539-543);
- ``generate`` returns a ProviderResult that ``result_problems`` finds nothing wrong with (the receipt reads its fields,
  :594-617, :708-719), or raises ProviderFailure that ``failure_problems`` finds nothing wrong with (``_settle_failure``,
  :252-315, with orchestration/policies.py plan_recovery, :182-222, and the receipt, :594-617 and :719-733, read its
  fields); any other exception is settled as ``unclassified_provider_failure`` of unknown cost (:547-552), so it is a
  problem;
- neither call changes the request, and a simulated result is the same when the call is repeated;
- ``answered(result)`` lists what the answer breaks of its stage's contract.

Beyond what ``answered`` checks and the comparison of a repeated simulated result, it does not check a result's
``output``, which the receipt reads for a legacy request (:699, :711, :718); and it does not check the request fields
``allowed_reference_ids``, ``cost_as_of`` and ``real_model_v0``, which the receipt reads (:699, :701, :709) and a
CouncilRequest does not have.
"""

from __future__ import annotations

from copy import deepcopy
from dataclasses import replace
from decimal import Decimal
import json
import math
import re

from round_robin.providers.base import PROVIDERS, ProviderFailure, ProviderResult
from round_robin.worker import tasks

REQUEST_ID = re.compile(r"[A-Za-z0-9._:/-]{1,256}")


def _amount(value: object) -> bool:
    return value is None or type(value) is Decimal and value.is_finite() and value >= 0


def _seconds(value: object) -> bool:
    """Whether ``value`` is an int or float, not a bool, that plan_recovery's math.isfinite takes as finite, and at least 0."""
    try:
        return type(value) in (int, float) and math.isfinite(value) and value >= 0
    except OverflowError:
        return False


def _json(value: object) -> bool:
    try:
        json.dumps(value, allow_nan=False)
    except (TypeError, ValueError, RecursionError):
        return False
    return True


def failure_problems(failure: ProviderFailure, where: str) -> list[str]:
    """What is wrong with the fields of a ProviderFailure that the worker reads: a code that is not nonblank text; a
    retryable, may_have_sent, not_billed or retry_declined flag that is not true or false; a retry_after that is not None
    or an int or float of at least 0 that math.isfinite takes as finite; a cost that is not None or a finite Decimal of at least 0; a provider request
    ID that is not None or one the worker keeps (REQUEST_ID); diagnostics that are not a tuple of JSON; a truncation that
    is not None or a dict of JSON; a stop reason or vendor message that is not None or text."""
    found = []
    if type(failure.code) is not str or not failure.code.strip():
        found.append(f"{where}: its failure's code is not text")
    if not all(type(flag) is bool for flag in (failure.retryable, failure.may_have_sent, failure.not_billed, failure.retry_declined)):
        found.append(f"{where}: its failure's retryable, may_have_sent, not_billed and retry_declined are not true or false")
    if failure.retry_after is not None and not _seconds(failure.retry_after):
        found.append(f"{where}: its failure's retry_after is not None or a finite number of seconds of at least 0")
    if not _amount(failure.cost_usd):
        found.append(f"{where}: its failure's cost is not None or a finite Decimal of at least 0")
    if failure.provider_request_id is not None and (type(failure.provider_request_id) is not str or not REQUEST_ID.fullmatch(failure.provider_request_id)):
        found.append(f"{where}: its failure's provider request ID is not one the worker keeps")
    if type(failure.diagnostics) is not tuple or not _json(list(failure.diagnostics)):
        found.append(f"{where}: its failure's diagnostics are not a tuple of JSON")
    if failure.truncation is not None and (type(failure.truncation) is not dict or not _json(failure.truncation)):
        found.append(f"{where}: its failure's truncation is not None or a dict of JSON")
    if not all(value is None or type(value) is str for value in (failure.stop_reason, failure.vendor_message)):
        found.append(f"{where}: its failure's stop reason and vendor message are not None or text")
    return found


def result_problems(adapter, result: object) -> list[str]:
    """What is wrong with a result: that it is not a ProviderResult, or a cost that is not None or a finite Decimal of at
    least 0, usage that is not a dict of JSON, a simulated flag that is not true or false, an actual provider that is not
    one of PROVIDERS, an actual model that is not nonblank text, a provider request ID that is not None or one the worker
    keeps (REQUEST_ID), or raw text that is not None or text."""
    if not isinstance(result, ProviderResult):
        return [f"generate returned {type(result).__name__}, not a ProviderResult"]
    checks = ((_amount(result.cost_usd), "its cost is not None or a finite Decimal of at least 0"),
              (type(result.usage) is dict and _json(result.usage), "its usage is not a dict of JSON"),
              (type(result.simulated) is bool, "its simulated flag is not true or false"),
              (type(result.actual_provider) is str and result.actual_provider in PROVIDERS, "its actual provider is not one of PROVIDERS"),
              (type(result.actual_model) is str and bool(result.actual_model.strip()), "its actual model is not nonblank text"),
              (result.provider_request_id is None or type(result.provider_request_id) is str and REQUEST_ID.fullmatch(result.provider_request_id) is not None,
               "its provider request ID is not one the worker keeps"),
              (result.raw_text is None or type(result.raw_text) is str, "its raw text is not text"))
    return [f"generate's result: {problem}" for valid, problem in checks if not valid]


def _bound(adapter, request) -> tuple[list[str], bool]:
    """The bound's problems, and whether the worker would go on to send the request."""
    try:
        bound = adapter.conservative_bound(request)
    except ProviderFailure as failure:
        return failure_problems(failure, "conservative_bound"), False
    except Exception as error:  # noqa: BLE001 - any other exception escapes the worker's authorization
        return [f"conservative_bound raised {type(error).__name__}, not ProviderFailure"], False
    if type(bound) is not Decimal or not bound.is_finite() or bound < 0:
        return [f"conservative_bound returned {bound!r}, not a finite Decimal of at least 0"], False
    return [], True


def _saved(adapter, request) -> list[str]:
    """The problems of the adapter's provider and model, and whether the worker can save the request and the attempt's
    configuration (tasks.py:463-471)."""
    found = []
    if not (type(adapter.provider) is str and adapter.provider in PROVIDERS):
        found.append("its provider is not one of PROVIDERS")
    if type(adapter.model) is not str or not adapter.model.strip():
        found.append("its model is not nonblank text")
    try:
        saved = tasks._saved_packet_digest(deepcopy(request.packet()))
        configuration = tasks._saved_packet_digest({"model": adapter.model, "request": tasks._request_shape(adapter, request)})
    except ProviderFailure as failure:
        return found + failure_problems(failure, "request.packet")
    if saved is None or configuration is None:
        found.append("the worker cannot save its request or its configuration")
    return found


def _generated(adapter, request) -> tuple[object, list[str]]:
    try:
        return adapter.generate(request), []
    except ProviderFailure as failure:
        return None, failure_problems(failure, "generate")
    except Exception as error:  # noqa: BLE001 - the worker settles it as unclassified, of unknown cost
        return None, [f"generate raised {type(error).__name__}, which the worker settles as unclassified_provider_failure of unknown cost"]


def _same(first: ProviderResult, second: object) -> bool:
    fields = ("cost_usd", "usage", "simulated", "actual_provider", "actual_model", "provider_request_id", "raw_text")
    return isinstance(second, ProviderResult) and all(getattr(first, name) == getattr(second, name) for name in fields) and (
        (first.output is None) == (second.output is None) and (first.output is None or first.output.model_dump() == second.output.model_dump()))


def problems(adapter, request, answered) -> list[str]:
    """What ``adapter`` and ``request`` break of the module docstring's list, in its order and with its stops; ``answered``
    lists what a result's answer breaks of its stage's contract."""
    before = deepcopy(request)
    found, send = _bound(adapter, request)
    if not send:
        return found + ([] if request == before else ["conservative_bound changed the request"])
    found += _saved(adapter, request)
    floor = tasks.sending_floor(request.stage)
    if not (math.isfinite(floor) and 0 < floor <= request.timeout_seconds):
        return found + [f"the stage's sending floor {floor!r} does not fit the request's timeout"]
    shorter = replace(request, timeout_seconds=floor)
    result, failed = _generated(adapter, shorter)
    if result is None:
        return found + failed + ([] if request == before else ["generate changed the request"])
    found += result_problems(adapter, result)
    if not found:
        found += answered(result)
        if result.simulated and not _same(result, _generated(adapter, shorter)[0]):
            found.append("a simulated result changed when the call was repeated")
    return found + ([] if request == before and shorter == replace(before, timeout_seconds=floor) else ["a call changed the request"])
