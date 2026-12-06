"""Observe ordinary workflow events using locked YAML tooling and explicit gates.

The gate model covers event-name comparisons, booleans, !, &&, || and
parentheses. Filters, dependencies and other expression contexts need a model
before they can serve as evidence that the ordinary-event finding is fixed.
"""

import json
from pathlib import Path
import re
import subprocess


ORDINARY_EVENTS = frozenset({"push", "pull_request"})
_YAML_TO_JSON = """
const { createRequire } = require('node:module');
const { resolve } = require('node:path');
const { readFileSync } = require('node:fs');
const root = createRequire(resolve('package.json'));
const openapi = createRequire(root.resolve('openapi-typescript'));
const redocly = createRequire(openapi.resolve('@redocly/openapi-core'));
const yaml = redocly('js-yaml');
process.stdout.write(JSON.stringify(yaml.load(readFileSync(0, 'utf8'))));
"""
_TOKEN = re.compile(r"github\.event_name|true|false|'(?:[^']|'')*'|==|!=|&&|\|\||[!()]")


def load_workflow(source: str, root: Path) -> dict:
    # Missing tooling, malformed YAML and parser errors remain ordinary failures;
    # only the observed CI behavior may raise AuditBehaviorFailure in the witness.
    result = subprocess.run(
        ["node", "-e", _YAML_TO_JSON], input=source, cwd=root,
        text=True, capture_output=True, timeout=10, check=True,
    )
    workflow = json.loads(result.stdout)
    if not isinstance(workflow, dict):
        raise ValueError("Workflow must be a mapping")
    return workflow


def ordinary_triggers(workflow: dict) -> frozenset[str]:
    triggers = workflow["on"]
    if isinstance(triggers, str):
        events = [triggers]
    elif isinstance(triggers, list):
        events = triggers
    elif isinstance(triggers, dict):
        events = list(triggers)
        for event in ORDINARY_EVENTS & triggers.keys():
            if triggers[event] is not None and triggers[event] != {}:
                raise ValueError(f"Unsupported {event} trigger filters: {triggers[event]!r}")
    else:
        raise ValueError("Workflow on must be an event name, list or mapping")
    if not events or any(not isinstance(event, str) or not event for event in events):
        raise ValueError("Workflow event names must be nonempty strings")
    return ORDINARY_EVENTS.intersection(events)


def _boolean(value):
    if type(value) is not bool:
        raise ValueError("Gate boolean operators require boolean operands")
    return value


class _Gate:
    def __init__(self, expression: str, event: str):
        self.tokens, self.index, self.event = [], 0, event
        remaining = expression.strip()
        while remaining:
            match = _TOKEN.match(remaining)
            if match is None:
                raise ValueError(f"Unsupported workflow gate: {expression!r}")
            self.tokens.append(match[0])
            remaining = remaining[match.end():].lstrip()

    def take(self, token):
        if self.index < len(self.tokens) and self.tokens[self.index] == token:
            self.index += 1
            return True
        return False

    def disjunction(self):
        value = self.conjunction()
        while self.take("||"):
            right = self.conjunction()  # Parse both sides, including dead branches.
            value = _boolean(value) | _boolean(right)
        return value

    def conjunction(self):
        value = self.comparison()
        while self.take("&&"):
            right = self.comparison()
            value = _boolean(value) & _boolean(right)
        return value

    def comparison(self):
        value = self.unary()
        for operator in ("==", "!="):
            if self.take(operator):
                right = self.unary()
                if type(value) is not type(right):
                    raise ValueError("Mixed-type gate comparisons are unsupported")
                same = value.casefold() == right.casefold() if isinstance(value, str) else value == right
                return same if operator == "==" else not same
        return value

    def unary(self):
        if self.take("!"):
            return not _boolean(self.unary())
        if self.take("("):
            value = self.disjunction()
            if not self.take(")"):
                raise ValueError("Unclosed workflow gate parenthesis")
            return value
        if self.index >= len(self.tokens):
            raise ValueError("Incomplete workflow gate")
        token = self.tokens[self.index]
        self.index += 1
        if token == "github.event_name":
            return self.event
        if token in {"true", "false"}:
            return token == "true"
        if token.startswith("'"):
            return token[1:-1].replace("''", "'")
        raise ValueError(f"Unexpected workflow gate token: {token!r}")


def gate_events(gate=True) -> frozenset[str]:
    if type(gate) is bool:
        return ORDINARY_EVENTS if gate else frozenset()
    if not isinstance(gate, str):
        raise ValueError("Workflow gate must be a boolean or supported expression")
    expression = gate.strip()
    if expression.startswith("${{") and expression.endswith("}}"):
        expression = expression[3:-2].strip()
    enabled = set()
    for event in ORDINARY_EVENTS:
        parser = _Gate(expression, event)
        value = _boolean(parser.disjunction())
        if parser.index != len(parser.tokens):
            raise ValueError(f"Unexpected workflow gate suffix: {gate!r}")
        if value:
            enabled.add(event)
    return frozenset(enabled)


def job_commands(workflow: dict, name: str) -> list[str]:
    job = workflow["jobs"][name]
    if not isinstance(job, dict) or not isinstance(job.get("steps"), list):
        raise ValueError(f"Workflow job {name!r} must contain steps")
    commands = []
    for step in job["steps"]:
        if not isinstance(step, dict):
            raise ValueError("Workflow steps must be mappings")
        if "run" in step:
            if not isinstance(step["run"], str):
                raise ValueError("Workflow run must be a command string")
            commands.append(step["run"])
    return commands


def ordinary_command_events(workflow: dict, job_name: str, command: str) -> frozenset[str]:
    job_commands(workflow, job_name)
    job = workflow["jobs"][job_name]
    if "needs" in job:
        raise ValueError("Dependent workflow jobs need an explicit status model")
    events = ordinary_triggers(workflow) & gate_events(job.get("if", True))
    command_events = set()
    for step in job["steps"]:
        if command in step.get("run", ""):
            # Evaluate even when the job is disabled: unsupported syntax must fail.
            command_events.update(events & gate_events(step.get("if", True)))
    return frozenset(command_events)
