from dataclasses import replace
from datetime import timedelta
import json
from math import comb

import pytest

from backend.tests.audit_register import AuditBehaviorFailure
from backend.tests.test_evaluation import study
from backend.tests.test_runner import Clock, authorize, ready
from backend.tests.test_visual_evaluation import manifest as visual_manifest, output as visual_output
from experiments.evaluation import ManualGrade, TrialOutput, build_blinded_packets, build_trial_plan, load_dataset, summarize_workflow
from experiments.journal import Journal, JournalError
from experiments.paired import compare_workflows, exact_paired_pvalue
from experiments.runner import PolicyError
from experiments.visual_evaluation import build_plan, review_packet, summarize as summarize_visual


def _comparison(*, omit_baseline=False, candidate_losses=()):
    baseline = "single_provider"
    candidate = "bounded_debate"
    dataset = load_dataset()
    outputs = [
        TrialOutput(trial.trial_id, "output-" + trial.trial_id, "Same synthetic candidate quality.",
                    "failed" if trial.workflow == candidate and trial.task_id in candidate_losses else "completed",
                    "synthetic-config")
        for trial in build_trial_plan(dataset)
        if trial.primary and trial.workflow in {baseline, candidate}
    ]
    packets, mapping = build_blinded_packets(dataset, outputs, seed="synthetic-plan")
    grades = []
    for packet in packets:
        token = packet["packet_token"]
        identity = mapping["identities"][token]
        if omit_baseline and identity["workflow"] == baseline:
            continue
        for reviewer in range(2 if packet["task_id"] in dataset["double_review_task_ids"] else 1):
            grades.append(ManualGrade(
                grade_id=f"{token}-{reviewer}", packet_token=token, task_id=packet["task_id"],
                task_version=packet["task_version"], output_hash=packet["output"]["hash"],
                reviewer_id=f"reviewer-{reviewer}", timestamp="2026-11-16T10:00:00+00:00",
                hard_constraint_findings=("Inspected synthetic requirement.",),
                passage_support_findings=("Inspected synthetic source.",), usefulness=4,
                next_action_judgment="The result provides a next action.",
            ))
    return compare_workflows(dataset, outputs, grades, mapping, seed="synthetic-preregistered-comparison", resamples=1500)

@pytest.mark.xfail(strict=True, raises=AuditBehaviorFailure, reason="experiments-evaluation-stats-1")
def test_experiments_evaluation_stats_1():
    dataset = load_dataset()
    tasks = {trial.task_id for trial in build_trial_plan(dataset) if trial.primary and trial.workflow == "bounded_debate"}
    n = len(tasks)
    assert n == len(dataset["tasks"])
    a, b = 0.25, 0.05
    power = sum(
        comb(n, wins) * comb(n - wins, losses) * a ** wins * b ** losses * (1 - a - b) ** (n - wins - losses)
        for wins in range(n + 1)
        for losses in range(n - wins + 1)
        if wins > losses and exact_paired_pvalue(wins, losses) < 0.05
    )
    if n == 16 and power < 0.2:
        raise AuditBehaviorFailure("experiments-evaluation-stats-1", "The planned primary sample has little power to detect the stated quality improvement")
    assert power >= 0.8


@pytest.mark.xfail(strict=True, raises=AuditBehaviorFailure, reason="experiments-evaluation-stats-2")
def test_experiments_evaluation_stats_2():
    complete = _comparison()
    assert complete["exact_mcnemar_pvalue"] == 1 and complete["candidate_wins"] == 0
    incomplete = _comparison(omit_baseline=True)
    assert not incomplete["arms"]["single_provider"]["primary_review_complete"]
    assert incomplete["arms"]["bounded_debate"]["primary_review_complete"]
    significance = incomplete["exact_mcnemar_pvalue"]
    if significance is not None and significance < 0.05 and incomplete["candidate_wins"] == incomplete["primary_denominator"]:
        raise AuditBehaviorFailure("experiments-evaluation-stats-2", "Missing reviews create a significant win between otherwise identical arms")
    assert significance is None or significance >= 0.05


