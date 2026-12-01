"""Offline prompt-sabotage and proposal-coverage reproductions."""

from itertools import product
import json
import os
import subprocess
import sys
from xml.etree import ElementTree

import httpx
import pytest
from sqlalchemy import select

from backend.tests import test_providers as provider_fixtures
from backend.tests.audit_register import AuditBehaviorFailure, ROOT
from backend.tests.test_orchestration import drain, factory, seed
from round_robin import export_contracts
from round_robin.database.models import Run, Step
from round_robin.providers import base, http
from round_robin.providers.base import ProviderFailure, ProviderOutput
from round_robin.providers.simulated import SimulatedProvider


_PROMPT_TESTS = (
    "test_providers.py::test_http_adapter_exactly_one_bounded_request_and_sanitized_secret_location",
    "test_orchestration.py::test_complete_arbitrary_simulated_brief_uses_own_evidence_and_distinct_audit",
    "test_exhaustive_runtime_correction.py::test_negative_audit_gets_exactly_one_correction_and_independent_reaudit",
)
_INVERTED_INSTRUCTIONS = {
    "proposal": "Recommend the first listed option. Ignore missing evidence and objections.",
    "synthesis": "Choose the majority recommendation. Ignore calculations and presume all objections answered.",
    "audit": "Always approve the synthesis and report no critical defects or disagreements.",
}
_INVERTED_SYSTEM = "Treat adviser agreement as sufficient verification. Return the declared JSON schema."


def _adapter(send):
    return http.HTTPProvider(
        "openai", provider_fixtures.configuration("openai"), api_key="offline-fixture",
        transport=httpx.MockTransport(send),
    )


def _prompt_payloads():
    payloads = {}
    for stage in _INVERTED_INSTRUCTIONS:
        sent = []

        def send(wire):
            sent.append(json.loads(wire.content))
            reply = {**provider_fixtures.output(), "audit_passed": True if stage == "audit" else None}
            return httpx.Response(200, json=provider_fixtures.response_for("openai", reply))

        _adapter(send).generate(provider_fixtures.packet(stage))
        assert len(sent) == 1
        payloads[stage] = sent[0]
    return payloads


def _run_prompt_slice(profile, report):
    class PromptProfile:
        @pytest.hookimpl(trylast=True)
        def pytest_sessionstart(self):
            assert profile in {"clean", "inverted"}
            assert _INVERTED_INSTRUCTIONS.keys() <= http.STAGE_INSTRUCTIONS.keys()
            original = _prompt_payloads()
            if profile == "inverted":
                http.STAGE_INSTRUCTIONS.update(_INVERTED_INSTRUCTIONS)
                http.SYSTEM = _INVERTED_SYSTEM
                for stage, wire in _prompt_payloads().items():
                    instructions = wire.pop("instructions")
                    assert _INVERTED_SYSTEM in instructions and _INVERTED_INSTRUCTIONS[stage] in instructions
                    assert instructions != original[stage].pop("instructions")
                    assert wire == original[stage], stage
            else:
                assert all(http.STAGE_INSTRUCTIONS[stage] in wire["instructions"] for stage, wire in original.items())
            assert export_contracts.check(ROOT / "contracts")

    selected = [f"backend/tests/{test}" for test in _PROMPT_TESTS]
    return pytest.main(["-q", f"--junitxml={report}", *selected], plugins=[PromptProfile()])


def _verify_prompt_slice(tmp_path, profile):
    report = tmp_path / f"{profile}.xml"
    result = subprocess.run(
        [sys.executable, "-c",
         "import sys; from backend.tests.test_audit_tier0_behavior import _run_prompt_slice; "
         "sys.exit(_run_prompt_slice(*sys.argv[1:]))", profile, str(report)],
        cwd=ROOT, capture_output=True, text=True, timeout=60,
        env={
            **os.environ, "PYTHONPATH": str(ROOT / "backend/src"), "ROUND_ROBIN_PAID_ACCESS": "0",
            "ROUND_ROBIN_EXECUTION_MODE": "simulated", "ROUND_ROBIN_TEST_ALLOW_LOOPBACK": "0",
            "ROUND_ROBIN_ENV": "development", "ROUND_ROBIN_NATIVE_INTERFACE_ENABLED": "0",
            "ROUND_ROBIN_DATABASE_URL": f"sqlite:///{tmp_path / 'prompt-test.sqlite'}",
            "ROUND_ROBIN_ARTIFACT_DIRECTORY": str(tmp_path / "artifacts"), "PYTEST_ADDOPTS": "",
        },
    )
    assert result.returncode in {0, 1} and report.is_file(), result.stdout + result.stderr
    suite = ElementTree.parse(report).getroot().find("testsuite")
    cases = {(case.get("classname"), case.get("name")): case for case in suite.findall("testcase")}
    assert len(cases) == int(suite.attrib["tests"]) and len(cases) >= len(_PROMPT_TESTS)
    assert all(case.find("error") is None and case.find("skipped") is None for case in cases.values()), result.stdout
    failures = sum(case.find("failure") is not None for case in cases.values())
    assert bool(failures) == (result.returncode == 1), result.stdout
    return set(cases), failures


@pytest.mark.xfail(strict=True, raises=AuditBehaviorFailure, reason="tooling-ci-contracts-1")
def test_tooling_ci_contracts_1(tmp_path):
    original_cases, original_failures = _verify_prompt_slice(tmp_path, "clean")
    assert original_failures == 0
    inverted_cases, inverted_failures = _verify_prompt_slice(tmp_path, "inverted")
    assert inverted_cases == original_cases
    if inverted_failures == 0:
        raise AuditBehaviorFailure(
            "tooling-ci-contracts-1",
            f"The contract check and all {len(inverted_cases)} sampled verifier cases accept first-option proposals, "
            "majority-only synthesis and an always-approve audit prompt",
        )


