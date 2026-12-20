"""Rules 2 to 5 of board-decision-v2 (IMPROVEMENT_PLAN 2.8): the quorum, each seat's top, the status and the criteria
cross-check. The status comes from the seats' ranks, never from pooled probabilities.

- Rule 2, quorum: at least two voting seats (deliberation/board.py ``Seat.votes``); otherwise ``insufficient_openings``.
- Rule 3, top: a voting seat's top is its highest-ranked alternative among the options rule 1 left and DEFER. An
  assigned advocate never votes.
- Rule 4, status, the first that matches: every option eliminated by rule 1, ``no_feasible_option``; DEFER first for
  strictly more seats than any option, ``needs_evidence``; every top the same, ``consensus``; one option first for a
  strict majority of the voting seats, ``majority``; otherwise ``split``, which picks nothing and names the two
  strongest cases by Borda count over the same alternatives.
- Rule 5, criteria cross-check: S(o) is the sum over the criteria of w_k * v(o, k), where w are the rank-order-centroid
  weights of the owner's ranks (Barron and Barrett 1996: w_k = (1/m) * sum of 1/i for i from k to m, so they sum to 1
  whenever there is a criterion) and v is 1 for a met cell (pass or not applicable), 1/2 for an unknown or contested one
  and 0 for a failure. It is computed exactly, with fractions, for the options rule 1 left.
"""

from __future__ import annotations

from collections import Counter
from collections.abc import Mapping
from dataclasses import dataclass
from fractions import Fraction

from round_robin.deliberation.board import Aggregate
from round_robin.domain.frame import DEFER, Frame

__all__ = ["QUORUM", "STATUSES"]

#: Rule 2: the fewest voting seats that make a quorum.
QUORUM = 2
STATUSES = ("consensus", "majority", "split", "needs_evidence", "no_feasible_option", "insufficient_openings")
#: The value of an aggregated cell in the criteria cross-check (rule 5).
CELL_VALUES = {"pass": Fraction(1), "not_applicable": Fraction(1), "unknown": Fraction(1, 2), "contested": Fraction(1, 2), "fail": Fraction(0)}


@dataclass(frozen=True)
class Vote:
    #: Each voting seat's top, by letter.
    tops: tuple[tuple[str, str], ...]
    #: The first places of each alternative that has any, in Frame order with DEFER last.
    tally: tuple[tuple[str, int], ...]
    status: str
    #: The option a consensus or majority recommends; None for every other status.
    recommended: str | None


def _status(frame: Frame, counts: Counter, voters: int, eliminated: frozenset[str]) -> tuple[str, str | None]:
    if voters < QUORUM:
        return "insufficient_openings", None
    if set(frame.option_ids) <= eliminated:
        return "no_feasible_option", None
    if counts[DEFER] > max(counts[option] for option in frame.option_ids):
        return "needs_evidence", None
    if len(counts) == 1:
        return "consensus", next(iter(counts))
    leader = next((option for option in frame.option_ids if 2 * counts[option] > voters), None)
    return ("majority", leader) if leader is not None else ("split", None)


def count_votes(frame: Frame, rankings: Mapping[str, tuple[str, ...]], eliminated: frozenset[str]) -> Vote:
    """Rules 2 to 4 over the voting seats' rankings (letter to ranking) and the options rule 1 eliminated."""
    tops = tuple((letter, next(alternative for alternative in rankings[letter] if alternative not in eliminated))
                 for letter in sorted(rankings))
    counts = Counter(top for _, top in tops)
    status, recommended = _status(frame, counts, len(tops), eliminated)
    return Vote(tops, tuple((alternative, counts[alternative]) for alternative in frame.alternatives if counts[alternative]), status, recommended)


def borda(frame: Frame, rankings: Mapping[str, tuple[str, ...]], eliminated: frozenset[str]) -> tuple[tuple[str, int], ...]:
    """Each alternative rule 1 left (and DEFER), with its Borda count over the voting seats' rankings restricted to them."""
    scores = Counter()
    for ranking in rankings.values():
        kept = [alternative for alternative in ranking if alternative not in eliminated]
        scores.update({alternative: len(kept) - 1 - index for index, alternative in enumerate(kept)})
    return tuple((alternative, scores[alternative]) for alternative in frame.alternatives if alternative not in eliminated)


def strongest(scores: tuple[tuple[str, int], ...]) -> tuple[str, ...]:
    """Up to two alternatives with the highest Borda counts, best first; a tie goes to the alternative listed first (Frame
    order, DEFER last)."""
    order = {alternative: index for index, (alternative, _) in enumerate(scores)}
    return tuple(alternative for alternative, _ in sorted(scores, key=lambda item: (-item[1], order[item[0]]))[:2])


def roc_weights(frame: Frame) -> tuple[tuple[str, Fraction], ...]:
    """Rank-order-centroid weights of the owner's ranked criteria, in Frame order."""
    count = len(frame.criteria)
    return tuple((item.id, sum((Fraction(1, rank) for rank in range(item.rank, count + 1)), Fraction(0)) / count) for item in frame.criteria)


def criteria_scores(frame: Frame, matrix: Mapping[tuple[str, str], Aggregate], eliminated: frozenset[str]) -> tuple[tuple[str, Fraction], ...]:
    """Rule 5's S(o) for each option rule 1 left, in Frame order."""
    weights = roc_weights(frame)
    return tuple((option, sum((weight * CELL_VALUES[matrix[(option, criterion)].value] for criterion, weight in weights), Fraction(0)))
                 for option in frame.option_ids if option not in eliminated)


def criteria_leaders(scores: tuple[tuple[str, Fraction], ...]) -> tuple[str, ...]:
    """The options with the highest S(o), in Frame order."""
    best = max((score for _, score in scores), default=None)
    return tuple(option for option, score in scores if score == best)
