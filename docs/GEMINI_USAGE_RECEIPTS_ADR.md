# Gemini usage receipts for reasoning requests

## Context

The worker releases a funded authorization when the adapter reports a known charge. Gemini streams can publish several cumulative usage snapshots. Settling from an earlier snapshot can undercount later output. Settling from an incomplete final snapshot can also undercount thoughts that the provider reported earlier in the stream. [Gemini token accounting](https://aistudio.google.com/docs/long-decode?generate-content=true#count-tokens)

## Decision

For a funded Gemini reasoning request, price visible candidate tokens and thought tokens at the frozen output rate and prompt tokens at the frozen input rate. A complete receipt for this text-only request supplies a valid prompt count and total. The total must equal prompt plus candidate and thought counts. A candidate with nonempty visible text requires a positive visible-token count in both one-shot and streamed responses. An omitted candidate count can represent zero for thought-only output when the total agrees. An omitted thought count can also represent zero when the total agrees. A receipt reporting tool-use prompt tokens has no applicable price in this request contract. [GenerateContent usage metadata](https://aistudio.google.com/api-reference/generate-content#Resource:GenerateContentResponse)

For a stream, use the last usage snapshot sent with or after the terminal candidate. Each supplied cumulative count must be at least its previous observed value. A regression leaves the charge unknown even when the final count recovers. An explicit usage response ID must agree with other explicit usage identities and the completed candidate's ID when present. Missing, partial or conflicting receipts, transport failures and malformed trailing frames also leave the charge unknown. The adapter still validates and preserves the completed output, and the ledger keeps conservative exposure for that authorization. An absent terminal, invalid output, or contradictory content fails response validation.

The scoped Gemini 4 request budget can reach 24,576 output tokens after a retry. A long-decode continuation requires a hop of at least 32,768 tokens. An unexpected `CONTINUATION` therefore ends the attempt with a sanitized failure and keeps its validated usage evidence for settlement. [Gemini long-decode request limits](https://aistudio.google.com/docs/long-decode?generate-content=true#how-long-decode-works)

## Verification

The offline wire property tests vary cumulative checkpoints and final snapshots, confirm settlement for complete consistent receipts, and check that a missing visible charge preserves the answer with unknown cost. Worker regressions verify one authorized send and conservative exposure after invalid trailing frames, count regressions and mismatched receipt identifiers. [Streaming property test](../backend/tests/test_reasoning_streaming.py), [Receipt regressions](../backend/tests/test_reasoning_gemini_receipts.py), [Response identity regressions](../backend/tests/test_reasoning_gemini_receipt_identity.py)
