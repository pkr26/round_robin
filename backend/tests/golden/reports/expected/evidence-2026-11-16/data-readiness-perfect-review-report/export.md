# Historical runtime report of 2026\-11\-16

Saved report report\_ready\_probe | version 1 | event cutoff 2

Provider-supported decision brief; scope and caveats remain applicable.

Execution: completed
Decision readiness at assessment: conditional
Historical assessment. The valuation date was not recorded.

## Recommendation
Preferred option: Fully itemized supplier 0 (option\_0).
Choose the fully itemized supplier\.

Conditions:
- Essential dependency remains unverified: All applicable cost components for Fully itemized supplier 0 must be supplied and current\.

## Readiness basis
- Essential dependency remains unverified: All applicable cost components for Fully itemized supplier 0 must be supplied and current\.

## Reasons
- Comparable cost uses bounded Decimal calculations from this run's supplied inputs\.

## Essential dependencies
- All applicable cost components for Fully itemized supplier 0 must be supplied and current\.
Assessment: unverified. Basis: calc\_aaf4be1b730495a07f0dd33efa6bba1777729bc5b7e46f493b21a0d46bc36084, evidence\_e6b1a27b79b2af2ce24d70b55eea8b2c3ed3818e.

## Option ordering and sensitivity
{"cost_comparison_blocker": null, "cost_frontier_option_ids": [], "dominated_option_ids": [], "failed_option_ids": [], "limitations": [], "preference_order": [], "sensitivity": [], "tied_lowest_cost_option_ids": [], "unresolved_option_ids": []}

## Option comparison
### Fully itemized supplier 0 (preferred option)
All-in total: 100\.00 USD over 12 months.
Known subtotal: 100\.00 USD. Missing: none recorded.
- requirement\_server\_budget: pass. Checked 12\-month cost 100\.00 USD lte 1000 USD\. Basis: calc\_aaf4be1b730495a07f0dd33efa6bba1777729bc5b7e46f493b21a0d46bc36084. Method: deterministic\_calculation. Assessor: offline fixture.
Entered costs are arithmetic inputs, not independently verified supplier facts\.

### Fully itemized supplier 1
All-in total: 100\.00 USD over 12 months.
Known subtotal: 100\.00 USD. Missing: none recorded.
- requirement\_server\_budget: pass. Checked 12\-month cost 100\.00 USD lte 1000 USD\. Basis: calc\_5da285454d479b3339e162d036a5e4d0f53048e8cb387f95734a0bff5588c54d. Method: deterministic\_calculation. Assessor: offline fixture.
Entered costs are arithmetic inputs, not independently verified supplier facts\.

## Decisive tradeoff
Consider upfront commitment, ongoing costs and the hard requirements; lowest known subtotal alone cannot establish the best choice\.

## Largest uncertainty
Essential dependency remains unverified: All applicable cost components for Fully itemized supplier 0 must be supplied and current\.

## What would change the answer
Correct a decisive cost or requirement in a linked follow\-up and recompute the comparison\.

## Next action
Inspect the cited supporting evidence and principal caveats before recording your choice\.

## Calculations
### Fully itemized supplier 0: 12\-month cost
Calculation calc\_aaf4be1b730495a07f0dd33efa6bba1777729bc5b7e46f493b21a0d46bc36084
100 × 1 = 100\.00 USD
Rounding: USD cents, ROUND\_HALF\_EVEN \(after exact component arithmetic\)
- upfront: 100 USD (reference evidence\_e6b1a27b79b2af2ce24d70b55eea8b2c3ed3818e)

### Fully itemized supplier 1: 12\-month cost
Calculation calc\_5da285454d479b3339e162d036a5e4d0f53048e8cb387f95734a0bff5588c54d
100 × 1 = 100\.00 USD
Rounding: USD cents, ROUND\_HALF\_EVEN \(after exact component arithmetic\)
- upfront: 100 USD (reference evidence\_d5a9376e9afb8ad8875888e73986b2644051e0f4)

## Exact stored evidence
## Coverage and usage
openai - proposal: succeeded. Actual saved stage coverage\.
anthropic - proposal: succeeded. Actual saved stage coverage\.
google - proposal: succeeded. Actual saved stage coverage\.
openai - synthesis: succeeded. Actual saved stage coverage\.
google - audit: succeeded. Actual saved stage coverage\.
Usage: reported. Provider requests: 5. Confirmed cost: 0 USD. Conservative exposure: 0 USD.
Stopping reason: all\_stages\_completed
