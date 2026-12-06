"""Private study receipts distinguish requested aliases from reported models."""
import json

import httpx
import pytest

from backend.tests.test_study_runner import funded_study, mock_registry
from experiments.journal import Journal
from experiments.study_runner import FundedStudyRunner


def identity_registry(configuration, identities, *, reject_first=False):
    registry, sent = mock_registry(configuration)
    for provider, adapter in registry.items():
        original = adapter.transport
        counter = iter(identities)
        reject = iter([reject_first] + [False] * len(identities))

        def send(request, *, provider=provider, original=original, counter=counter, reject=reject):
            response = original.handle_request(request)
            body = json.loads(response.content)
            identity = next(counter)
            if identity is not None:
                body["modelVersion" if provider == "google" else "model"] = identity
            body["responseId" if provider == "google" else "id"] = f"response-{provider}"
            if next(reject) and provider == "openai":
                body["output"][0]["content"][0]["text"] = '{"invalid": true}'
            return httpx.Response(200, headers=response.headers, json=body)

        adapter.transport = httpx.MockTransport(send)
    return registry, sent


@pytest.mark.parametrize(
    ("identities", "expected"),
    [(["snapshot-one"] * 3, "verified"),
     (["snapshot-one", "snapshot-two", "snapshot-two"], "model_drift"),
     (["snapshot-one", None, "snapshot-one"], "unverified")],
)
def test_study_model_receipts_and_comparison_status_survive_restart(funded_study, identities, expected):
    _, (approval, manifest, configuration) = funded_study
    registry, sent = identity_registry(configuration, identities)
    with Journal(approval.journal_directory, mode="explicit_live_study") as journal:
        runner = FundedStudyRunner(journal, approval, manifest, configuration,
                                  provider_registry=registry, sleeper=lambda _: None)
        trial = next(trial for trial in runner.plan if trial.workflow == "single_provider")
        outcome = runner.execute_trial(trial)
        assert outcome["status"] == "completed"
        assert len(sent) == 3
        assert outcome["model_comparability"]["status"] == expected
        assert "snapshot-one" not in outcome["public_text"]
        requested = configuration.models["openai"]
        receipts = [json.loads(path.read_text()) for path in sorted(runner._trial_directory(trial).glob("*.response.json"))]
        assert len(receipts) == 3
        assert all(row["requested_model"] == requested for row in receipts)
        assert sorted(row["reported_model"] or "" for row in receipts) == sorted(value or "" for value in identities)
        assert all(row["provider_request_id"] == "synthetic-openai-request" for row in receipts)
        assert all(row["provider_response_id"] == "response-openai" for row in receipts)
        assert all(row["reasoning_tokens"] is None for row in receipts)
        state = runner.ledger._state()
        settlements = [attempt["settlement"]["metadata"] for attempt in state["attempts"].values()]
        assert all(row["requested_model"] == requested for row in settlements)
        assert all("reported_model" in row for row in settlements)
        assert all("requested_model" in row and "reported_model" in row for row in outcome["stage_records"])
        saved_bytes = (runner._trial_directory(trial) / "outcome.json").read_bytes()
    with Journal(approval.journal_directory, mode="explicit_live_study") as journal:
        restarted = FundedStudyRunner(journal, approval, manifest, configuration,
                                     provider_registry=registry, sleeper=lambda _: None)
        assert restarted.execute_trial(trial) == outcome
        assert len(sent) == 3
        assert (restarted._trial_directory(trial) / "outcome.json").read_bytes() == saved_bytes


def test_failed_study_response_is_included_in_identity_drift_annotation(funded_study):
    _, (approval, manifest, configuration) = funded_study
    registry, sent = identity_registry(configuration, ["rejected-snapshot"] + ["accepted-snapshot"] * 3,
                                       reject_first=True)
    with Journal(approval.journal_directory, mode="explicit_live_study") as journal:
        runner = FundedStudyRunner(journal, approval, manifest, configuration,
                                  provider_registry=registry, sleeper=lambda _: None)
        trial = next(trial for trial in runner.plan if trial.workflow == "single_provider")
        outcome = runner.execute_trial(trial)
        assert outcome["status"] == "completed" and len(sent) == 4
        assert outcome["model_comparability"]["status"] == "model_drift"
        receipts = [json.loads(path.read_text()) for path in runner._trial_directory(trial).glob("*.response.json")]
        rejected = next(row for row in receipts if row.get("error_code") == "schema_invalid")
        assert rejected["reported_model"] == "rejected-snapshot"
        assert rejected["requested_model"] == configuration.models["openai"]
        failures = [failure for row in outcome["stage_records"] for failure in row["failures"]]
        assert len(failures) == 1 and failures[0]["reported_model"] == "rejected-snapshot"
        assert "rejected-snapshot" not in outcome["public_text"]


def test_private_batch_measurements_annotate_drift_between_stable_trials(funded_study):
    _, (approval, manifest, configuration) = funded_study
    registry, sent = identity_registry(configuration, ["first-snapshot"] * 3 + ["later-snapshot"] * 3)
    with Journal(approval.journal_directory, mode="explicit_live_study") as journal:
        runner = FundedStudyRunner(journal, approval, manifest, configuration,
                                  provider_registry=registry, sleeper=lambda _: None)
        # Exercise a bounded subset of two genuinely preregistered trials.
        runner.plan = [trial for trial in runner.plan if trial.workflow == "single_provider" and trial.primary][:2]
        summary = runner.run()
        assert len(sent) == 6 and summary["retained_outputs"] == 2
        assert summary["model_comparability"]["status"] == "model_drift"
        measurements = json.loads(next(runner.artifacts.rglob("private_trial_measurements.json")).read_text())
        assert len(measurements) == 2
        assert all(row["model_comparability"]["status"] == "verified" for row in measurements)
        assert all(row["study_model_comparability"]["status"] == "model_drift" for row in measurements)
        packets = next(runner.artifacts.rglob("reviewer_packets.json")).read_text()
        assert "first-snapshot" not in packets and "later-snapshot" not in packets