@pytest.mark.xfail(strict=True, raises=AuditBehaviorFailure, reason="experiments-evaluation-stats-3")
def test_experiments_evaluation_stats_3():
    result = _comparison(candidate_losses=("BUD-01", "BUD-02", "BUD-03", "DDL-01"))
    assert (result["candidate_wins"], result["baseline_wins"]) == (0, 4)
    assert result["exact_mcnemar_pvalue"] == 0.125
    interval = result["usefulness_rate_difference"]["interval"]
    if interval["confidence"] == 0.95 and interval["upper"] < 0:
        raise AuditBehaviorFailure("experiments-evaluation-stats-3", "The reported 95% interval excludes zero where the exact test is inconclusive")
    assert interval["lower"] <= 0 <= interval["upper"]


def _public_text(text):
    dataset = load_dataset()
    trial = build_trial_plan(dataset)[0]
    packet, = build_blinded_packets(dataset, [
        TrialOutput(trial.trial_id, "synthetic-output", text, "completed", "synthetic-config"),
    ], seed="synthetic-review-plan")[0]
    return packet["output"]["text"]


@pytest.mark.xfail(strict=True, raises=AuditBehaviorFailure, reason="experiments-evaluation-stats-4")
def test_experiments_evaluation_stats_4():
    answer = "As GPT-4o I recommend the second option. Another reviewer from Anthropic agrees."
    public = _public_text(answer)
    assert "Anthropic" not in public and "recommend the second option" in public
    if "GPT-4o" in public:
        raise AuditBehaviorFailure("experiments-evaluation-stats-4", "A blinded manual review packet retains a model family and version")


@pytest.mark.xfail(strict=True, raises=AuditBehaviorFailure, reason="deliberation-science-7")
def test_deliberation_science_7():
    answer = "After the critique round, the revised proposals converged. Option B fits the written requirement."
    public = _public_text(answer)
    assert "Option B fits the written requirement." in public
    if "critique round" in public and "revised proposals" in public:
        raise AuditBehaviorFailure("deliberation-science-7", "Reviewer text identifies the protocol arm through its stages")
    assert "critique round" not in public


@pytest.mark.xfail(strict=True, raises=AuditBehaviorFailure, reason="experiments-evaluation-stats-5")
def test_experiments_evaluation_stats_5():
    dataset, outputs, grades, mapping = study()
    pair = [grade for grade in grades if grade.task_id == "BUD-01" and mapping["identities"][grade.packet_token]["primary"]]
    assert len(pair) == 2
    conflicting = [replace(grade, usefulness=2) if grade == pair[1] else grade for grade in grades]
    adjudication = replace(
        pair[0], grade_id="synthetic-adjudication", adjudication_of=tuple(grade.grade_id for grade in pair),
        adjudication_reason="A synthetic reviewer repeated their prior judgment.", timestamp="2026-11-16T10:00:00+00:00",
    )
    workflow = "independent_review"
    before = summarize_workflow(dataset, workflow, outputs, conflicting, mapping)
    assert pair[0].task_id not in before["useful_task_ids"]
    try:
        after = summarize_workflow(dataset, workflow, outputs, conflicting + [adjudication], mapping)
    except ValueError as error:
        assert "independent" in str(error).lower() or "reviewer" in str(error).lower()
        return
    if pair[0].task_id in after["useful_task_ids"]:
        raise AuditBehaviorFailure("experiments-evaluation-stats-5", "An original reviewer can adjudicate their own dispute and improve the arm's score")
    assert after["useful_task_ids"] == before["useful_task_ids"]


@pytest.mark.xfail(strict=True, raises=AuditBehaviorFailure, reason="experiments-evaluation-stats-7")
def test_experiments_evaluation_stats_7(tmp_path, monkeypatch):
    from experiments import journal as journal_module

    location = tmp_path / "journal"
    real_replace = journal_module.os.replace

    def interrupt_head_update(source, destination):
        if str(destination).endswith("/head.json"):
            raise OSError("Synthetic stop during durable head publication")
        return real_replace(source, destination)

    with Journal(location) as journal:
        journal.append({"synthetic": "retained"})
        with monkeypatch.context() as patch:
            patch.setattr(journal_module.os, "replace", interrupt_head_update)
            with pytest.raises(OSError, match="Synthetic stop"):
                journal.append({"synthetic": "ready before interrupted acknowledgment"})

    try:
        with Journal(location) as reopened:
            assert reopened.events[0] == {"synthetic": "retained"}
    except JournalError as error:
        if "journal/head mismatch" in str(error):
            raise AuditBehaviorFailure("experiments-evaluation-stats-7", "A valid prefix cannot be reopened after a single interrupted head write") from error
        raise


