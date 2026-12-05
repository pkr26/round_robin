"""Application failures must never impersonate invalid frozen brief validation."""

import pytest

from round_robin.errors import RoundRobinError
from round_robin.operations.recovery import OperationError
from round_robin.orchestration.budget import BudgetDenied
from round_robin.orchestration.saved_state import SavedStateUnreadable
from round_robin.providers.base import ProviderFailure
from round_robin.providers.images import ImageFundingLocked
from round_robin.reports.exports import ExportFailure, UnsupportedPdfText
from round_robin.reports.read_adapters import UnreadableReport
from round_robin.reports.storage import StorageFailure
from round_robin.research.calculator import CalculationError
from round_robin.research.claims import ClaimRejected
from round_robin.research.fetcher import FetchRejected, FetchUnavailable
from round_robin.research.queries import QueryRejected
from round_robin.visual.assets import UnsafeRaster
from round_robin.visual.iterations import VisualLimit
from round_robin.visual.renderers.interface import (
    IsolatedRendererRequired,
    NativeRendererError,
    NativeRendererTimeout,
)


@pytest.mark.parametrize(
    "error_type",
    [
        BudgetDenied, CalculationError, ClaimRejected, ExportFailure,
        FetchRejected, FetchUnavailable, ImageFundingLocked, IsolatedRendererRequired,
        NativeRendererError, NativeRendererTimeout, OperationError, ProviderFailure,
        QueryRejected, SavedStateUnreadable, StorageFailure, UnreadableReport,
        UnsafeRaster, UnsupportedPdfText, VisualLimit,
    ],
)
def test_domain_failures_are_distinct_from_value_validation(error_type):
    error = error_type("synthetic_domain_failure")
    with pytest.raises(RoundRobinError) as caught:
        try:
            raise error
        except ValueError:
            pytest.fail("A domain failure entered a native value-validation handler")
    assert caught.value is error


@pytest.mark.parametrize(
    "error_type",
    [BudgetDenied, SavedStateUnreadable, ProviderFailure, ImageFundingLocked,
     FetchUnavailable, IsolatedRendererRequired, NativeRendererError],
)
def test_existing_runtime_error_contract_is_preserved(error_type):
    assert isinstance(error_type("synthetic_domain_failure"), RuntimeError)
