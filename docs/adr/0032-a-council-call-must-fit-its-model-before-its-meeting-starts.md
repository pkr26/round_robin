# ADR 0032: A council call must fit its model before its meeting starts

- Status: accepted, 2027-01-02 (work item rd-10-capacity-model; IMPROVEMENT_PLAN 4.2 and 6 Phase 1, A1.3). It closes prior-audit-recheck-a-2 and SESSION-RUNTIME-02 as superseded by the redesign: `backend/tests/council/test_capacity.py` runs both on the council path, which stays off by default until rd-19.
- Scope: the new module `domain/capacity.py`; `passages` and `evidence_excess` in `deliberation/agenda.py`; `unfit` in `deliberation/packets.py`; `run_documents` in `orchestration/council_store.py`; what `api/preflight.py`, `orchestration/council_steps.py` and `providers/http.py` ask of them for a council meeting; and the file quota and the deletion of one file in `api/artifacts.py` and `api/drafts.py`, which standard meetings share.

## Context

A council meeting took no file at all, and a standard meeting reads 24 passages of 2,000 characters within 48,000 bytes, so a supplier's ordinary terms could not be put before the advisers. Every stored file counted toward a meeting's five and none could be deleted, so five old files blocked the sixth for good (prior-audit-recheck-a-2). Council preflight compared a meeting with no model, while the vendor's adapter did so just before sending, by a rule of its own. A live meeting could start and then lose each adviser unsent (SESSION-RUNTIME-02).

## Decision

- **One rule says whether a call fits** (`unfit`). The model must take the call's reasoning effort, or take none at all and be sent none. And 5/4 of the estimated input tokens plus the output cap, or the model's billable output bound when that is lower, must fit in 9/10 of the context window. The input is the bytes of the instructions, the context, the task and the output schema. Preflight and Start ask the rule for each seat and name the first model that cannot take its call. The worker's request builder and the vendor's adapter ask it again before each call. A call that does not fit after Start fails its own step, unsent and unpaid: the seat is left out, or the minutes are the template.
- **The estimate is 2.5 bytes a token**, a prior below each ratio that the vendors publish (pages read 2027-01-02): about 3.5 English characters a token before Claude 4.7 and about 30 percent more tokens from it on, so about 2.7 (Anthropic's glossary); about 4 (OpenAI's help article 4936856 and Gemini's token guide). With the margin the rule holds down to 2 bytes a token. rd-20 measures it.
- **The money a call reserves is another bound and stays as it was**: a token for each byte of the payload, 4,096 more, and the billable output bound, at the operator's prices. A reservation must be an upper bound, and an estimate is not one.
- **A council meeting reads at most 200,000 characters and 150 passages of evidence**, the brief's own quote lines and facts included.
- **A file is read whole, in passages of at most 4,000 characters.** A passage takes whole paragraphs while they fit. A longer paragraph is cut in the second half of the 4,000 characters, at the last place that splits no number, as the one reader of numbers, `deliberation/quotes.py`, reads them: a line end after a sentence if there is one, else the end of a sentence, a line end, a space, or beside a character that is no letter or digit. Otherwise the "200.00" of "USD 1 200.00" could be quoted as the amount. [ADR 0025](0025-evidence-is-quoted-verbatim-from-a-pack-of-party-bound-items.md) lists the exceptions.
- **A run reads exactly the files its frozen brief selects**, each with the text whose SHA-256 its manifest holds. Otherwise that run alone is stopped and sends nothing more. A finished meeting's decision stays readable; its Board, which is compiled from the files, does not.
- **No file is tied to an option yet** (rd-13, rd-14), so a verdict that rests only on a file does not count (security-1), and preflight says so.
- **A meeting's five files are the ready ones that its saved draft selects and those still uploading.** Every stored file counts toward its owner's 100 MiB. A file can be deleted unless the saved draft selects it or a run of its meeting was given it, standard or council, ended or not, because a run reads its files where they are stored. To replace a file, upload the new one, select it and delete the old one. A draft that selects a deleted file is not saved.

## Known limits

- The estimate is unmeasured until rd-20. Text with more than half a token a byte, such as a long price list on a window of 128,000 tokens, can still be refused by its vendor. That seat fails, and because OpenAI and Anthropic do not say that such an error is free (`providers/http.py` `NOT_BILLED_ERRORS`), its whole reservation stays open against the open-liability cap.
- Preflight does not say whether the money reaches. A meeting has 2 USD by default, of which 0.40 USD is held, so the openings that wait for their answers at the same time can reserve 1.60 USD between them. At prices of 4 USD a million input tokens and 20 USD a million output tokens, a billable output bound of 16,384 tokens and a brief like the sample's, three openings fit with up to about 28,000 characters of English files, and two with up to about 90,000. At a bound of 32,000 tokens three never fit, and two fit with up to about 17,000. An opening that does not fit is skipped, and a meeting left with one ends without a decision although that call was paid. rd-28 refuses such a meeting at Start.
- Preflight does not judge the clerk's call, whose packet no one has yet.
- How a file is cut, what `deliberation/quotes.py` reads as a number and the words of a passage's title are part of each packet's hash. A release that changes one of them stops the meetings in progress that were given files, and ends the attestation and the Board of the finished ones.
- A meeting can store more than five files. Only its owner's 100 MiB bounds them, so their number has no limit of its own.

## Not chosen

- **Counting tokens through a vendor's endpoint.** It is a network call at preflight, and three rules instead of one.
- **Writing an option's name once in its quote record**, as the audit recommended. The name opens each of the option's cost lines, so that a line quoted by itself names its offer. On the council path that record has no limit of 2,000 characters, so a long name alone blocks nothing: 500 characters in each of five cost lines take 2,500 of the 200,000. New line text would change the packets of earlier meetings: those in progress would stop, and the finished ones would lose their Board and their attestation.
- **Raising the standard meeting's limits.** Class (b) findings are not patched, and rd-42 removes that engine.
- **The plan's compaction levels and latency prior.** Nothing would read them yet: the clerk's packet is already a table and no other packet shows an adviser's answer before rd-21, and the worker takes its medians from `orchestration/protocol.py` until rd-12.

## Earlier records

ADRs 0009, 0022, 0025, 0029 and 0031 each carry an amendment that points here.
