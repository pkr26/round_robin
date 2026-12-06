# ADR: Attribute ledger exposure without forgetting liability

Status: Decision in the Fix15 change

## Context

Counting every unresolved reservation in every future daily and monthly window makes those caps lifetime limits. Routine cache receipts and incomplete requests can then stop funded use long after the original authorization. Removing uncertainty would instead hide possible spend. A separate liability boundary must preserve that debt while allowing meaningful period budgets.

## Decision

Every non-released operation belongs to its original UTC authorization day and month. For a partition of daily periods, or of monthly periods, each operation contributes once at its current accounting amount. Changing the queried period never changes its lifetime amount. Unknown exposure remains the maximum of the reserved bound, higher observed amount and conservative booking. Booking alone does not settle uncertainty. Per-run limits continue to count lifetime exposure.

A deployment-wide $5 open-liability gate counts committed reserved and unknown external operations across all owners and periods, excluding finishing holds. At or above $5 it refuses a new live Start under deployment/owner policy locks before creating a run, consuming its preflight, replacing its parent or scheduling work. Existing in-flight meetings, Retry, resume and paid-receipt settlement retain their ordinary checks.

Authorization checks the prospective post-transfer ledger state. Add the new call's bound B and subtract a validated consumed hold allocation A only in scopes and periods that include that hold. Legacy transfers consume B; priced transfers consume their frozen allocation and release the unused portion. A prior-period hold cannot finance uncounted work today. Capture one timestamp for the financial check and stored authorization row, so a midnight transition cannot split those decisions.

A visual review pool's new allocation uses that same timestamp for funding, pool creation or refill, and the external operation check and row. Refilling a validated empty pool creates a new authorization period. A partially remaining pool and prior paid operations retain their original periods and identities.

Validated cache reads are booked at frozen ordinary input rates as a conservative upper bound: OpenAI's inclusive input count is charged once; Anthropic's read count is added to cache-miss input. This is not a provider invoice or measured cache price. Positive cache writes, unsupported TTL pricing and malformed or contradictory evidence remain unknown.

A complete bounded recognized provider error without usage or successful output can settle at zero while retaining its actual call count. Partial, malformed, timed-out, mixed usage/output errors and stream-error events remain uncertain. Successful searches settle once at their original authorized fixed fee, including when later content is fenced. Lost-worker outcomes supply no proof of successful settlement.

## Consequences

Period rollover partitions obligations rather than forgiving them. New Starts can stop at the liability threshold while already-authorized work keeps its accounting authority. Native boundary and transfer properties must preserve these rules through day/month changes, allocation release and late settlement.

Public research and visual features remain off. Broader terminal-hold release remains ordered at Fix21; this change adds no invoice command, tariff redesign or automatic external reconciliation.
