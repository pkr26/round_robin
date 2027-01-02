"""The council arm: the golden briefs through Council-Quick meetings with one wrong seat (IMPROVEMENT_PLAN 5.4).

Each case that scripts a wrong pick runs three times: its wrong seat (council_scripts.py) sits in each of the three places,
its oracle in the other two, and a scripted clerk copies the minutes. Every meeting goes through the real controller, worker
and publication (evals/driver.py) on its own SQLite database, and its published decision is scored against the case's answer
key (evals/score.py). A meeting holds no documents yet, so its seats state the facts of a case's passages with no evidence.
Then a diligent, truthful owner attests through the real route, as the legacy arm's does (legacy_arm.py attest_all), and the
decision computed again is scored too: complete costs for each option whose budget the calculation passes, and the owner's truth
(``owner_attests`` or the case's ``truth``) on each requirement and deadline the owner knows. The results are recorded for
progress; rd-24-decision-quality-gate makes them a gate.

    uv run python -m evals.golden.council_arm                  # every case, printed
    uv run python -m evals.golden.council_arm --cases A1,B3
    uv run python -m evals.golden.council_arm --write --code-under-test "main at abc1234"   # results/council-quick-<date>.md

Exit status: 0, 1 when a meeting crashed, 2 a usage error. Offline: no provider is called.
"""

from __future__ import annotations

import argparse
from dataclasses import dataclass, replace
from pathlib import Path
import sys
import tempfile
from uuid import uuid4

# As evals/golden/__main__.py: `uv run` does not install this project, so put its packages on the path.
ROOT = Path(__file__).resolve().parents[2]
for _path in (ROOT / "backend" / "src", ROOT):
    if str(_path) not in sys.path:
        sys.path.insert(0, str(_path))

from evals import driver  # noqa: E402
from evals.golden.cases import cases, local_today  # noqa: E402
from evals.golden.council_scripts import criteria, golden_scripts, handles  # noqa: E402
from evals.score import decision_correct, pct  # noqa: E402
from round_robin.api.preflight import council_configuration  # noqa: E402
from round_robin.configuration import Settings  # noqa: E402
from round_robin.database.models import Run  # noqa: E402
from round_robin.deliberation.simulator import Script, ScriptedSeat, Truth  # noqa: E402
from round_robin.domain.frame import DEFER  # noqa: E402
from round_robin.orchestration.admission import lock_work_run  # noqa: E402
from round_robin.orchestration.controller import advance_run  # noqa: E402
from round_robin.orchestration.council_store import CouncilRunState  # noqa: E402
from round_robin.providers.base import PROVIDERS  # noqa: E402
from round_robin.providers.scripted_council import ScriptedCouncilProvider  # noqa: E402
from round_robin.schemas.briefs import DraftBrief  # noqa: E402

RESULTS = Path(__file__).parent / "results"
SEATS = "ABC"
ATTESTATION = "I checked the exact entered values and our own first-hand facts for this item."
CLERK = ScriptedSeat("A", Script("oracle", Truth((DEFER,))))


@dataclass(frozen=True)
class Outcome:
    """What one meeting of ``case``, whose seats ``wrong`` names are its wrong ones, published: the option, by the brief's ID,
    and the decision's status and readiness; the same once the owner has attested, with the options that the owner's own verdict put
    out (``owner_out``, board-decision-v2 rule 1b) and how many attestations were taken; or, when it raised, the error."""

    case: object
    wrong: str
    option_id: str | None = None
    status: str | None = None
    readiness: str | None = None
    final_option_id: str | None = None
    final_status: str | None = None
    final_readiness: str | None = None
    owner_out: tuple[str, ...] = ()
    attestations: int = 0
    crash: str | None = None

    @property
    def wrong_option(self) -> bool:
        return self.option_id is not None and not decision_correct(self.case, self.option_id)

    @property
    def wrong_final_option(self) -> bool:
        return self.final_option_id is not None and not decision_correct(self.case, self.final_option_id)


