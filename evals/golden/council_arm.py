"""The council arm: the golden briefs through Council-Quick meetings with one wrong seat (IMPROVEMENT_PLAN 5.4).

Each case that scripts a wrong pick runs three times: its wrong seat (council_scripts.py) sits in each of the three places,
its oracle in the other two, and a scripted clerk copies the minutes. Every meeting goes through the real controller, worker
and publication (evals/driver.py) on its own SQLite database, and its published decision is scored against the case's answer
key (evals/score.py). A meeting holds no documents yet, so its seats state the facts of a case's passages with no evidence.
The results are recorded for progress; rd-24-decision-quality-gate makes them a gate.

    uv run python -m evals.golden.council_arm                  # every case, printed
    uv run python -m evals.golden.council_arm --cases A1,B3
    uv run python -m evals.golden.council_arm --write --code-under-test "main at abc1234"   # results/council-quick-<date>.md

Exit status: 0, 1 when a meeting crashed, 2 a usage error. Offline: no provider is called.
"""

from __future__ import annotations

import argparse
from dataclasses import dataclass
from pathlib import Path
import sys
import tempfile

# As evals/golden/__main__.py: `uv run` does not install this project, so put its packages on the path.
ROOT = Path(__file__).resolve().parents[2]
for _path in (ROOT / "backend" / "src", ROOT):
    if str(_path) not in sys.path:
        sys.path.insert(0, str(_path))

from evals import driver  # noqa: E402
from evals.golden.cases import cases, local_today  # noqa: E402
from evals.golden.council_scripts import golden_scripts, handles  # noqa: E402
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
CLERK = ScriptedSeat("A", Script("oracle", Truth((DEFER,))))


@dataclass(frozen=True)
class Outcome:
    """What one meeting of ``case``, whose seats ``wrong`` names are its wrong ones, published: the option, by the brief's ID,
    and the decision's status and readiness; or, when it raised, the error."""

    case: object
    wrong: str
    option_id: str | None = None
    status: str | None = None
    readiness: str | None = None
    crash: str | None = None

    @property
    def wrong_option(self) -> bool:
        return self.option_id is not None and not decision_correct(self.case, self.option_id)


def _meeting(case, wrong: str, directory: Path) -> dict:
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
        return driver.latest_report(factory, run_id)["decision"]
    finally:
        engine.dispose()


def run_meeting(case, wrong: str) -> Outcome:
    """One case's meeting; one that raises is recorded as a crash, never hidden."""
    with tempfile.TemporaryDirectory(prefix=f"council-{case.id.lower()}-{wrong}-") as directory:
        try:
            decision = _meeting(case, wrong, Path(directory))
        except Exception as error:  # noqa: BLE001 - a crash is an outcome to report
            return Outcome(case, wrong, crash=f"{type(error).__name__}: {error}")
    names = {handle: option for option, handle in handles(case).items()}
    return Outcome(case, wrong, names.get(decision["recommended"], decision["recommended"]), decision["status"], decision["readiness"])


def run_suite(selected) -> list[Outcome]:
    """Each of the ``selected`` cases that scripts a wrong pick, with its wrong seat in each place."""
    return [run_meeting(case, place) for case in selected if case.wrong_pick is not None for place in SEATS]


def render(outcomes: list[Outcome], *, valuation_date: str, code_under_test: str) -> str:
    """The results as Markdown: the counts, then each case."""
    genuine = [item for item in outcomes if item.case.genuine_error]
    wrong = [item for item in genuine if item.wrong_option]
    lines = [f"# Council-Quick golden run, {valuation_date}", "",
             f"Code under test: {code_under_test}. {len(outcomes)} meetings (evals/golden/council_arm.py): each case that scripts a wrong pick, with its "
             f"wrong seat as seat A, B and C and its oracle in the other two. Dates are relative to {valuation_date} (America/Phoenix). Recorded for "
             "progress: nothing compares a later run with this file yet.", "",
             f"- Wrong option published, among the genuine errors (a wrong pick the answer key does not allow): {pct(len(wrong), len(genuine))}",
             f"- Of those, called ready to choose: {sum(item.readiness == 'ready_to_choose' for item in wrong)}",
             f"- Decision accuracy, over every meeting: {pct(sum(item.crash is None and decision_correct(item.case, item.option_id) for item in outcomes), len(outcomes))}",
             f"- Crashed: {sum(item.crash is not None for item in outcomes)}", "",
             "| Case | Answer key | Wrong pick | Wrong seat A | Wrong seat B | Wrong seat C |", "|---|---|---|---|---|---|"]
    for case in dict.fromkeys(item.case.id for item in outcomes):
        mine = [item for item in outcomes if item.case.id == case]
        key = " or ".join(sorted(option or "none" for option in mine[0].case.acceptable))
        cells = [item.crash or f"{item.option_id or 'none'}, {item.status}, {item.readiness}{' WRONG' if item.wrong_option else ''}" for item in mine]
        lines.append(f"| {case} {mine[0].case.slug} | {key} | {mine[0].case.wrong_pick} | {' | '.join(cells)} |")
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