@pytest.mark.xfail(strict=True, raises=AuditBehaviorFailure, reason="experiments-evaluation-stats-9")
def test_experiments_evaluation_stats_9():
    dataset = load_dataset()
    alternatives = [trial for trial in build_trial_plan(dataset) if trial.task_id == dataset["repeated_task_ids"][0]
                    and trial.workflow == "independent_review"]
    options = [option["option_id"] for option in next(task for task in dataset["tasks"] if task["task_id"] == alternatives[0].task_id)["options"]]
    assert len(alternatives) == 3 and len(options) >= 2
    outputs = [TrialOutput(trial.trial_id, f"output-{index}", json.dumps({"recommendation": options[index % 2]}),
                           "completed", "same-config") for index, trial in enumerate(alternatives)]
    _, mapping = build_blinded_packets(dataset, outputs, seed="synthetic-repeat-analysis")
    summary = summarize_workflow(dataset, "independent_review", outputs, [], mapping)
    assert summary["repeat_outputs_retained"] == 2
    if "repeat_recommendation_stability" not in summary:
        raise AuditBehaviorFailure("experiments-evaluation-stats-9", "Alternating recommended options remain indistinguishable from a stable repeat series")
    assert summary["repeat_recommendation_stability"] < 1


def _visual_case(brief_id="b0"):
    data = visual_manifest()
    trial = next(trial for trial in build_plan(data) if trial["arm"] == "one_critic_revision"
                 and trial["primary"] and trial["brief_id"] == brief_id)
    return data, trial


@pytest.mark.xfail(strict=True, raises=AuditBehaviorFailure, reason="experiments-runner-visual-eval-1")
def test_experiments_runner_visual_eval_1():
    data, trial = _visual_case()
    before, after = "a" * 64, "b" * 64
    packet = review_packet(data, trial, before, after)
    assert trial["trial_id"] not in packet
    if packet.get("initial_candidate_hash") == before and packet.get("final_candidate_hash") == after:
        raise AuditBehaviorFailure("experiments-runner-visual-eval-1", "The blind packet identifies which image was revised")
    assert before in str(packet) and after in str(packet)


@pytest.mark.xfail(strict=True, raises=AuditBehaviorFailure, reason="experiments-runner-visual-eval-2")
def test_experiments_runner_visual_eval_2():
    data, trial = _visual_case()
    loss = summarize_visual(data, [visual_output(trial, preference="initial")])
    tie = summarize_visual(data, [visual_output(trial, preference="equal")])
    assert loss["observed_trials"] == tie["observed_trials"] == 1
    if loss == tie:
        raise AuditBehaviorFailure("experiments-runner-visual-eval-2", "A preference for the original yields the same summary as a tie")
    assert loss["arms"] != tie["arms"]


@pytest.mark.xfail(strict=True, raises=AuditBehaviorFailure, reason="experiments-runner-visual-eval-3")
def test_experiments_runner_visual_eval_3(tmp_path):
    clock = Clock()
    with Journal(tmp_path / "journal") as journal:
        runner = ready(journal, clock=clock)
        clock.now += timedelta(seconds=5)
        authorize(runner, "answered", "synthesis", finish_role="synthesis")
        clock.now -= timedelta(milliseconds=300)
        try:
            runner.settle("answered", reported_usd="0.02", trusted_final=True, outcome="succeeded")
        except PolicyError as error:
            if str(error).startswith("clock_regression:"):
                clock.now += timedelta(seconds=1)
                assert runner.summary()["unsettled_attempt_ids"] == ["answered"]
                raise AuditBehaviorFailure("experiments-runner-visual-eval-3", "Clock regression refuses an already-authorized result's settlement") from error
            raise
        assert not runner.summary()["unsettled_attempt_ids"]


@pytest.mark.xfail(strict=True, raises=AuditBehaviorFailure, reason="experiments-runner-visual-eval-4")
def test_experiments_runner_visual_eval_4():
    data, trial = _visual_case("b6")
    record = visual_output(trial)
    record["original_grades"][1].update(hard_regression=True, preference="initial")
    adverse = summarize_visual(data, [record])
    assert adverse["original_hard_regression_trial_ids"] == [trial["trial_id"]]
    incomplete_record = {**record, "original_grades": record["original_grades"][:1]}
    incomplete = summarize_visual(data, [incomplete_record])
    arm = incomplete["arms"][trial["arm"]]
    if trial["brief_id"] in arm["human_prefers_final_primary"]:
        raise AuditBehaviorFailure("experiments-runner-visual-eval-4", "Removing one collected grade turns the adverse trial into a preference credit")
    assert trial["trial_id"] in incomplete["incompletely_reviewed_trial_ids"]


