"""Visual capacity state never reaches text admission, and the image worker's own capacity hold stays bounded.

Until fix #5 (budget-admission-2; docs/adr/0005) text admission read every design operation. A corrupt visual record
failed every text call closed, a valid image lease delayed every text meeting's proposal cutoff, and a purge tombstone
made that delay infinite, so every later text meeting skipped its proposals. These tests pinned that coupling as
"conservative". Text admission now reads text calls only. The image worker's capacity check still counts in-flight image
work and still fails closed on a visual record it cannot read, and a purge tombstone holds image capacity only until one
lease after its call was authorized.
"""
from copy import deepcopy
from datetime import timedelta
from decimal import Decimal
from types import SimpleNamespace

import pytest
from round_robin.database.models import Attempt, BudgetOperation, Event, Step
from round_robin.database.visual_models import DesignOperation
from round_robin.orchestration.admission import lock_work_run
from round_robin.orchestration.controller import advance_run
from round_robin.providers.base import ProviderFailure
from round_robin.providers.simulated import SimulatedProvider
from round_robin.worker import image_tasks
from round_robin.worker.tasks import execute_step
from sqlalchemy import create_engine, select
from sqlalchemy.orm import sessionmaker

from backend.tests.test_image_provider import synthetic_image_configuration
from backend.tests.test_image_worker import seed_image
from backend.tests.test_orchestration import factory as factory  # noqa: PLC0414
from backend.tests.test_orchestration import seed

PROVIDERS = ("openai", "anthropic", "google")
CONTROL = object()
#: What text admission sees when nothing of text holds capacity: no cutoff delay and every optional and mandatory slot.
UNTOUCHED = (0.0, {(provider, mandatory): True for provider in PROVIDERS for mandatory in (False, True)})


def text_capacity(session):
    """What text admission sees: the cutoff delay and every provider's optional and mandatory slot."""
    from round_robin.orchestration.admission import capacity_delay_seconds, provider_capacity_available
    return capacity_delay_seconds(session), {(provider, mandatory): provider_capacity_available(session, provider, mandatory=mandatory)
                                             for provider in PROVIDERS for mandatory in (False, True)}


def image_capacity_at(session, monkeypatch, moment, *, kind="generation", provider="openai"):
    """Whether the image worker would let another design's queued ``kind`` call to ``provider`` start at ``moment``."""
    with monkeypatch.context() as patch:
        patch.setattr(image_tasks, "utcnow", lambda: moment)
        return image_tasks._capacity(session, SimpleNamespace(), SimpleNamespace(id="another_design_call", provider=provider, payload={"kind": kind}))


def tombstone_bound(session, operation_id="image_operation_one"):
    """One lease after the operation's authorization: its ledger row's time, else its own creation."""
    from round_robin.orchestration.budget import aware
    ledger = session.get(BudgetOperation, operation_id)
    start = ledger.authorized_at if ledger is not None else session.get(DesignOperation, operation_id).created_at
    return aware(start) + timedelta(seconds=image_tasks.IMAGE_LEASE_SECONDS)


def _database(path):
    from round_robin.database.models import Base
    engine = create_engine(f"sqlite:///{path}", connect_args={"check_same_thread": False})
    Base.metadata.create_all(engine)
    return engine, sessionmaker(engine, expire_on_commit=False)


def _failing_intake(factory, damaged, reported):
    """A paid intake call fails after it was sent; while it is in flight a visual record is damaged (unless CONTROL)."""
    run_id = seed(factory)
    seed_image(factory, synthetic_image_configuration())
    with factory.begin() as session:
        advance_run(session, lock_work_run(session, run_id))
        step_id = session.scalar(select(Step.id).where(Step.run_id == run_id, Step.stage == "intake"))

    class FailingProvider(SimulatedProvider):
        def generate(self, request):
            self.calls += 1
            if damaged is not CONTROL:
                with factory.begin() as session:
                    session.get(DesignOperation, "image_operation_one").payload = deepcopy(damaged)
            raise ProviderFailure("authentication", may_have_sent=True, cost_usd=Decimal(0) if reported else None,
                                  provider_request_id="synthetic_request")

    first, fallback = FailingProvider("openai"), SimulatedProvider("anthropic")
    result = execute_step(step_id, session_factory=factory, adapter_registry={"openai": first, "anthropic": fallback})
    with factory() as session:
        step = session.get(Step, step_id)
        attempt = session.scalar(select(Attempt).where(Attempt.step_id == step_id))
        ledger = session.get(BudgetOperation, attempt.id)
        events = sorted(event.event_type for event in session.scalars(select(Event).where(Event.run_id == run_id)))
        outcome = {"result": result["status"], "calls": (first.calls, fallback.calls), "events": events,
                   "attempt": (attempt.status, attempt.usage_certainty, attempt.completed_at is not None, attempt.provider_request_id),
                   "ledger": ledger.status, "step": (step.status, step.provider, step.calls)}
        return outcome, session.get(DesignOperation, "image_operation_one").payload


