"""Regression coverage for visual capacity authorization boundaries."""

from copy import deepcopy
from datetime import timedelta

import pytest
from sqlalchemy.exc import SQLAlchemyError

from backend.tests.test_image_provider import image_configuration
from backend.tests.test_image_worker import image_factory, seed_image, FakeImageAdapter
from backend.tests.test_orchestration import seed, drain
from round_robin.database.models import Meeting, BudgetOperation, Run
from round_robin.database.visual_models import DesignSession, DesignOperation
from round_robin.orchestration.budget import aware
from round_robin.visual.capacity import image_capacity_expiry
from round_robin.visual.iterations import VisualLimit
from round_robin.visual.service import purge_designs
from round_robin.worker import image_tasks


class Lost(FakeImageAdapter):
    def submit(self, packet, authorization, *, idempotency_key):
        self._received(packet, authorization)
        raise KeyboardInterrupt("tester lost worker")


def snapshot(factory, model, identity):
    with factory() as s:
        row = s.get(model, identity)
        return {c.name: deepcopy(getattr(row, c.name)) for c in model.__table__.columns}


def setup(factory, config, tmp_path):
    design, op = seed_image(factory, config)
    with factory.begin() as s:
        d = s.get(DesignSession, design)
        o = s.get(DesignOperation, op)
        s.add(
            Meeting(
                id="meeting_tester_fresh",
                owner_id=d.owner_id,
                title="Independent later image",
            )
        )
        s.flush()
        values = {
            c.name: deepcopy(getattr(d, c.name))
            for c in d.__table__.columns
            if c.name not in {"id", "meeting_id"}
        }
        s.add(
            DesignSession(
                id="design_tester_fresh",
                meeting_id="meeting_tester_fresh",
                **values,
            )
        )
        s.flush()
        s.add(
            DesignOperation(
                id="operation_tester_fresh",
                session_id="design_tester_fresh",
                provider=o.provider,
                payload={**deepcopy(o.payload), "session_id": "design_tester_fresh"},
            )
        )
    a = Lost("openai", config, factory)
    with pytest.raises(KeyboardInterrupt):
        image_tasks.execute_image_operation(
            op,
            session_factory=factory,
            provider_registry={"openai": a},
            artifact_directory=tmp_path,
        )
    money = snapshot(factory, BudgetOperation, op)
    expiry = aware(money["authorized_at"]) + timedelta(seconds=720)
    return design, op, a, money, expiry


def inspect(factory, op):
    with factory() as s:
        o = s.get(DesignOperation, op)
        return image_capacity_expiry(s, o, s.get(DesignSession, o.session_id))


def room(factory):
    with factory() as s:
        return image_tasks._capacity(
            s,
            s.get(DesignSession, "design_tester_fresh"),
            s.get(DesignOperation, "operation_tester_fresh"),
        )


def complete_text(factory, suffix):
    r = seed(factory, suffix=suffix)
    drain(factory)
    with factory() as s:
        assert (s.get(Run, r).status, s.get(Run, r).stop_reason) == (
            "completed",
            "protocol_complete",
        )


@pytest.mark.parametrize(
    "damage", ["early_microsecond", "late_microsecond", "malformed", "number"]
)
def test_cached_bound_alone_cannot_override_valid_authorization(
    image_factory, image_configuration, tmp_path, damage
):
    d, o, a, money, expiry = setup(image_factory, image_configuration, tmp_path)
    with image_factory.begin() as s:
        purge_designs(s, "meeting_image", tmp_path)
        row = s.get(DesignOperation, o)
        wrong = {
            "early_microsecond": (expiry - timedelta(microseconds=1)).isoformat(),
            "late_microsecond": (expiry + timedelta(microseconds=1)).isoformat(),
            "malformed": "not-a-time",
            "number": 720,
        }[damage]
        row.payload = {**row.payload, "capacity_expires_at": wrong}
    with pytest.raises(VisualLimit):
        inspect(image_factory, o)
    with image_factory.begin() as s:
        purge_designs(s, "meeting_image", tmp_path)
    with image_factory() as s:
        assert s.get(DesignOperation, o).payload["capacity_expires_at"] == wrong
        assert s.get(DesignSession, d).frozen_brief == {}
    target = FakeImageAdapter("openai", image_configuration, image_factory)
    assert image_tasks.execute_image_operation(
        "operation_tester_fresh",
        session_factory=image_factory,
        provider_registry={"openai": target},
        artifact_directory=tmp_path,
    ) == {"status": "blocked"}
    assert target.calls == 0 and a.calls == 1
    with image_factory() as s:
        assert s.get(BudgetOperation, "operation_tester_fresh") is None
    complete_text(image_factory, "cached_" + damage)
    assert snapshot(image_factory, BudgetOperation, o) == money


