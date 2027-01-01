"""Scans of the Council's code for the council tests and the register's council checks (rd-7-quick-executor). Not a test
module: the tests import it, and it imports no test module (IMPROVEMENT_PLAN 3.7, rule 4).

- ``lint`` finds the numbers a module of domain/, deliberation/, decision/ or orchestration/council*.py restates: in
  orchestration/council*.py any number but 0 and 1, and elsewhere but in deliberation/spec.py a released spec's output
  cap, time ceiling or active time, or a bound of spec.py (``limits``), unless ``INDEPENDENT`` names it.
- ``configuration_uses`` finds each attribute named ``configuration``, and each text constant that is exactly
  "configuration" (as ``getattr(run, "configuration")`` or ``attrgetter("configuration")`` name it), that a module holds
  outside the class CouncilRunState of orchestration/council_store.py (``HOLDER``).
"""

from __future__ import annotations

import ast
from pathlib import Path

import round_robin
from round_robin.deliberation.spec import MAX_ACTIVE_SECONDS, MAX_CEILING_SECONDS, MAX_DOCUMENT, MAX_OUTPUT_TOKENS, SPECS

ROOT = Path(round_robin.__file__).resolve().parent
HOLDER = ("orchestration/council_store.py", "CouncilRunState")
#: Numbers equal to a spec limit that state another quantity, each with what it is.
INDEPENDENT = {("deliberation/diagnostics.py", 16_000): "MAX_REPAIR, the characters of a repair turn, not an output cap in tokens"}


def council_modules(root: Path = ROOT) -> dict[str, Path]:
    """The modules of domain/, deliberation/ and decision/, and orchestration/council*.py, by their path under ``root``."""
    found = {path.relative_to(root).as_posix(): path for package in ("domain", "deliberation", "decision") for path in sorted((root / package).rglob("*.py"))}
    found.update({path.relative_to(root).as_posix(): path for path in sorted((root / "orchestration").glob("council*.py"))})
    return found


def numbers(path: Path) -> list[tuple[int, object]]:
    return [(node.lineno, node.value) for node in ast.walk(ast.parse(path.read_text(encoding="utf-8")))
            if isinstance(node, ast.Constant) and type(node.value) in (int, float)]


def limits() -> set:
    """The released specs' output caps, time ceilings and active times, and spec.py's bounds."""
    found = {MAX_OUTPUT_TOKENS, MAX_CEILING_SECONDS, MAX_ACTIVE_SECONDS, MAX_DOCUMENT}
    for spec in SPECS.values():
        found.add(spec.active_seconds)
        found.update(value for stage in spec.stages for value in (stage.max_output_tokens, stage.ceiling_seconds))
    return found


def lint(modules: dict[str, Path]) -> list[str]:
    problems = []
    for name, path in modules.items():
        for line, value in numbers(path):
            if name.startswith("orchestration/council") and value not in (0, 1):
                problems.append(f"{name}:{line}: {value!r} in a council module")
            elif value in limits() and name != "deliberation/spec.py" and (name, value) not in INDEPENDENT:
                problems.append(f"{name}:{line}: {value!r} restates a spec limit")
    return problems


def configuration_uses(name: str, source: str) -> list[str]:
    """Each place ``source`` names an attribute ``configuration`` or holds the text constant "configuration", outside the
    class CouncilRunState of council_store.py."""
    tree = ast.parse(source)
    allowed = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.ClassDef) and (name, node.name) == HOLDER:
            allowed.update(id(child) for child in ast.walk(node))
    named = (lambda node: isinstance(node, ast.Attribute) and node.attr == "configuration"
             or isinstance(node, ast.Constant) and type(node.value) is str and node.value == "configuration")
    return [f"{name}:{node.lineno}" for node in ast.walk(tree) if named(node) and id(node) not in allowed]