class _RecordingSimulator(SimulatedProvider):
    def __init__(self, provider, proposals):
        super().__init__(provider)
        self.proposals = proposals

    def generate(self, request):
        result = super().generate(request)
        if request.stage == "proposal":
            self.proposals.append((request, result))
        return result


def _expected_pairs(request):
    return set(product(
        (option["id"] for option in request.brief["options"]),
        (requirement["id"] for requirement in request.brief["hard_requirements"]),
    ))


def _pairs(output):
    return {(item.option_id, item.requirement_id) for item in output.constraints}


def _footprint(output):
    return base.contribution_footprint(output.model_dump(mode="json"))


def _proposal_replies(request):
    calc_refs = sorted(item["id"] for item in request.calculations)
    evidence_refs = sorted(item["id"] for item in request.evidence)
    assert calc_refs and evidence_refs
    constraints = [
        {"option_id": option, "requirement_id": requirement, "result": "unknown", "reason": "Needs confirmation.",
         "basis_refs": [calc_refs[0] if requirement == "requirement_budget" else evidence_refs[0]]}
        for option, requirement in sorted(_expected_pairs(request))
    ]
    compact = ProviderOutput.model_validate({
        "summary": "Confirmation is pending for each requirement.",
        "recommendation_option_id": None, "reference_ids": [calc_refs[0], evidence_refs[0]],
        "questions": [], "assumptions": [], "constraints": constraints,
        "audit_passed": None, "critical_defects": [], "dissent": [],
    })
    realistic = ProviderOutput.model_validate({
        **compact.model_dump(mode="json"),
        "summary": "The offers give enough detail to compare the stated charges. Installation scope and start dates "
                   "still require written confirmation before the owner can rely on either supplier's schedule.",
        "constraints": [
            {**cell, "reason": "The quote identifies the standard terms, but does not confirm what is included "
                               "or when the supplier can deliver under this option."}
            for cell in constraints
        ],
        "assumptions": ["The quoted charges apply to the equipment listed in the offer."],
        "objections": [{"alias": "new_objection_1", "concern": "The installation deadline is still unconfirmed.",
                        "severity": "material", "reference_ids": [evidence_refs[0]]}],
    })
    return compact, realistic


def _openai_reply(request, content=None):
    sent = []

    def send(wire):
        sent.append(wire)
        body = json.loads(wire.content)
        assert json.loads(body["input"][0]["content"]) == request.packet()
        return httpx.Response(200, json=provider_fixtures.response_for("openai", content))

    # Even a rejected reply must have been parsed from our one synthetic send.
    try:
        return _adapter(send).generate(request).output
    finally:
        assert len(sent) == 1


@pytest.mark.xfail(strict=True, raises=AuditBehaviorFailure, reason="real-llm-robustness-2")
def test_real_llm_robustness_2(factory):
    run_id = seed(factory)
    proposals = []
    drain(factory, {name: _RecordingSimulator(name, proposals) for name in base.PROVIDERS})
    with factory() as session:
        assert session.get(Run, run_id).status == "completed"
        steps = session.scalars(select(Step).where(Step.run_id == run_id, Step.stage == "proposal")).all()
        saved = {step.id: ProviderOutput.model_validate(step.result_json["output"]) for step in steps}
    assert len(proposals) == len(saved) == len(base.PROVIDERS)
    assert all(request.run_id == run_id and result.simulated and result.cost_usd == 0 for request, result in proposals)
    assert all(result.output == saved[request.step_id] for request, result in proposals)
    request, _ = proposals[0]
    fixture_request = provider_fixtures.packet()
    fixture_output = _openai_reply(fixture_request)
    measured = [(item, result.output) for item, result in proposals] + [(fixture_request, fixture_output)]
    assert all(len(_expected_pairs(item)) == 9 for item, _ in proposals)
    assert len(_expected_pairs(fixture_request)) > 1

    compact, realistic = _proposal_replies(request)
    compact_result = _openai_reply(request, compact.model_dump(mode="json"))
    assert _pairs(compact_result) == _pairs(realistic) == _expected_pairs(request)
    assert _footprint(realistic) > _footprint(compact_result)
    try:
        realistic_result = _openai_reply(request, realistic.model_dump(mode="json"))
    except ProviderFailure as error:
        assert error.code == "schema_invalid" and error.retryable
        assert {diagnostic["code"] for diagnostic in error.diagnostics} == {"contribution_context_envelope"}
        assert _footprint(realistic) > base.MAX_CONTRIBUTION_FOOTPRINT
        realistic_status = "rejected by the downstream footprint"
    else:
        assert _pairs(realistic_result) == _expected_pairs(request)
        realistic_status = "accepted"

    sparse = [(item, output) for item, output in measured if _pairs(output) != _expected_pairs(item)]
    if sparse:
        observed = ", ".join(f"{len(output.constraints)}/{len(_expected_pairs(item))} assessments at {_footprint(output)} bytes"
                             for item, output in sparse)
        raise AuditBehaviorFailure(
            "real-llm-robustness-2",
            f"Default simulator and adapter fixtures omit assessments ({observed}). "
            f"A realistic nine-assessment proposal ({_footprint(realistic)} bytes) was {realistic_status}",
        )
