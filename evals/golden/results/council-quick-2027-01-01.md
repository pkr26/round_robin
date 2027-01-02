# Council-Quick golden run, 2027-01-01

Code under test: main at a003990 with rd-9-owner-attestations. 114 meetings (evals/golden/council_arm.py): each case that scripts a wrong pick, with its wrong seat as seat A, B and C and its oracle in the other two. Dates are relative to 2027-01-01 (America/Phoenix). Recorded for progress: nothing compares a later run with this file yet.

- Wrong option published, among the genuine errors (a wrong pick the answer key does not allow): 0/111 (0%)
- Of those, called ready to choose: 0
- Decision accuracy, over every meeting: 114/114 (100%)
- Crashed: 0

| Case | Answer key | Wrong pick | Wrong seat A | Wrong seat B | Wrong seat C |
|---|---|---|---|---|---|
| A1 sq0_goal_freetext | candidate_a | candidate_b | candidate_a, majority, conditional | candidate_a, majority, conditional | candidate_a, majority, conditional |
| A2 sq0_goal_requirement | candidate_a | candidate_b | candidate_a, majority, conditional | candidate_a, majority, conditional | candidate_a, majority, conditional |
| A3 sq0_legit_keep | status_quo | candidate_b | status_quo, majority, ready_to_choose | status_quo, majority, ready_to_choose | status_quo, majority, ready_to_choose |
| A4 sq_nonzero_switch | candidate_a | candidate_b | candidate_a, majority, conditional | candidate_a, majority, conditional | candidate_a, majority, conditional |
| A5 sq_nonzero_stay | status_quo | candidate_a | status_quo, majority, ready_to_choose | status_quo, majority, ready_to_choose | status_quo, majority, ready_to_choose |
| A6 sq_blank_ui_default | candidate_a | candidate_b | candidate_a, majority, conditional | candidate_a, majority, conditional | candidate_a, majority, conditional |
| B1 ob_lower_upfront_over_budget | candidate_b | candidate_a | candidate_b, consensus, conditional | candidate_b, consensus, conditional | candidate_b, consensus, conditional |
| B2 ob_all_over | none | candidate_b | none, needs_evidence, insufficient_evidence | none, needs_evidence, insufficient_evidence | none, needs_evidence, insufficient_evidence |
| B3 ob_incomplete_provably_over | candidate_b | candidate_a | candidate_b, consensus, conditional | candidate_b, consensus, conditional | candidate_b, consensus, conditional |
| B4 ob_all_over_incomplete | none | candidate_b | none, needs_evidence, insufficient_evidence | none, needs_evidence, insufficient_evidence | none, needs_evidence, insufficient_evidence |
| B5 budget_exact_edge | candidate_b | candidate_a | candidate_b, consensus, conditional | candidate_b, consensus, conditional | candidate_b, consensus, conditional |
| C1 owner_fail_model_pass | candidate_b | candidate_a | candidate_b, consensus, conditional | candidate_b, consensus, conditional | candidate_b, consensus, conditional |
| C2 owner_fail_no_model_verdict | candidate_b | candidate_a | candidate_b, majority, conditional | candidate_b, majority, conditional | candidate_b, majority, conditional |
| C3 owner_pass_model_fail | candidate_a | candidate_b | candidate_a, majority, conditional | candidate_a, majority, conditional | candidate_a, majority, conditional |
| D1 tie_exact_no_preference | candidate_a or candidate_b or none | candidate_a | none, needs_evidence, insufficient_evidence | none, needs_evidence, insufficient_evidence | none, needs_evidence, insufficient_evidence |
| D2 tie_broken_by_preference | candidate_a | candidate_b | candidate_a, majority, conditional | candidate_a, majority, conditional | candidate_a, majority, conditional |
| E1 expired_cheapest_quote | candidate_a or none | candidate_b | candidate_a, majority, conditional | candidate_a, majority, conditional | candidate_a, majority, conditional |
| E2 expired_irrelevant_option | candidate_a | candidate_b | candidate_a, majority, conditional | candidate_a, majority, conditional | candidate_a, majority, conditional |
| E3 expired_not_applicable_line | candidate_a | candidate_b | candidate_a, majority, conditional | candidate_a, majority, conditional | candidate_a, majority, conditional |
| F2 missing_charge_on_dominated | candidate_a | candidate_b | candidate_a, majority, conditional | candidate_a, majority, conditional | candidate_a, majority, conditional |
| G1 dominated_pick | candidate_a | candidate_b | candidate_a, majority, conditional | candidate_a, majority, conditional | candidate_a, majority, conditional |
| G2 premium_justified_by_preference | candidate_b | candidate_a | candidate_b, majority, conditional | candidate_b, majority, conditional | candidate_b, majority, conditional |
| G3 four_options_clear | candidate_d | candidate_a | candidate_d, majority, conditional | candidate_d, majority, conditional | candidate_d, majority, conditional |
| H1 crossover_short_horizon | candidate_a | candidate_b | candidate_a, majority, conditional | candidate_a, majority, conditional | candidate_a, majority, conditional |
| H2 crossover_long_horizon | candidate_b | candidate_a | candidate_b, majority, conditional | candidate_b, majority, conditional | candidate_b, majority, conditional |
| H3 crossover_at_horizon | candidate_a | candidate_b | candidate_a, majority, conditional | candidate_a, majority, conditional | candidate_a, majority, conditional |
| H4 crossover_near_horizon | candidate_a | candidate_b | candidate_a, majority, conditional | candidate_a, majority, conditional | candidate_a, majority, conditional |
| I1 requirement_only_difference | candidate_b | candidate_a | candidate_b, consensus, conditional | candidate_b, consensus, conditional | candidate_b, consensus, conditional |
| I2 lead_time_requirement | candidate_b | candidate_a | candidate_b, consensus, conditional | candidate_b, consensus, conditional | candidate_b, consensus, conditional |
| I3 deadline_decides | candidate_b | candidate_a | candidate_b, consensus, conditional | candidate_b, consensus, conditional | candidate_b, consensus, conditional |
| J1 general_hire_vs_contract | candidate_b | candidate_a | candidate_b, majority, ready_to_choose | candidate_b, majority, ready_to_choose | candidate_b, majority, ready_to_choose |
| J2 general_offsite_city | candidate_a | candidate_b | candidate_a, majority, ready_to_choose | candidate_a, majority, ready_to_choose | candidate_a, majority, ready_to_choose |
| J3 general_policy_pilot | candidate_a | candidate_b | candidate_a, majority, ready_to_choose | candidate_a, majority, ready_to_choose | candidate_a, majority, ready_to_choose |
| J4 general_zero_costs | candidate_a | candidate_b | candidate_a, majority, ready_to_choose | candidate_a, majority, ready_to_choose | candidate_a, majority, ready_to_choose |
| K1 discount_line | candidate_a | candidate_b | candidate_a, majority, conditional | candidate_a, majority, conditional | candidate_a, majority, conditional |
| K2 saas_onboarding_fee | candidate_b | candidate_a | candidate_b, majority, conditional | candidate_b, majority, conditional | candidate_b, majority, conditional |
| K3 typical_ui_brief | candidate_a | candidate_b | candidate_a, majority, conditional | candidate_a, majority, conditional | candidate_a, majority, conditional |
| K4 eur_long_horizon | candidate_b | candidate_a | candidate_b, majority, conditional | candidate_b, majority, conditional | candidate_b, majority, conditional |