@pytest.mark.parametrize("damaged", [None, [], {"status": "authorized", "lease_expires_at": "invalid"},
                                      {"status": "authorized", "lease_expires_at": None},
                                      {"status": "authorized", "lease_expires_at": []},
                                      {"kind": "vision", "status": "claimed"},
                                      {"kind": "vision", "status": "running"},
                                      {"kind": "vision", "status": "unrecognized"}])
@pytest.mark.parametrize("reported", [False, True])
def test_corrupt_visual_state_written_during_a_text_call_never_changes_its_receipt(factory, tmp_path, damaged, reported):
    outcome, payload = _failing_intake(factory, damaged, reported)
    engine, control_factory = _database(tmp_path / "control.sqlite")
    try:
        control, _ = _failing_intake(control_factory, CONTROL, reported)
    finally:
        engine.dispose()
    # The paid receipt is kept exactly as it is kept with no damaged visual record: the call is not sent again here, and
    # the step's recovery is decided as for any intake after an authentication failure, from text capacity alone.
    assert outcome["result"] == "persisted" and outcome["calls"] == (1, 0)
    assert outcome["attempt"][2:] == (True, "synthetic_request")
    assert (outcome["attempt"][:2], outcome["ledger"]) == ((("failed", "reported"), "settled") if reported else (("unknown", "unknown"), "unknown"))
    assert outcome["step"][2] == 1
    assert outcome == control
    assert payload == damaged  # text work never rewrites a visual record


@pytest.mark.parametrize("damaged", [None, [], {"status": "authorized", "lease_expires_at": "invalid"},
                                      {"status": "authorized", "lease_expires_at": None},
                                      {"kind": "vision", "status": "claimed"},
                                      {"kind": "vision", "status": "running"},
                                      {"kind": "vision", "status": "unrecognized"}])
def test_corrupt_visual_state_never_blocks_a_text_call(factory, damaged):
    run_id = seed(factory)
    seed_image(factory, synthetic_image_configuration())
    with factory.begin() as session:
        advance_run(session, lock_work_run(session, run_id))
        step_id = session.scalar(select(Step.id).where(Step.run_id == run_id, Step.stage == "intake"))
        session.get(DesignOperation, "image_operation_one").payload = deepcopy(damaged)
    with factory() as session:
        assert text_capacity(session) == UNTOUCHED
    first, fallback = SimulatedProvider("openai"), SimulatedProvider("anthropic")
    result = execute_step(step_id, session_factory=factory, adapter_registry={"openai": first, "anthropic": fallback})
    assert result["status"] == "persisted" and (first.calls, fallback.calls) == (1, 0)
    with factory() as session:
        assert session.get(Step, step_id).status == "succeeded"
        assert session.get(DesignOperation, "image_operation_one").payload == damaged


def test_corrupt_visual_state_still_fails_image_capacity_closed(factory, monkeypatch):
    """The image worker cannot read the record, so it cannot prove a slot free: new image work fails closed."""
    from round_robin.database.models import utcnow
    from round_robin.visual.iterations import VisualLimit
    seed(factory)
    seed_image(factory, synthetic_image_configuration())
    with factory.begin() as session:
        session.get(DesignOperation, "image_operation_one").payload = None
    with factory() as session, pytest.raises(VisualLimit):
        image_capacity_at(session, monkeypatch, utcnow())