@pytest.mark.parametrize("lease", ["extended", "absent", "earlier"])
def test_readable_authorized_lease_is_capped_by_original_send(
    image_factory, image_configuration, tmp_path, monkeypatch, lease
):
    d, o, a, money, expiry = setup(image_factory, image_configuration, tmp_path)
    expected = expiry - timedelta(seconds=37) if lease == "earlier" else expiry
    with image_factory.begin() as s:
        row = s.get(DesignOperation, o)
        data = {**row.payload}
        if lease == "absent":
            data.pop("lease_expires_at")
        else:
            data["lease_expires_at"] = (
                expiry + timedelta(days=30) if lease == "extended" else expected
            ).isoformat()
        row.payload = data
    assert inspect(image_factory, o) == expected
    monkeypatch.setattr(
        image_tasks, "utcnow", lambda: expected - timedelta(microseconds=1)
    )
    assert not room(image_factory)
    monkeypatch.setattr(image_tasks, "utcnow", lambda: expected)
    assert room(image_factory)
    assert image_tasks.execute_image_operation(
        o,
        session_factory=image_factory,
        provider_registry={"openai": a},
        artifact_directory=tmp_path,
    ) == {"status": "already_authorized_or_settled"}
    assert a.calls == 1 and snapshot(image_factory, BudgetOperation, o) == money


def test_capacity_database_read_failure_rolls_back_and_can_retry_once(
    image_factory, image_configuration, tmp_path, monkeypatch
):
    d, o, a, money, expiry = setup(image_factory, image_configuration, tmp_path)
    with image_factory.begin() as s:
        purge_designs(s, "meeting_image", tmp_path)
    target_before = snapshot(image_factory, DesignOperation, "operation_tester_fresh")
    design_before = snapshot(image_factory, DesignSession, "design_tester_fresh")
    target = FakeImageAdapter("openai", image_configuration, image_factory)
    original = image_tasks.image_capacity_expiry

    def broken(s, row, owner):
        if row.id == o:
            raise SQLAlchemyError("synthetic capacity query failure")
        return original(s, row, owner)

    with monkeypatch.context() as patch:
        patch.setattr(image_tasks, "image_capacity_expiry", broken)
        result = image_tasks.execute_image_operation(
            "operation_tester_fresh",
            session_factory=image_factory,
            provider_registry={"openai": target},
            artifact_directory=tmp_path,
        )
        assert result == {"status": "authorization_unconfirmed"}
        assert (
            snapshot(image_factory, DesignOperation, "operation_tester_fresh")
            == target_before
        )
        assert (
            snapshot(image_factory, DesignSession, "design_tester_fresh")
            == design_before
        )
        complete_text(image_factory, "failure_injection")
    with image_factory() as s:
        assert s.get(BudgetOperation, "operation_tester_fresh") is None
    assert snapshot(image_factory, BudgetOperation, o) == money and target.calls == 0
    monkeypatch.setattr(image_tasks, "utcnow", lambda: expiry)
    assert image_tasks.execute_image_operation(
        "operation_tester_fresh",
        session_factory=image_factory,
        provider_registry={"openai": target},
        artifact_directory=tmp_path,
    ) == {"status": "persisted"}
    assert target.calls == 1 and a.calls == 1
    assert snapshot(image_factory, BudgetOperation, o) == money