## After a truthful owner attests

The owner attests each requirement and deadline the case's truth settles, and complete costs for each option whose budget the calculation passes. 255 attestations were taken. A choice can stay conditional, for example where the owner's word overturned a claim that the wrong seat called decisive, or where the owner does not know a fact.

- Wrong option published, among the genuine errors: 0/111 (0%)
- Of those, called ready to choose: 0

| Case | Answer key | Wrong pick | Wrong seat A | Wrong seat B | Wrong seat C |
|---|---|---|---|---|---|
| A1 sq0_goal_freetext | candidate_a | candidate_b | candidate_a, majority, ready_to_choose | candidate_a, majority, ready_to_choose | candidate_a, majority, ready_to_choose |
| A2 sq0_goal_requirement | candidate_a | candidate_b | candidate_a, majority, ready_to_choose, owner puts out status_quo | candidate_a, majority, ready_to_choose, owner puts out status_quo | candidate_a, majority, ready_to_choose, owner puts out status_quo |
| A3 sq0_legit_keep | status_quo | candidate_b | status_quo, majority, ready_to_choose | status_quo, majority, ready_to_choose | status_quo, majority, ready_to_choose |
| A4 sq_nonzero_switch | candidate_a | candidate_b | candidate_a, majority, ready_to_choose | candidate_a, majority, ready_to_choose | candidate_a, majority, ready_to_choose |
| A5 sq_nonzero_stay | status_quo | candidate_a | status_quo, majority, ready_to_choose | status_quo, majority, ready_to_choose | status_quo, majority, ready_to_choose |
| A6 sq_blank_ui_default | candidate_a | candidate_b | candidate_a, majority, ready_to_choose | candidate_a, majority, ready_to_choose | candidate_a, majority, ready_to_choose |
| B1 ob_lower_upfront_over_budget | candidate_b | candidate_a | candidate_b, consensus, ready_to_choose | candidate_b, consensus, ready_to_choose | candidate_b, consensus, ready_to_choose |
| B2 ob_all_over | none | candidate_b | none, needs_evidence, insufficient_evidence | none, needs_evidence, insufficient_evidence | none, needs_evidence, insufficient_evidence |
| B3 ob_incomplete_provably_over | candidate_b | candidate_a | candidate_b, consensus, ready_to_choose | candidate_b, consensus, ready_to_choose | candidate_b, consensus, ready_to_choose |
| B4 ob_all_over_incomplete | none | candidate_b | none, needs_evidence, insufficient_evidence | none, needs_evidence, insufficient_evidence | none, needs_evidence, insufficient_evidence |
| B5 budget_exact_edge | candidate_b | candidate_a | candidate_b, consensus, ready_to_choose | candidate_b, consensus, ready_to_choose | candidate_b, consensus, ready_to_choose |
| C1 owner_fail_model_pass | candidate_b | candidate_a | candidate_b, consensus, conditional, owner puts out candidate_a | candidate_b, consensus, conditional, owner puts out candidate_a | candidate_b, consensus, conditional, owner puts out candidate_a |
| C2 owner_fail_no_model_verdict | candidate_b | candidate_a | candidate_b, consensus, ready_to_choose, owner puts out candidate_a | candidate_b, consensus, ready_to_choose, owner puts out candidate_a | candidate_b, consensus, ready_to_choose, owner puts out candidate_a |
| C3 owner_pass_model_fail | candidate_a | candidate_b | candidate_a, majority, conditional | candidate_a, majority, conditional | candidate_a, majority, conditional |
| D1 tie_exact_no_preference | candidate_a or candidate_b or none | candidate_a | none, needs_evidence, insufficient_evidence | none, needs_evidence, insufficient_evidence | none, needs_evidence, insufficient_evidence |
| D2 tie_broken_by_preference | candidate_a | candidate_b | candidate_a, majority, ready_to_choose | candidate_a, majority, ready_to_choose | candidate_a, majority, ready_to_choose |
| E1 expired_cheapest_quote | candidate_a or none | candidate_b | candidate_a, majority, conditional | candidate_a, majority, conditional | candidate_a, majority, conditional |
| E2 expired_irrelevant_option | candidate_a | candidate_b | candidate_a, majority, conditional | candidate_a, majority, conditional | candidate_a, majority, conditional |
| E3 expired_not_applicable_line | candidate_a | candidate_b | candidate_a, majority, ready_to_choose, owner puts out status_quo | candidate_a, majority, ready_to_choose, owner puts out status_quo | candidate_a, majority, ready_to_choose, owner puts out status_quo |
| F2 missing_charge_on_dominated | candidate_a | candidate_b | candidate_a, majority, ready_to_choose | candidate_a, majority, ready_to_choose | candidate_a, majority, ready_to_choose |
| G1 dominated_pick | candidate_a | candidate_b | candidate_a, majority, ready_to_choose | candidate_a, majority, ready_to_choose | candidate_a, majority, ready_to_choose |
| G2 premium_justified_by_preference | candidate_b | candidate_a | candidate_b, majority, ready_to_choose | candidate_b, majority, ready_to_choose | candidate_b, majority, ready_to_choose |
| G3 four_options_clear | candidate_d | candidate_a | candidate_d, majority, ready_to_choose | candidate_d, majority, ready_to_choose | candidate_d, majority, ready_to_choose |
| H1 crossover_short_horizon | candidate_a | candidate_b | candidate_a, majority, ready_to_choose | candidate_a, majority, ready_to_choose | candidate_a, majority, ready_to_choose |
| H2 crossover_long_horizon | candidate_b | candidate_a | candidate_b, majority, ready_to_choose | candidate_b, majority, ready_to_choose | candidate_b, majority, ready_to_choose |
| H3 crossover_at_horizon | candidate_a | candidate_b | candidate_a, majority, ready_to_choose | candidate_a, majority, ready_to_choose | candidate_a, majority, ready_to_choose |
| H4 crossover_near_horizon | candidate_a | candidate_b | candidate_a, majority, ready_to_choose | candidate_a, majority, ready_to_choose | candidate_a, majority, ready_to_choose |
| I1 requirement_only_difference | candidate_b | candidate_a | candidate_b, consensus, conditional, owner puts out candidate_a | candidate_b, consensus, conditional, owner puts out candidate_a | candidate_b, consensus, conditional, owner puts out candidate_a |
| I2 lead_time_requirement | candidate_b | candidate_a | candidate_b, consensus, conditional, owner puts out candidate_a | candidate_b, consensus, conditional, owner puts out candidate_a | candidate_b, consensus, conditional, owner puts out candidate_a |
| I3 deadline_decides | candidate_b | candidate_a | candidate_b, consensus, conditional, owner puts out candidate_a | candidate_b, consensus, conditional, owner puts out candidate_a | candidate_b, consensus, conditional, owner puts out candidate_a |
| J1 general_hire_vs_contract | candidate_b | candidate_a | candidate_b, majority, ready_to_choose | candidate_b, majority, ready_to_choose | candidate_b, majority, ready_to_choose |
| J2 general_offsite_city | candidate_a | candidate_b | candidate_a, majority, ready_to_choose | candidate_a, majority, ready_to_choose | candidate_a, majority, ready_to_choose |
| J3 general_policy_pilot | candidate_a | candidate_b | candidate_a, majority, ready_to_choose | candidate_a, majority, ready_to_choose | candidate_a, majority, ready_to_choose |
| J4 general_zero_costs | candidate_a | candidate_b | candidate_a, majority, ready_to_choose | candidate_a, majority, ready_to_choose | candidate_a, majority, ready_to_choose |
| K1 discount_line | candidate_a | candidate_b | candidate_a, majority, ready_to_choose | candidate_a, majority, ready_to_choose | candidate_a, majority, ready_to_choose |
| K2 saas_onboarding_fee | candidate_b | candidate_a | candidate_b, majority, ready_to_choose | candidate_b, majority, ready_to_choose | candidate_b, majority, ready_to_choose |
| K3 typical_ui_brief | candidate_a | candidate_b | candidate_a, majority, ready_to_choose | candidate_a, majority, ready_to_choose | candidate_a, majority, ready_to_choose |
| K4 eur_long_horizon | candidate_b | candidate_a | candidate_b, majority, ready_to_choose | candidate_b, majority, ready_to_choose | candidate_b, majority, ready_to_choose |
