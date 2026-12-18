# LIMBIC — an endocrine dispatch layer for an agent fleet

LIMBIC gives an agent fleet something like a hormonal system. Not rewards —
**state that changes how much things are worth.** A fleet running LIMBIC
chases what has been surprisingly good, trusts lanes that keep landing,
gets stressed and narrows focus when work stalls, tires, rests, and —
overnight or whenever its human goes quiet — *dreams*: it replays the
day's outcomes and slowly retunes its own sensitivities.

It is a dispatch layer, not a worker. It never spawns, sends, or spends.
It advises the dispatcher (in our fleet: Ember) with scored, ranked,
explained recommendations — and it keeps receipts for every feeling.

## The hormone model

Seven signals. Each has a **level** (0–100), a **set point** it decays
toward, a **decay rate**, and a **receptor sensitivity** — the tolerance
mechanism, because receptors that adapt are what stop a reward system
from being farmed.

| Signal | Steers |
|---|---|
| **dopamine** | seeking. Pays out on *surprise* (actual − predicted), per task class, with tolerance: the same win pays less the fourth time. |
| **cortisol** | stress. Failures, stalls, blockers. Narrows focus; at the ceiling it flips the system into recovery mode. |
| **serotonin** | patience. Steady landed work. Plan-sticking and retry persistence. |
| **adrenaline** | the spike. Big opportunities, hard blockers. Decays in minutes. |
| **oxytocin** | trust. Lanes that land earn dispatch preference; approvals count double. |
| **testosterone** | risk appetite. Parallelism cap and swing size. |
| **melatonin** | fatigue. Stalls and long runs push it up; high melatonin means consolidate, don't start. |

Two anti-gaming rails are built in: **per-task-class tolerance** (repeat
wins pay out less, so farming trivial work stops being attractive) and
**bounded everything** (levels, sensitivities, and set points all live
inside hard ranges).

## How dispatch works

```bash
# see how the fleet feels, and the knobs that fall out of it
python3 endocrine.py state

# rank candidate work under the current state
python3 endocrine.py recommend candidates.json
# -> scored list, one-line reasoning per task

# log what happened (this is what moves the hormones)
python3 endocrine.py event task_success --lane hermes-sf \
    --task-class rea-probe --value 60 --predicted 25
python3 endocrine.py event stall --lane codex-sf --task-class swarm-build
python3 endocrine.py event user_approval
```

Candidates are JSON: `{name, lane, task_class, value, novelty, effort}`.
The dispatcher reads state + recommendations **before** spawning, and
logs an outcome event **when work lands, blocks, stalls, or dies**.

LIMBIC ships in **Observe mode**: recommendations are advisory and logged;
the dispatcher may override, with the reason logged. Enforce mode (where
recovery mode can actually suppress new starts) is a separate, explicit
decision by the fleet's owner. Full protocol: [SPEC.md](SPEC.md).

## Modes — states with a dial and an off-switch

A state is only a disorder without a dial and an off-switch. LIMBIC's
modes layer gives every state both — an intensity (0–100), a duration
(it always auto-expires), and hard bounds in code:

| Mode | What it does |
|---|---|
| **ANXIETY** | Proactivity. Projected cliffs (`event cliff_projected --hours H --stakes S`) pre-raise cortisol *before* anything fails, and `recommend` grows "pre-mortem: verify X before the cliff" candidates valued by stakes × proximity. Usage anxiety, solved by feeling the limit early. |
| **ADHD** | Exploration, novelty weight, and parallelism up; short tasks preferred. A surprise win locks **HYPERFOCUS** onto that task class until its payouts decay below the floor. |
| **MANIA** | The SURGE: set points pegged high, parallelism ×2 — hard-capped at 30 minutes, a 12-event budget, the cortisol ceiling still ends it, and expiry forces a melatonin-spike recovery cooldown. The crash is not optional. |
| **AUDITOR** | The verification dial: high-stakes candidates must show 1–3 independent verification passes or get scored down, with the reason printed. |
| **SENTINEL** | Paranoia, useful: trust earned slowly and lost fast, unproven lanes start distrusted, stalls weigh more. |
| **LOW POWER** | Conservation: `recommend` returns only the single highest-value candidate, parallelism drops to 1. Safety mode — wins every conflict, including ending a surge. |

**Personas** are switchable baselines — HUNTER (seeking/risk), MONK
(patient/steady), AUDITOR (verification-heavy) — each with its *own*
hormone offsets and its *own* per-lane trust table. Trust earned as
one persona never leaks into another.

