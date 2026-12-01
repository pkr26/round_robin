import json

from fastapi.testclient import TestClient
import httpx
from pydantic import ValidationError
import pytest
from sqlalchemy import select

from backend.tests.audit_register import AuditBehaviorFailure
from backend.tests.test_orchestration import drain
from backend.tests.test_providers import output, response_for
from backend.tests.test_runtime_regressions import live_app, start_live
from round_robin.database.models import Step
from round_robin.providers.base import ProviderOutput
from round_robin.providers.http import HTTPProvider


PROVIDERS = ("openai", "anthropic", "google")


@pytest.fixture
def disagreeing_panel(tmp_path, monkeypatch):
    app, configuration = live_app(tmp_path, monkeypatch)
    calls = []

    def adapter(vendor):
        def deliver(request):
            body = json.loads(request.content)
            if vendor == "openai":
                guidance, packet = body["instructions"], body["input"][0]["content"]
            elif vendor == "anthropic":
                guidance, packet = body["system"], body["messages"][0]["content"]
            else:
                guidance = body["systemInstruction"]["parts"][0]["text"]
                packet = body["contents"][0]["parts"][0]["text"]
            packet = json.loads(packet)
            stage = packet["stage"]
            pick = "option_b" if stage in {"proposal", "audit"} else "option_a"
            content = output()
            # This panel isolates disagreement over the pick, with no scoped
            # requirement assessments or claims in its synthetic response.
            content.update(summary=f"I prefer {pick} based on the accompanying synthetic offer.", reference_ids=[],
                           constraints=[],
                           recommendation_option_id=pick if stage != "intake" else None,
                           audit_passed=True if stage == "audit" else None)
            calls.append((vendor, guidance, packet))
            return httpx.Response(200, json=response_for(vendor, content))

        return HTTPProvider(vendor, {**configuration.model_dump(mode="json"), "mode": "live"},
                            transport=httpx.MockTransport(deliver), api_key="synthetic-key")

    with TestClient(app) as client:
        _, run_id = start_live(client)
        drain(app.state.session_factory, {vendor: adapter(vendor) for vendor in PROVIDERS})
        response = client.get(f"/api/runs/{run_id}/report")
        assert response.status_code == 200, response.text
        report = response.json()
        assert report["execution_status"] in {"completed", "completed_with_limitations"}
        assert report["usage"]["request_count"] == len(calls)
    with app.state.session_factory() as session:
        steps = list(session.scalars(select(Step).where(Step.run_id == run_id)))
    return report, calls, steps


@pytest.mark.xfail(strict=True, raises=AuditBehaviorFailure, reason="deliberation-science-1")
def test_deliberation_science_1(disagreeing_panel):
    report, _, steps = disagreeing_panel
    proposals = [step.result_json["output"] for step in steps if step.stage == "proposal"]
    assert [entry["recommendation_option_id"] for entry in proposals] == ["option_b"] * 3
    selection = report["recommendation"] or {}
    if selection.get("option_id") == "option_a" and not report["dissent"]:
        raise AuditBehaviorFailure("deliberation-science-1", "The published answer silently overrides unanimous independent openings")
    assert selection.get("option_id") == "option_b" or report["dissent"]


@pytest.mark.xfail(strict=True, raises=AuditBehaviorFailure, reason="deliberation-science-3")
def test_deliberation_science_3(disagreeing_panel):
    _, calls, _ = disagreeing_panel
    openings = [(vendor, guidance, packet) for vendor, guidance, packet in calls if packet["stage"] == "proposal"]
    assert {vendor for vendor, _, _ in openings} == set(PROVIDERS)
    assert all(not packet["peer_outputs"] for _, _, packet in openings)
    identical_instructions = len({guidance for _, guidance, _ in openings}) == 1
    packet_without_role = [{key: value for key, value in packet.items() if key != "role"} for _, _, packet in openings]
    if identical_instructions and all(packet["role"] == vendor for vendor, _, packet in openings) and all(
        packet == packet_without_role[0] for packet in packet_without_role[1:]
    ):
        raise AuditBehaviorFailure("deliberation-science-3", "The openings assign no analytical perspective beyond the provider name")
    assert not identical_instructions or len({packet["role"] for _, _, packet in openings}) == 3
    assert all(packet["role"] != vendor for vendor, _, packet in openings)


@pytest.mark.xfail(strict=True, raises=AuditBehaviorFailure, reason="vision-gap-1")
def test_vision_gap_1(disagreeing_panel):
    _, calls, _ = disagreeing_panel
    stages = [(vendor, packet["stage"]) for vendor, _, packet in calls]
    exchanges = [(vendor, packet) for vendor, _, packet in calls
                 if packet["stage"] in {"critique", "cross_exam", "rebuttal", "revision"} and packet["peer_outputs"]]
    if not exchanges and {stage for _, stage in stages} == {"intake", "proposal", "synthesis", "audit"}:
        raise AuditBehaviorFailure("vision-gap-1", "The production meeting ends without any adviser reviewing a peer's opening")
    assert exchanges


@pytest.mark.xfail(strict=True, raises=AuditBehaviorFailure, reason="deliberation-science-9")
def test_deliberation_science_9():
    response = output()
    ProviderOutput.model_validate(response)
    probabilities = {"option_a": 0.51, "option_b": 0.49}
    try:
        assessed = ProviderOutput.model_validate({**response, "option_probabilities": probabilities})
    except ValidationError as error:
        if [(item["type"], item["loc"]) for item in error.errors()] == [("extra_forbidden", ("option_probabilities",))]:
            raise AuditBehaviorFailure("deliberation-science-9", "The adviser contract rejects explicit per-option uncertainty") from error
        raise
    assert assessed.model_dump()["option_probabilities"] == probabilities
