import subprocess

from hypothesis import given, strategies as st
import pytest

from backend.tests.audit_register import AuditBehaviorFailure, ROOT
from backend.tests import test_audit_tooling_behavior as tooling
from backend.tests.workflow_events import (
    ORDINARY_EVENTS, gate_events, load_workflow, ordinary_command_events, ordinary_triggers,
)


def workflow(gate=True, *, step_gate=True):
    return {
        "on": {"push": None, "pull_request": None, "schedule": [{"cron": "17 10 * * *"}]},
        "jobs": {
            "offline": {"steps": [{"run": "pnpm verify --output offline.json"}]},
            "services": {"if": gate, "steps": [{"if": step_gate, "run": "pnpm audit:full"}]},
        },
    }


@pytest.mark.parametrize("trigger", [
    "on: [push, pull_request]",
    "on: ['push', \"pull_request\"] # same events",
    "on:\n  - push\n  - pull_request",
    "on: {push: null, pull_request: {}}",
    "'on': {push: {}, pull_request: null, schedule: [{cron: '17 10 * * *'}]}",
    '"on":\n  push:\n  pull_request:\n  schedule:\n    - cron: "17 10 * * *"',
])
def test_trigger_spellings_preserve_ordinary_events(trigger):
    parsed = load_workflow(trigger + "\n", ROOT)
    assert ordinary_triggers(parsed) == ORDINARY_EVENTS


@pytest.mark.parametrize(("trigger", "expected"), [
    ("on: push", {"push"}),
    ("on: pull_request", {"pull_request"}),
    ("on: [schedule, workflow_dispatch]", set()),
    ("on: {schedule: [{cron: '17 10 * * *'}]}", set()),
])
def test_single_and_nonordinary_triggers(trigger, expected):
    assert ordinary_triggers(load_workflow(trigger, ROOT)) == expected


@pytest.mark.parametrize(("gate", "expected"), [
    (True, ORDINARY_EVENTS),
    (False, set()),
    ("true", ORDINARY_EVENTS),
    ("false", set()),
    ("github.event_name != 'schedule'", ORDINARY_EVENTS),
    ("${{ github.event_name != 'schedule' }}", ORDINARY_EVENTS),
    ("github.event_name == 'schedule'", set()),
    ("github.event_name == 'push'", {"push"}),
    ("github.event_name != 'push'", {"pull_request"}),
    ("github.event_name == 'PUSH'", {"push"}),
    ("!(github.event_name == 'schedule')", ORDINARY_EVENTS),
    ("!true || github.event_name == 'pull_request'", {"pull_request"}),
    ("true || false && false", ORDINARY_EVENTS),
    ("(true || false) && false", set()),
    ("github.event_name == 'push' || github.event_name == 'pull_request'", ORDINARY_EVENTS),
    ("github.event_name == 'push' && github.event_name == 'pull_request'", set()),
])
def test_gate_semantics(gate, expected):
    assert gate_events(gate) == expected


_LEAVES = st.sampled_from([
    ("true", ORDINARY_EVENTS), ("false", frozenset()),
    ("github.event_name == 'push'", frozenset({"push"})),
    ("github.event_name == 'pull_request'", frozenset({"pull_request"})),
    ("github.event_name == 'schedule'", frozenset()),
    ("github.event_name != 'schedule'", ORDINARY_EVENTS),
])
_EXPRESSIONS = st.recursive(
    _LEAVES,
    lambda child: st.one_of(
        child.map(lambda item: (f"!({item[0]})", ORDINARY_EVENTS - item[1])),
        st.tuples(child, child).map(lambda pair: (f"({pair[0][0]}) && ({pair[1][0]})", pair[0][1] & pair[1][1])),
        st.tuples(child, child).map(lambda pair: (f"({pair[0][0]}) || ({pair[1][0]})", pair[0][1] | pair[1][1])),
    ),
    max_leaves=12,
)


@given(_EXPRESSIONS, st.booleans())
def test_composed_gate_truth_sets(expression, wrapped):
    source, expected = expression
    gate = "${{ " + source + " }}" if wrapped else source
    assert ordinary_command_events(workflow(gate), "services", "pnpm audit:full") == expected


