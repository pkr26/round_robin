"""The check of a table of documented behaviours (``BEHAVIOURS`` in backend/tests/council/test_simulator.py and in
test_council_behaviours.py). Not a test module: the tests import it, and it imports no test module.

A ``Behaviour`` is a behaviour that a docstring or a block of ``#:`` comment lines states: ``where`` it is stated, as a
key of ``texts``, its exact ``words``, the ``code`` that does it, as a name in a module, and the ``personas`` and the
``stage`` it is about, if any. ``pins(*names)`` marks a test function, or a rule a test runs, as one that checks the
behaviours of those names.

``texts(module)`` gives each docstring of a module (its own, and those of its classes, functions and methods) and each
block of ``#:`` comment lines, with their whitespace runs made single spaces, by key: the module's last name, then the
names of the class and function, or of the first name the line after the comment block assigns.

``problems(behaviours, titles, modules, paths)`` lists, in words, each of these that does not hold:

- each behaviour's words, and each title's (a heading or a reference, which states no behaviour), occur exactly once in
  the text at its key;
- each behaviour's code, a module's key prefix and a dotted name, names an attribute of that module;
- each behaviour is named by a ``pins`` decorator of a function in one of the test modules at ``paths`` whose name starts
  with ``test_``, or with ``rule_`` in a module that has a ``test_each_rule_holds`` function to run its rules, and each name
  such a decorator gives is a behaviour;
- each word (a run of characters that Python's ``\\w`` matches) of each text of ``modules`` lies wholly within the
  words of a behaviour or a title at its key.
"""

from __future__ import annotations

import ast
from dataclasses import dataclass
from pathlib import Path
import re

WORD = re.compile(r"\w+")


@dataclass(frozen=True)
class Behaviour:
    where: str
    words: str
    code: str
    personas: tuple[str, ...] = ()
    stage: str | None = None


def pins(*names: str):
    def marked(function):
        function.pins = names
        return function
    return marked


def normal(text: str) -> str:
    return " ".join(text.split())


def texts(module) -> dict[str, str]:
    source = Path(module.__file__).read_text(encoding="utf-8")
    prefix, found = module.__name__.rpartition(".")[2], {}

    def visit(node: ast.AST, name: str) -> None:
        docstring = ast.get_docstring(node, clean=True)
        if docstring is not None:
            found[name] = normal(docstring)
        for child in ast.iter_child_nodes(node):
            if isinstance(child, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
                visit(child, f"{name}.{child.name}")
    visit(ast.parse(source), prefix)
    block: list[str] = []
    for number, line in enumerate(source.splitlines(), 1):
        if line.strip().startswith("#:"):
            block.append(line.strip()[2:])
        elif block:
            assigned = re.match(r"\s*([A-Za-z_]\w*)\s*[,:=]", line)
            found[f"{prefix}.{assigned.group(1)}" if assigned else f"{prefix}:{number}"] = normal(" ".join(block))
            block = []
    return found


def pinned(paths) -> tuple[dict[str, tuple[str, ...]], set[str]]:
    """Each function of the modules at ``paths`` that a ``pins`` decorator marks, by its module's file name and its own name,
    with the names it gives; and the file names of the modules that have a ``test_each_rule_holds`` function."""
    found, runners = {}, set()
    for path in paths:
        for node in ast.parse(Path(path).read_text(encoding="utf-8")).body:
            if isinstance(node, ast.FunctionDef) and node.name == "test_each_rule_holds":
                runners.add(Path(path).name)
            for decorator in getattr(node, "decorator_list", ()):
                if isinstance(decorator, ast.Call) and getattr(decorator.func, "id", None) == "pins":
                    found[f"{Path(path).name}::{node.name}"] = tuple(getattr(argument, "value", None) for argument in decorator.args)
    return found, runners


def _span(text: str, words: str, label: str, found: list[str]) -> tuple[int, int] | None:
    count = text.count(normal(words))
    if count != 1:
        found.append(f"{label}: its words occur {count} times in its text: {normal(words)[:80]!r}")
        return None
    start = text.index(normal(words))
    return start, start + len(normal(words))


def _resolves(modules: dict, behaviour: Behaviour) -> bool:
    module, _, name = behaviour.code.partition(".")
    value = modules.get(module)
    for part in name.split("."):
        value = getattr(value, part, None)
    return value is not None


def problems(behaviours: dict[str, Behaviour], titles: list[tuple[str, str]], modules: dict, paths) -> list[str]:
    """What breaks the rules of the module's docstring; ``modules`` maps each key prefix to its module."""
    found: list[str] = []
    every = {key: text for module in modules.values() for key, text in texts(module).items()}
    spans: dict[str, list[tuple[int, int]]] = {key: [] for key in every}
    for label, where, words in [*((name, item.where, item.words) for name, item in behaviours.items()),
                                *((f"title {index}", where, words) for index, (where, words) in enumerate(titles))]:
        if where not in every:
            found.append(f"{label}: no text at {where}")
            continue
        span = _span(every[where], words, label, found)
        if span is not None:
            spans[where].append(span)
    found += [f"{name}: its code {item.code} is not an attribute of its module" for name, item in behaviours.items() if not _resolves(modules, item)]
    named, runners = pinned(paths)
    for function in named:
        module, _, name = function.partition("::")
        if not (name.startswith("test_") or name.startswith("rule_") and module in runners):
            found.append(f"{function}: pins is for a test_ function, or a rule_ function in a module with test_each_rule_holds")
    given = {name for names in named.values() for name in names}
    found += [f"{name}: no test or rule pins it" for name in behaviours if name not in given]
    found += [f"{name}: a test or rule pins it, but it is not a behaviour" for name in sorted(given - set(behaviours))]
    for key, text in every.items():
        covered = [False] * len(text)
        for start, end in spans[key]:
            covered[start:end] = [True] * (end - start)
        loose = [match.group() for match in WORD.finditer(text) if not all(covered[match.start():match.end()])]
        if loose:
            found.append(f"{key}: words in no behaviour or title: {' '.join(loose)[:300]}")
    return found
