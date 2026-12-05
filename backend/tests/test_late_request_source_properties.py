"""Public native late-receipt request identity/source coherence."""
from decimal import Decimal
import json
from pathlib import Path
from tempfile import TemporaryDirectory
from uuid import uuid4

import httpx
import pytest
from hypothesis import Phase, example, given, settings, strategies as st
from fastapi.testclient import TestClient
from sqlalchemy import select

from backend.tests.test_native_stream_provenance_receipts import native_stream_operator
from backend.tests.test_providers import response_for
from round_robin.api.preflight import run_configuration
from round_robin.app import create_app
from round_robin.configuration import Settings
from round_robin.database.models import Attempt, BudgetOperation, Step, utcnow
from round_robin.database.services import lock_policies
from round_robin.fixtures import sample_brief
from round_robin.orchestration.admission import lock_work_run
from round_robin.orchestration.budget import reconcile_operation
from round_robin.orchestration.controller import advance_run
from round_robin.providers.http import HTTPProvider
from round_robin.providers.simulated import SimulatedProvider
from round_robin.worker.tasks import execute_step


SOURCES = ("x-request-id", "request-id", "response.id", "response.responseId")
INITIAL = ("partial", "complete", "column-only", "json-only", "conflicting", "empty", "orphan")


def _exercise_with_private_operator(initial_kind, suffix, relation, prior_source, incoming_source, legacy_has_source):
    old_id, other_id = "old-" + suffix, "json-" + suffix
    column_id = old_id if initial_kind in {"partial", "complete", "column-only", "conflicting"} else None
    json_id = other_id if initial_kind == "conflicting" else old_id if initial_kind in {"partial", "complete", "json-only"} else None
    saved_source = prior_source if initial_kind in {"complete", "conflicting", "orphan"} or initial_kind in {"column-only", "json-only"} and legacy_has_source else None
    incoming_id = None if relation == "missing" or incoming_source == "missing" else old_id if relation == "same" else "late-" + suffix
    expected_incoming_source = incoming_source if incoming_id is not None else None
    retained_id = column_id or json_id or incoming_id
    previous_bound_id = json_id or column_id
    expected_source = (saved_source if saved_source is not None and previous_bound_id is not None and previous_bound_id == retained_id else
                       expected_incoming_source if incoming_id is not None and incoming_id == retained_id else None)
    operator_path = Settings().provider_config_file
    original_operator = operator_path.read_bytes()
    operator = json.loads(original_operator)
    operator_path.write_text(json.dumps(operator))
    assert operator_path.stat().st_mode & 0o777 == 0o600
    try:
        config = run_configuration(Settings(), "live")
        assert config["funded"] and config["operator_configuration_hash"]
        with TemporaryDirectory(prefix="late-source-", dir=Path(Settings().artifact_directory).parent) as private:
            app = create_app("sqlite:///" + str(Path(private) / "receipt.sqlite"), settings=Settings(), initialize=True)
            sends, observed_cost = [], []
            try:
                with TestClient(app) as client:
                    meeting = client.post("/api/meetings", json={"command_id": str(uuid4()), "brief": sample_brief().model_dump(mode="json")}).json()
                    factory = app.state.session_factory
                    with factory.begin() as session:
                        for policy in lock_policies(session, "owner_local"):
                            policy.spending_locked = False
                            policy.limit_usd = "10"
                            policy.metadata_json = {**policy.metadata_json, "daily_usd": "10", "monthly_usd": "50"}
                    quote = client.post(f"/api/meetings/{meeting['id']}/preflight", json={"command_id": str(uuid4()), "expected_draft_revision": 1, "mode": "live"})
                    assert quote.status_code == 200 and quote.json()["blockers"] == [] and quote.json()["paid_access_enabled"]
                    started = client.post(f"/api/meetings/{meeting['id']}/runs", json={"command_id": str(uuid4()), "preflight_id": quote.json()["id"], "expected_draft_revision": 1})
                    assert started.status_code < 300, started.text
                    run_id = started.json()["id"]
                    with factory.begin() as session:
                        advance_run(session, lock_work_run(session, run_id))
                    with factory() as session:
                        step = session.scalars(select(Step).where(Step.run_id == run_id, Step.stage == "intake")).one()
                        step_id = step.id
                        provider = step.provider

                    class Adapter(HTTPProvider):
                        def __init__(self):
                            super().__init__(provider, config, transport=httpx.MockTransport(self.respond), api_key="synthetic-late-source")
                            self.simulator = SimulatedProvider(provider)

                        def respond(self, wire):
                            sends.append(wire)
                            with factory() as session:
                                attempt = session.scalar(select(Attempt).where(Attempt.step_id == step_id))
                                operation = session.get(BudgetOperation, attempt.id)
                                assert attempt.status == "authorized" and operation.status == "reserved"
                            raw = response_for(provider, self.answer)
                            raw["modelVersion" if provider == "google" else "model"] = "late-property-served"
                            raw.pop("id", None)
                            raw.pop("responseId", None)
                            headers = {}
                            if incoming_id is not None:
                                if incoming_source in {"x-request-id", "request-id"}:
                                    headers[incoming_source] = incoming_id
                                    if incoming_source == "x-request-id":
                                        headers["request-id"] = "secondary-" + suffix
                                else:
                                    raw["id" if incoming_source == "response.id" else "responseId"] = incoming_id
                            return httpx.Response(200, headers=headers, json=raw)

                        def generate(self, request):
                            self.answer = self.simulator.generate(request).output.model_dump(mode="json")
                            result = super().generate(request)
                            assert result.provider_request_id == incoming_id
                            assert result.provider_request_id_source == expected_incoming_source
                            assert result.cost_usd is not None and result.cost_usd > 0
                            observed_cost.append(result.cost_usd)
                            with factory.begin() as session:
                                attempt = session.scalar(select(Attempt).where(Attempt.step_id == step_id))
                                attempt.completed_at = utcnow()
                                attempt.status = attempt.usage_certainty = "unknown"
                                attempt.provider_request_id = column_id
                                saved = {"content_discarded": True, "provider_request_id": json_id, "provider_request_id_source": saved_source}
                                if initial_kind == "complete":
                                    saved.update(requested_model=config["models"][provider], reported_model="first-served", provider_response_id="first-response", reasoning_tokens=0)
                                attempt.response_json = saved
                                reconcile_operation(session, attempt.id, None, "unknown")
                            return result

                    result = execute_step(step_id, session_factory=factory, adapter_registry={provider: Adapter()})
                    assert result == {"status": "late_usage_reconciled"} and len(sends) == 1
                    with factory() as session:
                        attempts = list(session.scalars(select(Attempt).where(Attempt.run_id == run_id)))
                        operations = list(session.scalars(select(BudgetOperation).where(BudgetOperation.run_id == run_id)))
                        assert len(attempts) == 1
                        attempt = attempts[0]
                        operation = session.get(BudgetOperation, attempt.id)
                        assert operation is not None and operation.kind == "model"
                        assert sum(item.id == attempt.id for item in operations) == 1
                        original_operation_count = len(operations)
                        original_operation_states = {item.id: {column.name: getattr(item, column.name) for column in BudgetOperation.__table__.columns} for item in operations}
                        assert attempt.usage_certainty == "reported" and operation.status == "settled"
                        assert Decimal(operation.settled_usd) == observed_cost[0] == Decimal(attempt.settled_usd)
                        assert attempt.response_json["provider_request_id"] == attempt.provider_request_id == retained_id
                        assert attempt.response_json["provider_request_id_source"] == expected_source
                        if retained_id is None:
                            assert attempt.response_json["provider_request_id_source"] is None
                        if initial_kind == "complete":
                            assert attempt.response_json["reasoning_tokens"] == 0 and attempt.response_json["reported_model"] == "first-served"
                        saved_step = session.get(Step, step_id)
                        assert saved_step.result_json is None and saved_step.calls == 1
                        saved_pair = (attempt.provider_request_id, attempt.response_json["provider_request_id_source"])
                    execute_step(step_id, session_factory=factory, adapter_registry={provider: Adapter()})
                    assert len(sends) == 1
                    with factory() as session:
                        assert len(list(session.scalars(select(Attempt).where(Attempt.run_id == run_id)))) == 1
                        replay_operations = list(session.scalars(select(BudgetOperation).where(BudgetOperation.run_id == run_id)))
                        assert len(replay_operations) == original_operation_count
                        assert {item.id: {column.name: getattr(item, column.name) for column in BudgetOperation.__table__.columns} for item in replay_operations} == original_operation_states
                        attempt = session.scalar(select(Attempt).where(Attempt.step_id == step_id))
                        assert (attempt.provider_request_id, attempt.response_json["provider_request_id_source"]) == saved_pair
                        assert Decimal(attempt.settled_usd) == observed_cost[0]
                        assert session.get(Step, step_id).result_json is None
            finally:
                app.state.engine.dispose()
    finally:
        operator_path.write_bytes(original_operator)