def test_statusless_legacy_review_supplement_is_not_an_inflight_image_call(factory, tmp_path):
    from dataclasses import asdict

    from round_robin.database.visual_models import DesignReview, DesignVersion
    from round_robin.orchestration.admission import (
        capacity_delay_seconds,
        provider_capacity_available,
    )
    from round_robin.visual.assets import validate_raster
    from round_robin.visual.service import saved_version_reviews

    from backend.tests.test_visual import png
    from backend.tests.test_visual_review_commit_mutation_regressions import (
        new_critique,
        new_receipt,
    )
    seed(factory)
    seed_image(factory, synthetic_image_configuration())
    raster = validate_raster(png())
    with factory.begin() as session:
        version = DesignVersion(id="version_old", session_id="design_image", version=1, canonical_hash=raster.canonical_hash,
                                original_hash=raster.original_hash, asset_path=str(tmp_path / "synthetic.png"),
                                width=raster.width, height=raster.height, source_kind="upload", provenance={})
        session.add(version)
        session.flush()
        receipt = new_receipt(version, "anthropic")
        critique = new_critique(version, receipt).model_dump(mode="json")
        session.add(DesignReview(id="review_old", session_id="design_image", version_id=version.id, provider="anthropic", receipt=asdict(receipt), critique=critique))
        session.add(DesignOperation(id="supplement_old", session_id="design_image", provider="anthropic",
                                    payload={"kind": "review_supplement", "version_id": version.id, "source_review_id": "review_old", "receipt": asdict(receipt), "critique": critique}))
    with factory() as session:
        reviews, supplements = saved_version_reviews(session, "version_old")
        assert len(reviews) == len(supplements) == 1
        assert capacity_delay_seconds(session) == 0
        assert provider_capacity_available(session, "openai")


@pytest.mark.parametrize("status", ["authorized", "unknown"])
def test_deleted_ambiguous_operation_holds_image_capacity_until_its_bound_and_never_text_capacity(factory, monkeypatch, status):
    from round_robin.database.visual_models import DesignSession
    seed(factory)
    seed_image(factory, synthetic_image_configuration())
    with factory.begin() as session:
        session.get(DesignSession, "design_image").status = "deleted"
        session.get(DesignOperation, "image_operation_one").payload = {"status": status}
    with factory() as session:
        assert text_capacity(session) == UNTOUCHED
        bound = tombstone_bound(session)  # never authorized here, so one lease after the row was created
        assert image_capacity_at(session, monkeypatch, bound - timedelta(seconds=1)) is False
        assert image_capacity_at(session, monkeypatch, bound + timedelta(seconds=1)) is True


@pytest.mark.parametrize("status,ambiguous", [("queued", False), ("completed", False), ("authorized", True), ("unknown", True)])
def test_real_purge_tombstone_holds_only_image_capacity_and_only_until_its_bound(factory, tmp_path, monkeypatch, status, ambiguous):
    from round_robin.database.models import utcnow
    from round_robin.database.visual_models import DesignSession
    from round_robin.visual.service import purge_designs
    seed(factory)
    seed_image(factory, synthetic_image_configuration())
    with factory.begin() as session:
        operation = session.get(DesignOperation, "image_operation_one")
        operation.payload = {**operation.payload, "status": status, "lease_expires_at": utcnow().isoformat()}
    with factory.begin() as session:
        purge_designs(session, "meeting_image", tmp_path)
    with factory() as session:
        assert session.get(DesignSession, "design_image").status == "deleted"
        assert "kind" not in session.get(DesignOperation, "image_operation_one").payload
        assert text_capacity(session) == UNTOUCHED
        bound = tombstone_bound(session)
        assert image_capacity_at(session, monkeypatch, bound - timedelta(seconds=1)) is not ambiguous
        assert image_capacity_at(session, monkeypatch, bound + timedelta(seconds=1)) is True


@pytest.mark.parametrize("expired", [False, True])
def test_valid_visual_lease_never_delays_text_and_holds_image_capacity_until_it_lapses(factory, monkeypatch, expired):
    from round_robin.database.models import utcnow
    from round_robin.orchestration import admission
    seed(factory)
    seed_image(factory, synthetic_image_configuration())
    now = utcnow()
    with factory.begin() as session:
        operation = session.get(DesignOperation, "image_operation_one")
        operation.payload = {**operation.payload, "status": "authorized",
                             "lease_expires_at": (now + timedelta(seconds=-1 if expired else 30)).isoformat()}
    monkeypatch.setattr(admission, "utcnow", lambda: now)
    with factory() as session:
        assert text_capacity(session) == UNTOUCHED
        # Another generation waits while this one's lease is live, and may start once it lapses.
        assert image_capacity_at(session, monkeypatch, now) is expired
        assert image_capacity_at(session, monkeypatch, now + timedelta(seconds=31)) is True