```bash
python3 endocrine.py mode on anxiety --intensity 60 --for 2h
python3 endocrine.py event cliff_projected --task-class usage-limit --hours 6 --stakes 80
python3 endocrine.py persona switch hunter
python3 demo/modes_test.py   # all five behaviors, evidenced with numbers
```

## Pharmacology

Simulated compounds (`pharma.py` + `compounds.json`) — caffeine, a
stimulant, an SSRI, melatonin, alcohol, nicotine, modafinil, placebo —
with half-lives, tolerance, dependence, crashes, rebounds, craving, and
withdrawal, all computed on the tick. Dose with
`python3 endocrine.py event dose --compound caffeine`; evidence in
`demo/pharma-test-output.txt`.

## Dreaming

```bash
python3 dream.py            # one daydream pass
python3 dream.py --dry-run  # replay and report, change nothing
```

A dream replays `events.jsonl` since the last dream and retunes
sensitivities and set points — **at most ~3% of range per dream, never
outside safe bounds**. It writes a journal entry (`dream-journal.md`:
what it replayed, what it tuned and why) and proposes lessons
(`dream-lessons.md`). A lesson is **PROMOTED** to a standing rule only
after it appears in 3 separate dreams. Dreams never dispatch work or
touch anything outside this folder.

The intended trigger is idleness: when the human has been quiet for a
while, or overnight, the fleet daydreams once and consolidates.

## Interoception (`intero.py`)

The ANXIETY layer only feels cliffs someone registers by hand.
`intero.py` is the sense organ that registers them from real fleet
signals — no invented numbers; every value is read live from a named
source and cited in the output:

- **Muse weekly usage** — parsed live from `subscription-status
  status` (the subscription-status skill's data source): % of weekly
  limit used, reset date/time, additional-token bucket. Pace math
  (elapsed vs linear-expected, burn %/h) projects whether the limit
  is exhausted before the reset; the cliff is the projected
  exhaustion moment, or the reset itself if pace allows.
- **Codex pool windows** — parsed from `~/MEMORY.md` (next shared
  ChatGPT+Codex pool reset; ChatGPT Pro access end).
- **Dated cliff list** — the LIMBIC cliff-event batch table in
  `~/workspace/life-audit-2026-12-18/AUDIT.md`: label, deadline (ET)
  and stakes verbatim, hours-to recomputed against the run clock.

It emits standard `cliff_projected` events — the exact
`endocrine.py event cliff_projected --task-class <label> --hours H
--stakes S` shape `modes.register_cliff` already consumes; Codex
cliffs that also appear in the audit batch are emitted once, citing
both sources.

```bash
python3 intero.py            # dry run (default): prints would-fire events
python3 intero.py --emit     # fires them through endocrine.py
```

**Live emission is gated on Christian's approval.** The first run
(Dec 18, 2026) was a dry run only, against a throwaway state dir;
its output — 18 would-fire events with source, hours-to and stakes
each — is in `demo/interoception-dry-run.txt`, and live
`hormones.json` was verified untouched.

## Run the test

```bash
python3 test_run.py > test-output.txt
```

Starts from a fresh state, fires 15 scripted events (identical repeat
wins, one surprise win, failures, a stall, approvals), prints state and
recommendations before and after, then a dream dry-run. The captured
output in `test-output.txt` shows dopamine and cortisol moving, the
filing-class tolerance factor dropping below 1.00 after repeated wins,
and the recommendation ranking flipping. The test backs up and restores
any live state — it never pollutes the real history.

## Files

| File | What |
|---|---|
| `endocrine.py` | the engine — CLI + importable module (stdlib only) |
| `modes.py` | the MODES layer — mode/persona definitions and state logic |
| `dream.py` | the daydream pass |
| `SPEC.md` | dispatch protocol, event taxonomy, knobs, modes, safety bounds |
| `test_run.py` / `test-output.txt` | self-test and its captured evidence |
| `demo/modes_test.py` / `demo/modes-test-output.txt` | modes test (5 behaviors) and its evidence |
| `hormones.json` | live state (generated on first run) |
| `events.jsonl` | append-only event history (generated) |
| `personas.json` | persona baselines + per-persona trust (generated) |

## Versioning note

Runtime state is **not** versioned: `hormones.json`, `events.jsonl`,
`dream-journal.md`, `dream-lessons.md`, and `dream-state.json` are all in
`.gitignore`, because they are one fleet's lived experience, not the
program. The engine regenerates `hormones.json` at set points on first
run, so a fresh clone is runnable immediately. (`test-output.txt` *is*
tracked — it's the proof the dynamics work.)
