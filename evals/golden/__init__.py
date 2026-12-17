"""The golden briefs: 40 realistic owner briefs with answers fixed before any run (gap round, decision-quality.md section 2).

``cases.py`` holds the briefs and their oracles, ``legacy_arm.py`` runs them through the legacy pipeline, ``baseline.py``
records how today's legacy results differ from the gap round's and renders the results files, and ``results/`` keeps the
scored runs. Run the suite with ``uv run python -m evals.golden``: ``--check`` fails unless a fresh run passes rd-1's
acceptance and reproduces the newest results file, both its outcomes and its text, and ``--write`` records a new one.
"""
