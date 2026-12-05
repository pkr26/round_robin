# Anthropic and OpenAI usage receipts

## Decision

The streamed Messages API reports cumulative token counts in `message_delta`. Treat the `message_start` output count as provisional. Observe input, output, cache creation, and cache read counts from usage events on both sides of the stop reason. The final billable counts must account for the earlier observations. A malformed or decreasing count makes the charge unknown even if a later event supplies a higher count. The existing frozen rates still apply to ordinary input and output. Cache products without configured rates keep an unknown charge. [Anthropic streaming messages](https://platform.claude.com/docs/en/build-with-claude/streaming), [Anthropic prompt caching](https://platform.claude.com/docs/en/build-with-claude/prompt-caching)

The flat cache-creation count represents the sum of the five-minute and one-hour cache writes. Ordinary pricing requires zero in every supplied cache count, including the TTL breakdown. A positive or malformed count in any usage snapshot keeps the stream charge unknown even if a later snapshot reports zero. [Anthropic cache-write usage fields](https://platform.claude.com/docs/en/build-with-claude/prompt-caching#1-hour-cache-duration)

For profiled Anthropic and OpenAI reasoning requests, nonempty visible output requires a positive output-token count in both streamed and one-shot responses. An OpenAI reasoning-token count must fit inside the output count even when the response contains only hidden reasoning. Visible output requires at least one token beyond the reasoning count. A reported total must equal the sum of the input and output counts. [OpenAI output token accounting](https://developers.openai.com/api/docs/guides/token-counting#understand-output-token-counts), [OpenAI Responses usage fields](https://developers.openai.com/api/reference/resources/responses/methods/create)

A contradictory receipt leaves the validated terminal answer available and preserves the authorization's conservative exposure in the ledger. The worker can finish the stage after one authorized send. The normal stream and output validation rules still apply.

## Verification

Offline generated streams cover increasing counts, malformed counts, and regressions across the stop notice. Offline worker cases verify that a completed audit retains its reservation after one send with a contradictory receipt, including an unpriced TTL breakdown. [Anthropic receipt regressions](../backend/tests/test_reasoning_anthropic_receipts.py), [Cache receipt regressions](../backend/tests/test_reasoning_anthropic_cache_receipts.py)