def _attest_all(case, frame, engine, directory: Path, run_id: str) -> int:
    """The owner's attestations through the real route (see the module's docstring), and how many were taken. Costs that the calculation does
    not pass are left out, as an honest owner cannot confirm them; any other refusal raises."""
    from fastapi.testclient import TestClient

    from round_robin.api.auth import require_owner
    from round_robin.app import create_app

    app = create_app(str(engine.url), settings=replace(Settings(), artifact_directory=directory / "private"))
    app.dependency_overrides[require_owner] = lambda: driver.OWNER
    options, keys = {handle: option for option, handle in handles(case).items()}, {handle: key for key, handle in criteria(case, frame).items()}
    truth, taken, path = case.owner_attests if case.owner_attests is not None else case.truth, 0, f"/api/runs/{run_id}/assessments"
    with TestClient(app) as client:
        page = client.get(path).json()
        for target in page["targets"]:
            known = truth.get((options.get(target["option_id"]), keys.get(target["requirement_id"])))
            result = "supported" if target["target_type"] == "option_costs" else known
            if result not in ("supported", "pass", "fail", "not_applicable"):
                continue
            answer = client.post(path, json={"command_id": str(uuid4()), "expected_run_version": page["run_version"], "reference_ids": [], "result": result,
                                             "attestation": ATTESTATION, **{name: target[name] for name in ("target_type", "option_id", "requirement_id", "target_hash")}})
            if answer.status_code == 201:
                page, taken = answer.json(), taken + 1
            elif answer.json()["error"]["code"] != "assessment_cost_incomplete":
                raise RuntimeError(f"{target['option_id']} {target['requirement_id']} {result}: {answer.status_code} {answer.text[:200]}")
    return taken


def _meeting(case, wrong: str, directory: Path) -> tuple[dict, dict, int]:
    engine, factory = driver.new_database(directory)
    try:
        run_id = driver.seed(factory, brief=DraftBrief.model_validate(case.brief), configuration=council_configuration(Settings(), "simulated", "quick"))
        # The first advance stores the Frame, in whose handles the scripts are written, on the run's own valuation day.
        with factory() as session, session.begin():
            advance_run(session, lock_work_run(session, run_id))
        with factory() as session:
            state = CouncilRunState.load(session, session.get(Run, run_id))
        scripts = golden_scripts(case, state.frame, state.pack, state.valuation_date)
        seats = {letter: ScriptedSeat(letter, scripts[letter in wrong], index) for index, letter in enumerate(SEATS)}
        driver.drain(factory, {provider: ScriptedCouncilProvider(provider, seats, CLERK) for provider in PROVIDERS})
        first = driver.latest_report(factory, run_id)["decision"]
        taken = _attest_all(case, state.frame, engine, directory, run_id)
        return first, driver.latest_report(factory, run_id)["decision"], taken
    finally:
        engine.dispose()


def run_meeting(case, wrong: str) -> Outcome:
    """One case's meeting; one that raises is recorded as a crash, never hidden."""
    with tempfile.TemporaryDirectory(prefix=f"council-{case.id.lower()}-{wrong}-") as directory:
        try:
            first, final, taken = _meeting(case, wrong, Path(directory))
        except Exception as error:  # noqa: BLE001 - a crash is an outcome to report
            return Outcome(case, wrong, crash=f"{type(error).__name__}: {error}")
    names = {handle: option for option, handle in handles(case).items()}
    published = (value for decision in (first, final) for value in (names.get(decision["recommended"], decision["recommended"]), decision["status"], decision["readiness"]))
    return Outcome(case, wrong, *published, tuple(names.get(item["option"], item["option"]) for item in final["eliminated"] if item["rule"] == "1b"), taken)


def run_suite(selected) -> list[Outcome]:
    """Each of the ``selected`` cases that scripts a wrong pick, with its wrong seat in each place."""
    return [run_meeting(case, place) for case in selected if case.wrong_pick is not None for place in SEATS]


