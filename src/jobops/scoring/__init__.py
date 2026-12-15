"""Scoring: the rule-based pre-score per posting and profile (JOB-38).

``jobops.scoring.rules`` holds the pure rules; ``jobops.scoring.prescore`` stores the
results in ``prescore`` and decides what needs scoring. ``jobops.scoring.agent`` defines
and stores the score a language model gives (M4, JOB-43).
"""