@pytest.mark.parametrize("gate", [True, "github.event_name != 'schedule'", "${{ true }}"])
def test_witness_keeps_finding_open_when_heavy_job_runs_on_both_events(monkeypatch, tmp_path, gate):
    target = tmp_path / ".github/workflows/verification.yml"
    target.parent.mkdir(parents=True)
    target.write_text("parsed separately")
    monkeypatch.setattr(tooling, "ROOT", tmp_path)
    monkeypatch.setattr(tooling, "load_workflow", lambda *_: workflow(gate))
    with pytest.raises(AuditBehaviorFailure, match="tooling-ci-contracts-5"):
        tooling.test_tooling_ci_contracts_5()


@pytest.mark.parametrize(("gate", "step_gate", "expected"), [
    ("github.event_name == 'schedule'", True, set()),
    (False, True, set()),
    (True, "github.event_name == 'schedule'", set()),
    (True, "github.event_name == 'push'", {"push"}),
])
def test_genuinely_gated_heavy_command(gate, step_gate, expected):
    assert ordinary_command_events(workflow(gate, step_gate=step_gate), "services", "pnpm audit:full") == expected


def test_absent_gate_and_multiple_heavy_steps():
    candidate = workflow()
    del candidate["jobs"]["services"]["if"]
    candidate["jobs"]["services"]["steps"] = [
        {"if": "github.event_name == 'push'", "run": "pnpm audit:full"},
        {"if": "github.event_name == 'pull_request'", "run": "pnpm audit:full"},
    ]
    assert ordinary_command_events(candidate, "services", "pnpm audit:full") == ORDINARY_EVENTS


@pytest.mark.parametrize("gate", [False, "github.event_name == 'schedule'"])
def test_witness_observes_genuine_heavy_job_gate(monkeypatch, tmp_path, gate):
    target = tmp_path / ".github/workflows/verification.yml"
    target.parent.mkdir(parents=True)
    target.write_text("parsed separately")
    monkeypatch.setattr(tooling, "ROOT", tmp_path)
    monkeypatch.setattr(tooling, "load_workflow", lambda *_: workflow(gate))
    tooling.test_tooling_ci_contracts_5()


def test_witness_does_not_mask_unsupported_gate(monkeypatch, tmp_path):
    target = tmp_path / ".github/workflows/verification.yml"
    target.parent.mkdir(parents=True)
    target.write_text("parsed separately")
    monkeypatch.setattr(tooling, "ROOT", tmp_path)
    monkeypatch.setattr(tooling, "load_workflow", lambda *_: workflow("unknown()"))
    with pytest.raises(ValueError):
        tooling.test_tooling_ci_contracts_5()


@pytest.mark.parametrize("gate", [
    None, 0, [], "", "github.ref == 'refs/heads/main'", "always()",
    "false && unknown()", "true || github.event.action == 'opened'",
    "github.event_name ==", "(true", "true false", "'push'", "true == 'true'",
])
def test_unsupported_gates_are_ordinary_failures(gate):
    with pytest.raises(ValueError):
        ordinary_command_events(workflow(gate), "services", "pnpm audit:full")


@pytest.mark.parametrize("triggers", [None, False, [], ["push", None], {"push": {"branches": ["main"]}}])
def test_unsupported_trigger_setup_is_an_ordinary_failure(triggers):
    candidate = workflow()
    candidate["on"] = triggers
    with pytest.raises(ValueError):
        ordinary_command_events(candidate, "services", "pnpm audit:full")


def test_unsupported_dependency_or_dead_step_gate_is_an_ordinary_failure():
    dependent = workflow()
    dependent["jobs"]["services"]["needs"] = "offline"
    with pytest.raises(ValueError, match="status model"):
        ordinary_command_events(dependent, "services", "pnpm audit:full")
    with pytest.raises(ValueError):
        ordinary_command_events(workflow(False, step_gate="unknown()"), "services", "pnpm audit:full")


def test_invalid_yaml_and_missing_tooling_are_ordinary_failures(monkeypatch):
    with pytest.raises(subprocess.CalledProcessError):
        load_workflow("on: [push\n", ROOT)
    with pytest.raises(ValueError):
        load_workflow("- push\n- pull_request", ROOT)
    def missing(*_args, **_kwargs):
        raise FileNotFoundError("node")
    monkeypatch.setattr(subprocess, "run", missing)
    with pytest.raises(FileNotFoundError):
        load_workflow("on: push", ROOT)
