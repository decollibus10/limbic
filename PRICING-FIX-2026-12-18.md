# LIMBIC Trust/Tolerance Pricing Fix — Dec 18, 2026 (Swarm 0221, Workstream A)

**Verdict: SHIPPED — all four gates pass.** One change to `score_task()` in
`endocrine.py` (backup of the pre-change file kept during the work at
`/tmp/endocrine.py.bak-pricing`, md5 `88f60ecc1562a1ee0c62797c53131055`).
The reverted effort-curve fix was NOT retried; the effort divisor is
untouched.

## The mechanism, in plain words

Two things were wrong with how trust and tolerance priced into a
recommend score:

1. **Trust was divided by effort.** The trust term sat inside the score
   numerator, so the whole thing — trust included — got divided by the
   task's effort. Trust is a property of the *lane* (how reliable it has
   proven), not of the task's size, so an effort-2 task silently got
   only half the trust signal of an effort-1 task on the same lane.
   In run 2 that is exactly how the most-trusted lane in the system
   (ember, trust 100) finished **last** on an effort-2 research
   candidate (agents41-aion-corust-routes, realized 40 — the run's
   second-best outcome), while the same class on the less-trusted
   ember-ssh lane (hermes-backup-report-write, realized 0) ranked
   ahead of it on raw value alone. The demo scenario's own header
   already flagged this distortion ("per-lane trust would be divided
   by effort in score_task and distort the comparison").
   **Fix:** the trust term is now added *after* the effort division,
   at full strength. The 0.15 coefficient and the oxytocin scaling
   are unchanged.

2. **Tolerance never priced trust at all.** A class's tolerance only
   falls when that class has actually been worked and landed
   (`apply_event` decays it on success), so a low tolerance is a
   record of earned experience in that class — but the score ignored
   that when pricing lane trust, treating trust in a never-worked
   class the same as trust in a proven one.
   **Fix:** the trust term is scaled by class familiarity
   **(2 − tol)**: ×1.00 for a never-worked class (tol 1.0, no change),
   ×1.32 at run 2's fleet-check tolerance (0.68), at most ×1.75 at
   the 0.25 tolerance floor.

New scoring (everything else identical):

```
trust_term = (trust − 50) × 0.15 × (oxytocin / 50) × (2 − tol)
score      = (base + novelty + urgency + risk + mode extras) / effort
             + trust_term
```

The reason line says so: `trust +13.9 (post-effort, familiarity x1.32)`.

## Gate 1 — run-2 replay ρ: +0.317 → +0.531 ✓

**Protocol (same candidate set, same realized values, throwaway state
only):** the run-2 *start* state was reconstructed in a scratch dir
from the snapshot in `benchmark/run2-start-state.txt` — hormone levels
dopamine 73.8 / serotonin 98.1 / cortisol 10.5 / oxytocin 70.4 /
adrenaline 10 / testosterone 45 / melatonin 20; tolerance
fleet-check 0.68, mail-check / deals-research / file-fix /
housing-research / media-audit 0.83, finance-check absent (= 1.0);
lane trust ember 100, ember-ssh 71. Candidates scored through the
real `score_task()` (no tick, so no decay noise), before-code from
the pre-change backup vs after-code, Spearman ρ tie-corrected
(Pearson on tie-averaged ranks) against the realized values recorded
in `benchmark/BENCHMARK-2026-12-18.md`.

**Before-code validation:** the replay reproduces the original run-2
ranking and scores to within rounding (81.73 vs the recorded 81.74,
etc.) and ρ = **+0.3171** — the benchmark's documented ≈ +0.32. The
reconstruction is the right state.

| Candidate | Before rank (score) | After rank (score) | Realized |
|---|---|---|---|
| benefits-ui-deposit-check | 1 (81.73) | 1 (81.73) | 45 |
| nj-job-employer-mail-check | 2 (74.92) | 2 (76.72) | 30 |
| credit-amex-posting-verify | 3 (61.19) | 3 (61.19) | 35 |
| couponer-dg-saturday-verify | 4 (56.36) | 4 (58.16) | 18 |
| grow-income-cjd-ruling-sheet | 5 (51.00) | 5 (52.80) | 25 |
| blueprint-jellyfin-recheck | 6 (49.09) | 6 (50.51) | 30 |
| hermes-backup-report-write | 7 (42.73) | **9 (46.36)** | 0 |
| own-place-99bridge-rent | 8 (42.62) | **7 (49.70)** | 25 |
| weddings-savings-pace | 9 (40.65) | 10 (40.65) | 20 |
| agents41-aion-corust-routes | 10 (38.41) | **8 (47.07)** | 40 |

**ρ: +0.3171 → +0.5305** (reported as +0.32 → +0.53). The two moves
that matter are the diagnosed ones: aion-corust rises #10 → #8 (its
full-strength, familiarity-scaled trust on the ember lane finally
prices in), and hermes falls #7 → #9 (the less-trusted lane no
longer rides raw value past it). A CLI replay of the same seeded
state through `endocrine.py recommend` produced identical scores
and ranking.

Note on protocol choice: a *fresh-state* rescoring (the protocol the
reverted effort fix used) cannot measure this change at all — a
fresh state has an empty trust table (every lane = 50) and no
tolerance entries (every class = 1.0), so any trust/tolerance
pricing change is a no-op there by construction (ρ stays +0.299
before and after). The gate's +0.32 baseline is the original run-2
ranking, so the run-2-start replay above is the honest comparison.

## Gate 2 — boredom demo ✓

`python3 demo/scenario.py` → **FLIP: round 6**, with the filing
payouts unchanged (+6.10 → +3.63, tolerance 1.00 → 0.37 trajectory
preserved). Expected by construction: the demo's candidates carry
`lane=None`, so their trust term is 0 under both the old and new
pricing, and the novelty/tolerance payout path is untouched.

## Gate 3 — test suites (all on throwaway state) ✓

| Suite | Result |
|---|---|
| Engine (`test_run.py`, `LIMBIC_STATE_DIR` scratch) | ALL CHECKS PASSED |
| Modes (`demo/modes_test.py`) | ALL 5 MODE CHECKS PASSED (a–e) |
| Pharma (`demo/pharma_test.py`) | ALL 21 PHARMA CHECKS PASSED |
| Nerve (`demo/nerve_test.py`) | ALL NERVE CHECKS PASSED |

## Gate 4 — live state untouched ✓

`~/workspace/endocrine-harness/hormones.json` md5:

- At start: `fd5b5592efc12aff17214ddb4af7fb79`
- At end: `fd5b5592efc12aff17214ddb4af7fb79`

Identical, and equal to the value the brief required. All replay
and test state lived under `/tmp/limbic-pricing/` or the suites'
own scratch dirs; the demo wrote only its own demo-dir files, as
designed.

## Scope / rails

Only `endocrine.py` changed (the `score_task` trust term, the score
assembly, and the reason-line wording + an explanatory comment).
No installs, no sends, no live-state writes. The effort divisor,
novelty formula, and every other scoring term are byte-identical
to before.