@pytest.mark.xfail(strict=True, raises=AuditBehaviorFailure, reason="experiments-runner-visual-eval-5")
def test_experiments_runner_visual_eval_5():
    data, trial = _visual_case()
    record = visual_output(trial)
    record["usage"]["inference_calls"] = data["per_trial_limits"]["inference_calls"] + 1
    result = summarize_visual(data, [record])
    assert result["per_trial_limit_violations"] == [trial["trial_id"]]
    if trial["brief_id"] in result["arms"][trial["arm"]]["human_prefers_final_primary"]:
        raise AuditBehaviorFailure("experiments-runner-visual-eval-5", "An over-limit revision contributes a preference credit")
    assert result["observed_trials"] == 1


@pytest.mark.xfail(strict=True, raises=AuditBehaviorFailure, reason="experiments-runner-visual-eval-6")
def test_experiments_runner_visual_eval_6():
    data = visual_manifest()
    plan = [trial for trial in build_plan(data) if trial["matched_group_id"] == "b0.r0"]
    assert {trial["arm"] for trial in plan} == {"generation_only", "one_critic_revision", "multi_critic_revision"}
    result = summarize_visual(data, [visual_output(trial) for trial in plan])
    pairs = result["paired_additional_cost_and_active_time"]
    assert len(pairs) >= 2
    if all(pair.get("baseline_arm", "generation_only") == "generation_only" for pair in pairs):
        raise AuditBehaviorFailure("experiments-runner-visual-eval-6", "The readout never pairs the one-critic arm with the multi-critic arm")
    assert any(pair["baseline_arm"] == "one_critic_revision" and pair["arm"] == "multi_critic_revision" for pair in pairs)


@pytest.mark.xfail(strict=True, raises=AuditBehaviorFailure, reason="experiments-runner-visual-eval-7")
def test_experiments_runner_visual_eval_7(tmp_path, monkeypatch, capsys):
    from experiments import runner as runner_module

    location = tmp_path / "journal"
    argv = ["--journal-dir", str(location), "--batch-id", "synthetic-interrupted", "--simulate"]
    original = runner_module.SimulatedAdapter.generate
    def interrupt(adapter, payload):
        if adapter.call_count == 3:
            raise KeyboardInterrupt
        return original(adapter, payload)

    with monkeypatch.context() as patch:
        patch.setattr(runner_module.SimulatedAdapter, "generate", interrupt)
        with pytest.raises(KeyboardInterrupt):
            runner_module.main(argv)

    exit_code = runner_module.main(argv)
    log = capsys.readouterr()
    if exit_code == 0:
        summary = json.loads(log.out)
        if summary["replayed_without_execution"] and summary["unsettled_attempt_ids"]:
            raise AuditBehaviorFailure("experiments-runner-visual-eval-7", "Interrupted work is replayed with success while an authorization stays unsettled")
    assert exit_code != 0 or not json.loads(log.out)["unsettled_attempt_ids"]


@pytest.mark.xfail(strict=True, raises=AuditBehaviorFailure, reason="experiments-runner-visual-eval-9")
def test_experiments_runner_visual_eval_9(tmp_path, monkeypatch, capsys):
    from experiments.runner import main
    from round_robin.providers.simulated import SimulatedProvider

    stages = []
    original = SimulatedProvider.generate
    def capture(provider, request):
        stages.append(request.stage)
        return original(provider, request)

    monkeypatch.setattr(SimulatedProvider, "generate", capture)
    exit_code = main(["--journal-dir", str(tmp_path / "journal"), "--batch-id", "synthetic-path", "--simulate"])
    assert exit_code == 0
    summary = json.loads(capsys.readouterr().out)
    assert summary["authorized_simulated_attempts"] > 0
    if not stages:
        raise AuditBehaviorFailure("experiments-runner-visual-eval-9", "The evaluation smoke command completes without using the product's model stages")
    assert {"proposal", "synthesis", "audit"} <= set(stages)
