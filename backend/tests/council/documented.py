"""The check of a table of documented behaviours (``BEHAVIOURS``, in each test module that imports ``problems``). Not a test
module: the tests import it, and it imports no test module.

A ``Behaviour`` is a behaviour that a docstring or a block of ``#:`` comment lines states: ``where`` it is stated, as a
key of ``texts``, its exact ``words``, the ``code`` that does it, as a name in a module, and the ``personas`` and the
``stage`` it is about, if any. ``pins(*names)`` marks a test function, or a rule a test runs, as one that checks the
behaviours of those names.

``texts(module)`` gives each docstring of a module (its own, and those of its classes, functions and methods) and each
block of ``#:`` comment lines, with their whitespace runs made single spaces, by key: the module's last name, then the
names of the class and function, or of the first name the line after the comment block assigns.

``markdown_texts(path, prefix, sections)`` gives each list item and each paragraph of the ``sections`` (by their ``## ``
headings) of the Markdown file at ``path``, with their whitespace runs made single spaces, by key: ``prefix``, the
section's heading and the text's place in it from 1. ``quoted_texts(root, quotes)`` gives the words that ``quotes`` names
for each key, a file under ``root`` and the words in it, and the keys whose words do not occur exactly once in their file.

``problems(behaviours, titles, modules, paths, only, documents)`` lists, in words, each of these that does not hold, over
the texts of ``modules`` and the texts that ``documents``, when given, holds by key; ``only``, when given, maps a key
prefix of ``modules`` to the keys of that module's texts the rules read, and each such key must have a text:

- each behaviour's words, and each title's (a heading or a reference, which states no behaviour), occur exactly once in
  the text at its key;
- each behaviour's code, a module's key prefix and a dotted name, names an attribute of that module;
- each behaviour is named by a ``pins`` decorator of a function in one of the test modules at ``paths`` whose name starts
  with ``test_``, or with ``rule_`` in a module that has a ``test_each_rule_holds`` function to run its rules, and each name
  such a decorator gives is a behaviour;
- each word (a run of characters that Python's ``\\w`` matches) of each text of ``modules`` and ``documents`` lies wholly
  within the words of a behaviour or a title at its key.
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


def markdown_texts(path, prefix: str, sections: tuple[str, ...]) -> dict[str, str]:
    """Each list item and each paragraph of the ``sections`` (their ``## `` headings) of the Markdown file at ``path``, with
    whitespace runs made single spaces, by key: ``prefix``, the section's heading and the item's place in it from 1, as
    ``adr0029:Known limits:3``."""
    found, section, index, current = {}, None, 0, []

    def flush() -> None:
        nonlocal current, index
        if current and section in sections:
            index += 1
            found[f"{prefix}:{section}:{index}"] = normal(" ".join(current))
        current = []

    for line in Path(path).read_text(encoding="utf-8").splitlines():
        if line.startswith("#"):
            flush()
            section, index = (line[3:].strip(), 0) if line.startswith("## ") else (None, 0)
        elif line.startswith("- ") or not line.strip():
            flush()
            current = [line[2:]] if line.startswith("- ") else []
        else:
            current.append(line)
    flush()
    return found


def quoted_texts(root, quotes: dict[str, tuple[str, str]]) -> tuple[dict[str, str], list[str]]:
    """The text of each key of ``quotes`` (a path under ``root`` and the exact words, whitespace runs made single spaces), and
    what does not hold: each text occurs exactly once in its file."""
    found, wrong = {}, []
    for key, (path, words) in quotes.items():
        text = normal(Path(root, path).read_text(encoding="utf-8"))
        if text.count(normal(words)) != 1:
            wrong.append(f"{key}: its words occur {text.count(normal(words))} times in {path}")
        found[key] = normal(words)
    return found, wrong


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


def problems(behaviours: dict[str, Behaviour], titles: list[tuple[str, str]], modules: dict, paths, only: dict[str, set[str]] | None = None,
             documents: dict[str, str] | None = None) -> list[str]:
    """What breaks the rules of the module's docstring; ``modules`` maps each key prefix to its module, and ``documents``,
    when given, holds texts of documents by key (``markdown_texts``, ``quoted_texts``), which the rules read as they read a
    module's."""
    found: list[str] = []
    every = dict(documents or {})
    for prefix, module in modules.items():
        read = texts(module)
        keys = set(read) if only is None or prefix not in only else set(only[prefix])
        found += [f"{key}: only names it, but it has no text" for key in sorted(keys - set(read))]
        every.update({key: text for key, text in read.items() if key in keys})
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