@pytest.mark.parametrize("providers,target,expected", [
    (["openai"], "openai", True),
    (["anthropic"], "openai", True),
    (["openai", "openai"], "openai", False),
    (["anthropic", "google"], "openai", True),
    (["openai", "anthropic", "google"], "openai", False),
])
def test_real_purged_tombstones_count_image_slots_until_their_bound_and_never_text_slots(factory, tmp_path, monkeypatch, providers, target, expected):
    from round_robin.visual.service import purge_designs
    seed(factory)
    seed_image(factory, synthetic_image_configuration())
    identities = ["image_operation_one"] + [f"extra_visual_{index}" for index in range(1, len(providers))]
    with factory.begin() as session:
        operation = session.get(DesignOperation, "image_operation_one")
        operation.provider = providers[0]
        operation.payload = {**operation.payload, "status": "authorized"}
        for index, provider in enumerate(providers[1:], 1):
            session.add(DesignOperation(id=f"extra_visual_{index}", session_id="design_image", provider=provider,
                                        payload={"kind": "vision", "status": "unknown"}))
    with factory.begin() as session:
        purge_designs(session, "meeting_image", tmp_path)
    with factory() as session:
        assert text_capacity(session) == UNTOUCHED
        bounds = [tombstone_bound(session, identity) for identity in identities]
        # A critique for the target provider counts the tombstones in the global and per-provider image slots, until
        # the last of them reaches its bound.
        assert image_capacity_at(session, monkeypatch, min(bounds) - timedelta(seconds=1), kind="vision", provider=target) is expected
        assert image_capacity_at(session, monkeypatch, max(bounds) + timedelta(seconds=1), kind="vision", provider=target) is True


@pytest.mark.parametrize("damage", ["invalid_provider", "mismatched_owner"])
def test_ambiguous_tombstone_with_invalid_provider_or_scope_never_touches_text(factory, tmp_path, monkeypatch, damage):
    from round_robin.database.visual_models import DesignSession
    from round_robin.visual.service import purge_designs
    seed(factory)
    seed_image(factory, synthetic_image_configuration())
    with factory.begin() as session:
        operation = session.get(DesignOperation, "image_operation_one")
        operation.payload = {**operation.payload, "status": "authorized"}
        if damage == "invalid_provider": operation.provider = "not_a_provider"
    with factory.begin() as session:
        purge_designs(session, "meeting_image", tmp_path)
    if damage == "mismatched_owner":
        with factory.begin() as session:
            session.get(DesignSession, "design_image").owner_id = "owner_inconsistent"
    with factory() as session:
        assert text_capacity(session) == UNTOUCHED
        bound = tombstone_bound(session)
        assert image_capacity_at(session, monkeypatch, bound - timedelta(seconds=1)) is False
        assert image_capacity_at(session, monkeypatch, bound + timedelta(seconds=1)) is True


@pytest.mark.parametrize("damage", ["invalid_provider", "mismatched_owner"])
def test_active_authorized_visual_with_invalid_provider_or_scope_never_touches_text(factory, monkeypatch, damage):
    from round_robin.database.models import utcnow
    from round_robin.database.visual_models import DesignSession
    seed(factory)
    seed_image(factory, synthetic_image_configuration())
    now = utcnow()
    with factory.begin() as session:
        operation = session.get(DesignOperation, "image_operation_one")
        operation.payload = {**operation.payload, "status": "authorized", "lease_expires_at": (now + timedelta(seconds=30)).isoformat()}
        if damage == "invalid_provider": operation.provider = "not_a_provider"
        if damage == "mismatched_owner": session.get(DesignSession, "design_image").owner_id = "owner_inconsistent"
    with factory() as session:
        assert text_capacity(session) == UNTOUCHED
        assert image_capacity_at(session, monkeypatch, now) is False
        assert image_capacity_at(session, monkeypatch, now + timedelta(seconds=31)) is True
