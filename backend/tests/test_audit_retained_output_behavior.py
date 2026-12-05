from io import BytesIO
import json
import os
import subprocess
import sys

from pypdf import PdfReader
import pytest

from backend.tests.audit_register import AuditBehaviorFailure, ROOT
from backend.tests.test_decisive_report import offers, component, publish
from backend.tests.test_api import application, client
from backend.tests.test_evaluation import study
from backend.tests.test_runner import Clock, authorize, ready
from experiments.journal import Journal
from experiments.paired import compare_workflows
from round_robin.fixtures import sample_bundle
from round_robin.reports.exports import report_markdown, report_pdf


@pytest.mark.xfail(strict=True, raises=AuditBehaviorFailure, reason="calculation-readiness-10")
def test_calculation_readiness_10():
    code = """
import json
from backend.tests.test_audit_calculation_behavior import _compared_brief, _publish
brief = _compared_brief()
verdicts = {option["id"]: "pass" for option in brief["options"]}
report = _publish(brief, synthesis=verdicts, audit=verdicts, owner_verdicts=verdicts)
print(json.dumps(report["assessment"]["proposal_providers"]))
"""
    orders = []
    for seed in ("1", "2", "3"):
        child = subprocess.run([sys.executable, "-c", code], cwd=ROOT, text=True, capture_output=True, timeout=20,
                               env={**os.environ, "PYTHONPATH": str(ROOT / "backend/src"), "PYTHONHASHSEED": seed})
        assert child.returncode == 0, child.stderr
        orders.append(json.loads(child.stdout))
    assert all(set(order) == set(orders[0]) for order in orders)
    if any(order != orders[0] for order in orders):
        raise AuditBehaviorFailure("calculation-readiness-10", "An identical report changes the provider list order across interpreter seeds")
    assert all(order == orders[0] for order in orders)


@pytest.mark.xfail(strict=True, raises=AuditBehaviorFailure, reason="exports-read-adapters-8")
def test_exports_read_adapters_8():
    report = sample_bundle().scenarios[0].report.model_dump(mode="json")
    original = "The package ~does not~ include installation."
    report["dissent"] = [original]
    markdown = report_markdown(report, title="Synthetic disclosure", sources=[])
    assert "Synthetic disclosure" in markdown and "include installation" in markdown
    if "~does not~" in markdown:
        raise AuditBehaviorFailure("exports-read-adapters-8", "A saved passage's tilde delimiters remain active in GFM export")
    assert "\\~does not\\~" in markdown or "&#126;does not&#126;" in markdown


@pytest.mark.xfail(strict=True, raises=AuditBehaviorFailure, reason="exports-read-adapters-9")
def test_exports_read_adapters_9():
    report = sample_bundle().scenarios[0].report.model_dump(mode="json")
    first = report_pdf(report, title="Synthetic immutable report", sources=[])
    second = report_pdf(report, title="Synthetic immutable report", sources=[])
    pages = lambda data: [page.extract_text() for page in PdfReader(BytesIO(data)).pages]
    assert pages(first) == pages(second)
    if first != second:
        raise AuditBehaviorFailure("exports-read-adapters-9", "Rendering one immutable saved report twice yields distinct PDF bytes")
    assert first == second


@pytest.mark.xfail(strict=True, raises=AuditBehaviorFailure, reason="exports-read-adapters-10")
def test_exports_read_adapters_10(application, client):
    report = publish(application, client, offers())
    assert report["simulated"]
    pdf = PdfReader(BytesIO(report_pdf(report, title="Synthetic simulated report", sources=[])))
    texts = [page.extract_text() for page in pdf.pages]
    assert len(texts) > 1 and "SIMULATED" in texts[0]
    if any("SIMULATED" not in page for page in texts[1:]):
        raise AuditBehaviorFailure("exports-read-adapters-10", "Later PDF pages do not disclose that the recommendations are simulated")
    assert all("SIMULATED" in page for page in texts)


@pytest.mark.xfail(strict=True, raises=AuditBehaviorFailure, reason="experiments-runner-visual-eval-11")
def test_experiments_runner_visual_eval_11(tmp_path):
    with Journal(tmp_path / "authority") as journal:
        runner = ready(journal, clock=Clock())
        authorize(runner, "unconfirmed")
        runner.settle("unconfirmed", reported_usd=None, trusted_final=False, outcome="unknown")
        before = runner.summary()
        runner.reconcile("unconfirmed", "first-local-adjustment", final_usd="0")
        after = runner.summary()
        if "unconfirmed" in before["unsettled_attempt_ids"] and "unconfirmed" not in after["unsettled_attempt_ids"]:
            raise AuditBehaviorFailure("experiments-runner-visual-eval-11", "A bare local adjustment releases unknown cost without independent billing evidence")
        assert after["unsettled_attempt_ids"] == before["unsettled_attempt_ids"]




@pytest.mark.xfail(strict=True, raises=AuditBehaviorFailure, reason="experiments-evaluation-stats-10")
def test_experiments_evaluation_stats_10():
    dataset, outputs, grades, mapping = study("independent_review")
    result = compare_workflows(dataset, outputs, grades, mapping, seed="synthetic-agreement", resamples=1000)
    assert result["baseline"] == "single_provider" and result["candidate"] == "bounded_debate"
    assert not result["arms"]["single_provider"]["primary_review_complete"]
    agreement = result["original_reviewer_agreement"]
    if agreement["paired_original_reviews"] > 0 and agreement["critical_defect_agreements"] == agreement["paired_original_reviews"]:
        raise AuditBehaviorFailure("experiments-evaluation-stats-10", "A comparison reports perfect reviewer agreement using only an unrelated arm")
    assert agreement["paired_original_reviews"] == 0


@pytest.mark.xfail(strict=True, raises=AuditBehaviorFailure, reason="exports-read-adapters-7")
def test_exports_read_adapters_7(application, client):
    from backend.tests.test_decisive_report import downloaded_text

    brief = offers()
    label = r"Amber \ North"
    brief["options"][0]["label"] = label
    report = publish(application, client, brief)
    assert report["recommendation"]["option_label"] == label
    markdown = report_markdown(report, title="Saved synthetic report", sources=[])
    assert r"Amber \\ North" in markdown
    extracted = downloaded_text(client, report, "markdown")
    if label not in extracted and "Amber  North" in extracted:
        raise AuditBehaviorFailure("exports-read-adapters-7", "The canonical export assertion helper erases a literal backslash from an actual saved recommendation")
    assert label in extracted
