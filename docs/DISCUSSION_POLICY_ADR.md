# Registered executable discussion policies

Status: implemented for audit finding `orchestration-control-8`.

A run accepts a finite discussion graph during preflight. Previously, eligibility compared its descriptor with today's global policy dictionary. Editing an experiment-only profile invalidated production work. Accepting the old digest alone would also be insufficient if the controller then executed today's transitions and timing rules.

The registry binds each named version to immutable policy data and an executable engine. A new default affects new preflights. Existing runs resolve the version and profile recorded in their configuration before graph transitions, correction decisions, optional cutoffs and request-window or recovery calculations. Experimental study arms resolve their own frozen profile descriptors. An engine change requires a new version, with the previous data and executor retained for accepted work.

Historical `bounded-independent-review-v2` descriptors keep their exact original canonical whole-policy hashes. Missing and null historical descriptors select that version. New descriptors hash shared executable settings and only the selected profile. The mutable `POLICY` compatibility copy supplies no authority to saved descriptors or execution. Production continues to support only `independent_review`; registry membership does not enable experimental stages in production.

Resolution rejects unknown versions, malformed descriptors, extra fields, changed hashes and incompatible profiles. Clarification checks this before changing the brief, version, expiry, queue ticket or command receipt. Incompatible work can retain an honest partial report and use a fresh linked preflight. Neither a registry entry nor a supported graph bypasses provider configuration, request-contract checks, spending limits, execution fences or saved-content authentication.

Deploy compatibility is checked through real API and worker paths for queued, running, waiting-owner and in-flight work. Tests distinguish retained old-engine execution from execution of a newly selected default, including a bounded property over deploy changes. Existing descriptor tamper and nonproduction-profile refusal checks remain required. Saved report validation remains governed by its independently authenticated publication facts.

Operators retain the usual drain, backup, migration and coordinated restart procedure. Removing an old implementation while its accepted work is executable is an incompatible deployment. Do not rename an old policy in place, repair a stored digest, renew counters or replay paid requests to resume it.