def exercise_native_pair(initial_kind, suffix, relation, prior_source, incoming_source, legacy_has_source):
    """Each generated example owns fresh operator, SQLite, artifact and gate state."""
    import os
    import round_robin.orchestration.configuration as dispatch_configuration

    parent_settings = Settings()
    source_operator = parent_settings.provider_config_file.read_bytes()
    environment_names = ("ROUND_ROBIN_PROVIDER_CONFIG_FILE", "ROUND_ROBIN_PAID_ACCESS", "ROUND_ROBIN_ARTIFACT_DIRECTORY", "ROUND_ROBIN_DURABILITY_CONTROL_DIRECTORY")
    prior_environment = {name: os.environ.get(name) for name in environment_names}
    prior_settings = dispatch_configuration.settings
    real_verifier = dispatch_configuration.verify_frozen_configuration
    try:
        with TemporaryDirectory(prefix="isolated-late-source-", dir=Path(parent_settings.artifact_directory).parent) as private:
            operator_path = Path(private) / "operator.json"
            descriptor = os.open(operator_path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
            with os.fdopen(descriptor, "wb") as stream:
                stream.write(source_operator)
            with pytest.MonkeyPatch.context() as scoped:
                scoped.setenv("ROUND_ROBIN_PROVIDER_CONFIG_FILE", str(operator_path))
                scoped.setenv("ROUND_ROBIN_PAID_ACCESS", "1")
                scoped.setenv("ROUND_ROBIN_ARTIFACT_DIRECTORY", str(Path(private) / "artifacts"))
                scoped.setenv("ROUND_ROBIN_DURABILITY_CONTROL_DIRECTORY", str(Path(private) / "durability"))
                scoped.setattr(dispatch_configuration, "settings", Settings())
                assert dispatch_configuration.verify_frozen_configuration is real_verifier
                _exercise_with_private_operator(initial_kind, suffix, relation, prior_source, incoming_source, legacy_has_source)
    finally:
        assert dispatch_configuration.settings is prior_settings
        assert dispatch_configuration.verify_frozen_configuration is real_verifier
        assert {name: os.environ.get(name) for name in environment_names} == prior_environment


@pytest.mark.usefixtures("native_stream_operator")
@pytest.mark.parametrize("initial_kind", INITIAL)
@settings(phases=(Phase.explicit, Phase.generate), max_examples=20, deadline=None)
@example(suffix="a", relation="different", prior_source="x-request-id", incoming_source="request-id", legacy_has_source=True)
@given(suffix=st.text(alphabet="abcxyz012", min_size=1, max_size=6),
       relation=st.sampled_from(["same", "different", "missing"]),
       prior_source=st.sampled_from(SOURCES),
       incoming_source=st.sampled_from([*SOURCES, "missing"]),
       legacy_has_source=st.booleans())
def test_late_request_source_is_bound_to_the_retained_identity(initial_kind, suffix, relation, prior_source, incoming_source, legacy_has_source):
    exercise_native_pair(initial_kind, suffix, relation, prior_source, incoming_source, legacy_has_source)