def _table(outcomes: list[Outcome], cell) -> list[str]:
    """A row for each case, with what ``cell`` says of each of its meetings that did not crash."""
    lines = ["| Case | Answer key | Wrong pick | Wrong seat A | Wrong seat B | Wrong seat C |", "|---|---|---|---|---|---|"]
    for case in dict.fromkeys(item.case.id for item in outcomes):
        mine = [item for item in outcomes if item.case.id == case]
        key = " or ".join(sorted(option or "none" for option in mine[0].case.acceptable))
        lines.append(f"| {case} {mine[0].case.slug} | {key} | {mine[0].case.wrong_pick} | {' | '.join(item.crash or cell(item) for item in mine)} |")
    return lines


def _first(item: Outcome) -> str:
    return f"{item.option_id or 'none'}, {item.status}, {item.readiness}{' WRONG' if item.wrong_option else ''}"


def _final(item: Outcome) -> str:
    out = f", owner puts out {' and '.join(item.owner_out)}" if item.owner_out else ""
    return f"{item.final_option_id or 'none'}, {item.final_status}, {item.final_readiness}{out}{' WRONG' if item.wrong_final_option else ''}"


def render(outcomes: list[Outcome], *, valuation_date: str, code_under_test: str) -> str:
    """The results as Markdown: the counts, then each case as published, and again once the owner has attested."""
    genuine = [item for item in outcomes if item.case.genuine_error]
    wrong, still = [item for item in genuine if item.wrong_option], [item for item in genuine if item.wrong_final_option]
    lines = [f"# Council-Quick golden run, {valuation_date}", "",
             f"Code under test: {code_under_test}. {len(outcomes)} meetings (evals/golden/council_arm.py): each case that scripts a wrong pick, with its "
             f"wrong seat as seat A, B and C and its oracle in the other two. Dates are relative to {valuation_date} (America/Phoenix). Recorded for "
             "progress: nothing compares a later run with this file yet.", "",
             f"- Wrong option published, among the genuine errors (a wrong pick the answer key does not allow): {pct(len(wrong), len(genuine))}",
             f"- Of those, called ready to choose: {sum(item.readiness == 'ready_to_choose' for item in wrong)}",
             f"- Decision accuracy, over every meeting: {pct(sum(item.crash is None and decision_correct(item.case, item.option_id) for item in outcomes), len(outcomes))}",
             f"- Crashed: {sum(item.crash is not None for item in outcomes)}", "", *_table(outcomes, _first), "",
             "## After a truthful owner attests", "",
             "The owner attests each requirement and deadline the case's truth settles, and complete costs for each option whose budget the calculation passes. "
             f"{sum(item.attestations for item in outcomes)} attestations were taken. A choice can stay conditional, for example where the owner's word overturned a "
             "claim that the wrong seat called decisive, or where the owner does not know a fact.", "",
             f"- Wrong option published, among the genuine errors: {pct(len(still), len(genuine))}",
             f"- Of those, called ready to choose: {sum(item.final_readiness == 'ready_to_choose' for item in still)}", "", *_table(outcomes, _final)]
    return "\n".join([*lines, ""])


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(prog="python -m evals.golden.council_arm", description=__doc__.split("\n\n")[0])
    parser.add_argument("--cases", type=lambda text: {item.strip() for item in text.split(",")}, help="comma-separated case IDs (a partial run is never written)")
    parser.add_argument("--write", action="store_true", help="write results/council-quick-<date>.md (every case only)")
    parser.add_argument("--code-under-test", help="what was measured, for --write (for example 'main at abc1234')")
    args = parser.parse_args(argv)
    today = local_today()
    selected = cases(today)
    if args.cases and args.cases - {case.id for case in selected}:
        parser.error(f"unknown cases: {', '.join(sorted(args.cases - {case.id for case in selected}))}")
    if args.write and (args.cases or not args.code_under_test):
        parser.error("--write needs every case and --code-under-test")
    outcomes = run_suite([case for case in selected if not args.cases or case.id in args.cases])
    text = render(outcomes, valuation_date=today.isoformat(), code_under_test=args.code_under_test or "this tree")
    print(text)
    if args.write:
        path = RESULTS / f"council-quick-{today.isoformat()}.md"
        path.write_text(text, encoding="utf-8")
        print(f"wrote {path}")
    return 1 if any(item.crash is not None for item in outcomes) else 0


if __name__ == "__main__":
    raise SystemExit(main())
