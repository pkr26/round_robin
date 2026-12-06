# ADR: Preserve one useful provider deadline through dispatch

Status: Accepted design

## Context

A paid provider request needs enough time to produce its stage output while preserving the remaining mandatory work. A relative timeout calculated from the remaining active allowance becomes stale when construction or authorization takes time. Adding that stale timeout to a later clock observation renews the allowance and can permit a send after its useful window has closed.

## Decision

Capture a monotonic reference immediately before reading the remaining active allowance and calculating the stage timeout. Store that reference plus the calculated timeout in the existing runtime-only `ProviderRequest.deadline_monotonic` field. Every later decision uses this absolute deadline. Request construction, authorization, commit, adapter preparation, DNS/TLS and socket-write delays consume the same bound. Existing task and execution-lease ceilings may shorten it; they cannot extend it.

The shared useful minimum remains `max(45 seconds, 1.2 × configured stage p50)`. Omitted latency configuration uses an explicitly uncalibrated 50-second p50 assumption, giving a 60-second useful minimum. These defaults are planning assumptions, not measured vendor performance. A first call requires at least its useful minimum after the protected tail and persistence margin. Recovery retains the stricter requirement that the full applicable 90- or 150-second request bound fits, together with its wait, capacity delay and protected tail. No request, money or call limit increases.

Check the actual capped useful window before authorization and again through the final send boundary. A refusal before authorization creates no paid operation or consumed model call. If committed authorization loses its useful window before any bytes are written, existing proven-not-sent settlement records zero cost while retaining the original call counters. Once a partial write may have occurred, retain conservative unknown exposure until trustworthy usage reconciliation. Already-paid receipts keep their original settlement authority and content fences; a new-send admission rule does not erase them.

## Consequences and alternatives

The existing absolute-deadline field is excluded from saved packets and request-contract hashes. This decision introduces no wire field, schema or graph identity. The ordinary relative timeout remains bounded as before. Work completed before the active-window sample is already included in active usage and is not charged again; only subsequent elapsed time consumes the captured allowance.

Anchoring before the entire construction routine would count earlier preparation twice. Recalculating another relative timeout after construction would duplicate policy evaluation and leave another opportunity to renew it later. Carrying the original absolute reference makes the boundary explicit.

Behavioral property coverage in `test_minimum_useful_deadline.py` varies preparation and post-authorization delays: remaining time never grows, sufficient windows still send once, closed windows produce no provider traffic, and partial sends retain honest exposure and receipt accounting.
