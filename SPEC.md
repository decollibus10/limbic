# LIMBIC — Endocrine Dispatch Layer: Spec

LIMBIC is a state layer that sits between Ember (the dispatcher) and the
agent fleet. It does not do work and it does not spawn anything. It keeps a
small set of hormone-like signals that rise and fall with what the fleet
actually experiences, and turns those signals into dispatch knobs: which
lane to prefer, how much parallelism is sane, how hard to retry, how much
novelty to chase, and when to stop starting new work and recover.

Core principle: **hormones are state that changes valuation, not rewards
themselves.** Dopamine does not record "that was good"; it changes how
much the next similar thing is worth chasing.

## The signals

Each hormone has a **level** (0–100), a **set point** it decays toward, a
**decay rate** per hour, and a **receptor sensitivity** (0.40–1.60) that
scales how strongly pulses land. Sensitivity is the tolerance mechanism:
the dream pass adapts it slowly, the way receptors desensitize.

| Signal | Set point | Rises on | Falls on | What it steers |
|---|---|---|---|---|
| dopamine | 50 | unexpected reward (actual − predicted), approvals | failures, time | seeking, novelty value |
| cortisol | 30 | failures, stalls, blockers, deadline pressure | successes, time | urgency, focus narrowing; ceiling = recovery |
| serotonin | 55 | steady completed work, approvals | failures | patience, retry persistence, plan-sticking |
| adrenaline | 10 | big opportunities, hard blockers | time (fast decay) | burst urgency |
| oxytocin | 50 | lanes landing, user approval | lane failures | trust — proven-lane preference |
| testosterone | 45 | big opportunities | time | risk appetite, parallelism cap |
| melatonin | 20 | stalls, long runs, night hours | time/rest | rest pressure; high = recovery |

**Per-task-class tolerance:** every success multiplies that task class's
dopamine payout factor by 0.82 (floor 0.25). The same win pays less the
fourth time than the first. This is the anti-reward-hacking rail: farming
trivial repeats stops being attractive, so seeking rotates toward novelty.
Tolerance washes out slowly with time away from the class.

**Per-lane trust:** oxytocin is global, but trust is also tracked per lane
(0–100). Landed work raises it, failures lower it, and `recommend` adds a
trust term scaled by global oxytocin.

## Event taxonomy

Ember (or a supervisor) logs outcomes with:

```
python3 endocrine.py event <type> [--lane X] [--task-class Y] [--value N] [--predicted N]
```

| Event | Meaning | Main pulses |
|---|---|---|
| `task_success` | a dispatched task landed | dopamine on surprise × tolerance, serotonin up, cortisol down, lane trust up |
| `lane_landed` | a lane's proof artifact landed | same family as task_success |
| `task_failure` | a task failed | cortisol up, dopamine/serotonin down |
| `lane_failed` | a lane died or was closed failed | cortisol up, lane trust down |
| `user_approval` | Christian approved / praised a result | oxytocin, serotonin, dopamine up |
| `stall` | no artifact movement inside the escalation window | cortisol up, melatonin up |
| `blocker` | hard blocker (tap, missing input, dead route) | adrenaline spike, cortisol up |
| `big_opportunity` | a high-value opening appeared | adrenaline spike, dopamine/testosterone up |

`--value` is the task's worth on the fleet's normal scale; `--predicted`
is what Ember expected before dispatch. Dopamine pays on the difference —
honest predictions are what make the signal mean anything.

Every event appends one JSON line to `events.jsonl` and updates
`hormones.json`. `tick` applies time decay toward set points using the
stored last-tick timestamp; `state` and `recommend` tick implicitly.

## Derived knobs

`endocrine.py state` prints levels plus the knobs a dispatcher reads:

- **parallelism_cap** (1–5): testosterone raises it, cortisol trims it.
- **retry_persistence** (1–6): serotonin + cortisol — patient, and more
  stubborn under pressure.
- **exploration_bonus**: dopamine above/below baseline, scaled.
- **urgency / seeking / risk_appetite**: normalized cortisol / dopamine /
  testosterone, for weighting and display.
- **lane_preference_order**: lanes sorted by trust.
- **recovery_mode**: ON when cortisol ≥ 85 or melatonin ≥ 75. While on,
  `recommend` subtracts a flat penalty from every candidate and prints a
  warning: finish or rest, don't spawn.

## Dispatch protocol (how Ember uses it)

1. **Before spawning lanes:** run `endocrine.py state` and
   `endocrine.py recommend candidates.json`. The candidate list is the
   tasks under consideration, each `{name, lane, task_class, value,
   novelty, effort}`. LIMBIC returns them scored and ranked with a one-line
   reason each.
2. **When a lane lands, blocks, stalls, or dies:** log the matching event
   with the value that was predicted at dispatch time.
3. **OBSERVE mode first (current mode):** recommendations are advisory.
   Ember may override any ranking, but the override and its reason are
   logged as a note in the run's own report, so the dream pass can see
   where the model disagreed with the dispatcher. LIMBIC never blocks a
   dispatch in Observe mode.
4. **Enforce mode** — where recovery mode actually suppresses new starts
   and rankings bind — begins only when Christian approves it explicitly.
   Until then, nothing in this folder can stop work; it can only advise.

## Dreaming (self-improvement)

`dream.py` is the daydream pass. It replays `events.jsonl` since the last
dream and retunes the engine the way sleep consolidates a brain:

- receptor sensitivities and set points move **at most ~3% of range per
  dream**, and never outside hard bounds (sensitivity 0.40–1.60; set
  points inside per-hormone safe bands);
- each dream writes a plain-language entry to `dream-journal.md`: what it
  replayed, what it tuned and why, and one proposed lesson;
- proposed lessons accumulate in `dream-lessons.md`; a lesson is marked
  **PROMOTED** only after appearing in 3 separate dreams — the same rule
  the swarm-lessons file uses;
- a dream **never** dispatches work, sends, spends, or changes anything
  outside this folder. It only adjusts how the fleet *feels* about work.

**Trigger design** (wiring is Ember's follow-up, not part of this build):
a dream is due when Christian has been inactive — no user message for a
set window (suggested: 45 minutes) — or overnight in the small hours.
Idle detection reads the last user-message timestamp; the dream job runs
`dream.py` once per idle window, never back-to-back. Manual runs are
always safe: `python3 dream.py [--dry-run]`.

## Modes (the LIMBIC layer)

A state is only a *disorder* when it has no dial and no off-switch.
Modes are fleet states named after human ones, each rebuilt as a state
machine with the three controls the original lacks: an **intensity
dial** (0–100), a **duration** (every mode auto-expires), and **hard
bounds** enforced in code. These are engineering states, not clinical
claims — "anxiety" here is a proactivity module, "mania" a railed
surge, and so on.

```
python3 endocrine.py mode list
python3 endocrine.py mode on <name> [--intensity 0-100] [--for 30m|2h|45s]
python3 endocrine.py mode off <name>
python3 endocrine.py persona list | switch <name> | off
```

Mode set-point offsets scale linearly with the dial and layer onto the
effective set points (base + persona + modes) that `tick` decays
toward. Every activation, switch-off, and auto-expiry appends an event
to `events.jsonl`. Modes compose where sensible; conflicts resolve by
priority — **lowpower > sentinel > auditor > anxiety > adhd > mania**
— and safety modes win outright: LOW POWER blocks MANIA activation,
switching LOW POWER on ends a running surge, and nothing overrides an
active mania cooldown. After any mode ends, its own reactivation
cooldown must elapse before it can be switched on again.

### ANXIETY — proactivity

The usage-anxiety fix: limits and deadlines are *felt in advance*
instead of arriving as a wall.

- **Input:** `event cliff_projected --task-class <label> --hours H
  --stakes S` registers a projected cliff (a usage limit, a deadline,
  a bill) in state.
- **Pre-signal:** registering a cliff immediately pre-raises cortisol
  by `proximity × stakes × 0.25 × (0.5 + dial)` — proximity is a
  log-scale curve over a 720-hour (30-day) horizon, 1.0 at the cliff
  falling to a 0.05 floor at the horizon (0.70 at 6h, 0.35 at 72h,
  0.22 at 1 week) — plus a small adrenaline pulse. The stress arrives *before* anything has failed.
- **Behavior:** while ANXIETY is on, `recommend` grows synthetic
  **pre-mortem candidates** — "pre-mortem: verify <label> before the
  cliff" — valued at `stakes × proximity × (0.4 + 0.6 × dial)`, so the
  closer and costlier the cliff, the higher verification work ranks.
- **Dial / duration:** intensity scales both the cortisol pre-rise and
  pre-mortem value. Default 60, default 2 h, max 8 h, cooldown 10 min.
  Also nudges the cortisol set point +10 × dial.

### ADHD — divergent mode + HYPERFOCUS

- **Divergent half:** exploration bonus +0.5 × dial, novelty weight
  ×(1 + 0.8 × dial), parallelism cap +1 at intensity ≥ 50, and
  task-slicing: candidates with effort ≤ 1 get +6 × dial, effort ≥ 3
  get −6 × dial.
- **HYPERFOCUS sub-state:** when a task class lands a surprise win
  (actual − predicted ≥ 15) while ADHD is on, the system locks on:
  that class gets +30 × dial in scoring and every other class −15 ×
  dial (switching away is penalized). The lock releases when a win in
  the locked class pays less than 2.0 dopamine (its payouts have
  decayed — the interesting part is over), or when ADHD is switched
  off or expires.
- **Dial / duration:** default 70, default 2 h, max 8 h, cooldown
  10 min. Dopamine set point +8 × dial.

### MANIA — SURGE (the railed one)

A manic episode with every rail the real thing lacks:

- **While on:** dopamine and testosterone set points pegged +35 ×
  dial, parallelism cap ×2 (ceiling rises 5 → 10). Faster, bigger,
  hungrier dispatch.
- **Duration:** default 30 min, **hard max 30 min** — `--for` can
  shorten, never extend.
- **Event budget:** 12 outcome events per surge; hitting the budget
  ends the surge early.
- **Cortisol ceiling still wins:** if cortisol reaches 85 mid-surge,
  the surge ends — the ceiling is not suspended for mania.
- **The crash is mandatory:** however the surge ends (expiry, budget,
  ceiling, manual off, LOW POWER override), melatonin spikes +30, a
  recovery cooldown as long as the max surge (30 min) begins, and
  recovery mode is enforced for its whole length. Mania cannot be
  reactivated during the cooldown.
- **Dial:** default intensity 80, cooldown 30 min.

### AUDITOR — the verification dial (OCD, useful)

- **Knob:** `verification_depth` — 1 pass at intensity 1–33, 2 at
  34–66, 3 at 67–100. (The AUDITOR *persona* adds a standing depth
  of 1; the two stack by max, capped at 3.)
- **Behavior:** a candidate is **high-stakes** if it carries
  `high_stakes: true` or value ≥ 50. A high-stakes candidate must show
  at least `verification_depth` independent verification passes in its
  `verification` field, or `recommend` scores it −10 per missing pass
  and says so in the reason line. Meeting the depth earns +2.
- **Dial / duration:** default 50, default 4 h, max 12 h, cooldown
  5 min.

### SENTINEL — paranoia, useful

- **Trust decay:** while on, trust gains are halved and trust losses
  are ×1.5 — trust is earned slowly and lost fast.
- **Unproven lanes:** a lane with no entry in the active trust table
  is scored as if its trust were 50 − 15 × dial instead of neutral 50.
- **Watchdog sensitivity:** stall events pulse cortisol ×(1 + dial)
  instead of ×1.
- **Dial / duration:** default 60, default 4 h, max 12 h, cooldown
  10 min. Cortisol set point +8 × dial.

### LOW POWER — conservation

- **Behavior:** `recommend` returns **exactly one** candidate — the
  single highest-value one — and the parallelism cap drops to 1. New
  parallel starts are suppressed. This is the "budget nearly gone"
  mode, and the fleet's safety mode: it wins every conflict (see
  priority above).
- **Dial / duration:** intensity is effectively the switch itself
  (default 100). Default 4 h, max 24 h, cooldown 5 min. Set points:
  melatonin +10, testosterone −20, dopamine −10 (× dial).

### Personas — one fleet, several baselines

`persona switch <name>` overlays a named profile. Each persona has
**its own set-point offsets** and **its own per-lane trust table**
(persisted in `personas.json`); trust earned under one persona never
leaks into another persona or into the base (no-persona) table, and
`recommend` reads whichever table is active. Starters:

| Persona | Baseline offsets | Character |
|---|---|---|
| HUNTER | dopamine +10, testosterone +15, cortisol −5 | seeking, risk-on |
| MONK | serotonin +15, cortisol −10, dopamine −5, melatonin +5 | patient, steady |
| AUDITOR | serotonin +10, cortisol +5, testosterone −10, verification depth 1 | verification-heavy |

## Pharmacology (the dosing layer)

`pharma.py` + `compounds.json` add simulated compounds the fleet can be
dosed with. Pure state math on the same tick clock: dose-response,
pharmacokinetics (a depot absorbs first-order into concentration, which
peaks and then eliminates by half-life, integrated in 0.25h substeps),
tolerance, dependence, and withdrawal. Effect strength is
`concentration × tolerance_factor`; acute effects land as drifts on the
tick, onset effects (spikes) land at dosing, and the consequences —
crash, rebound, craving, withdrawal — are accrued and released by the
tick itself. They are never optional and never applied by hand.

Dosing is an event (`endocrine.py event dose --compound caffeine
--amount 1`, or `pharma.py dose caffeine`); `endocrine.py state` shows
a COMPOUNDS table plus a one-line effect summary, and the knobs gain
`verification_capacity`, `decision_noise`, `fatigue_blocked`,
`cortisol_reactivity`, `surge_drain_multiplier`, `seeking_pressure`,
and `dream_pressure`. Withdrawal and discontinuation onsets are fired
by the pharma tick and logged to `events.jsonl` as `withdrawal` events,
like mode expiries.

| Compound | Targets | Half-life | Tolerance / dependence profile |
|---|---|---|---|
| caffeine | blocks the melatonin/fatigue signal at the receptor — fatigue cannot accumulate while it is up; mild adrenaline lift | 5h | tolerance ×0.93/dose (floor 0.40); dependence +0.14/dose; withdrawal (dep ≥ 0.25) = cortisol +5 onset, then 6h of cortisol/dopamine drift — the headache |
| focus (stimulant, adderall-class) | dopamine + adrenaline up, exploration down (hyperfocus-lite) | 3h | tolerance ×0.85/dose (floor 0.30) — fast; while concentration is high a crash debt accrues and is repaid on clearance as a dopamine dip **below** baseline, proportional to dose |
| sertraline (SSRI) | no acute effect; sustained concentration slowly raises the serotonin **set point** and blunts cortisol reactivity (positive cortisol pulses land ×0.65 at full adaptation) | 26h | modeled as adaptation, not dependence: set-point shift capped at +12, set point ceiling 68; stopping after a shift ≥ 3 = 48h of receptor-sensitivity noise (discontinuation) |
| melatonin | direct melatonin spike on dosing + drift while aboard; dream pressure now | 1h | tolerance ×0.95/dose; no dependence |
| alcohol | cortisol down, risk (testosterone) up, verification depth down, decision noise up | 1.2h | tolerance ×0.92/dose (floor 0.45); dependence +0.08/dose; a rebound debt accrues while drinking and is released after clearance as a cortisol **overshoot above baseline** — the hangxiety, which feeds the anxiety module; withdrawal 8h if dependence ≥ 0.35 |
| nicotine | sharp small dopamine spike per dose | 0.35h | tolerance ×0.80/dose (floor 0.25) and dependence +0.20/dose — both the fastest in the formulary; no separate withdrawal window: between doses, once concentration falls below the craving threshold, baseline dopamine sags in proportion to dependence (the craving loop, surfaced as `seeking_pressure`) |
| modafinil | melatonin/fatigue suppressed, **no** dopamine spike — clean wakefulness | 12h | tolerance ×0.98/dose (floor 0.70); dependence +0.02/dose — minimal |
| placebo | belief only: one random nudge of at most 1.5 points on one hormone at dosing, plus a note the dream journal can find | 0.5h | none — it is the control group every other compound is measured against |

**Interactions, in code:**

- **Stimulant × MANIA:** while a stimulant is aboard during a surge,
  the surge event budget drains at `surge_drain_multiplier`
  (1 + stimulant strength). The cortisol ceiling still ends the surge —
  it is checked after every event and is not modified by any compound.
- **Caffeine / modafinil × melatonin:** the fatigue receptor is
  contested — melatonin's upward drift and the blockers' suppression
  are netted by concentration-weighted strength, so the stronger
  concentration wins the signal.
- **Sertraline × everything:** the cortisol-reactivity multiplier is
  applied inside `pulse()` itself, so events, cliffs, and withdrawals
  all land softer while the adaptation persists.

**Rails:** per-compound concentration caps (a dose at the cap is
refused, a dose that would cross it is trimmed); dependence and
withdrawal are automatic state consequences, never opt-in; all level
effects clamp to 0–100 and sensitivities to 0.40–1.60, like everything
else in LIMBIC. Evidence: `demo/pharma_test.py` →
`demo/pharma-test-output.txt` (five behaviors + interactions, 21
checks, throwaway state).

## Nervous layer (nerve.py + reflexes.json)

The endocrine layer's sibling. Hormones are slow, broadcast, and about
**valuation** — they change how much things are worth over minutes to
hours. Nerves are fast, addressed, and about **reaction**: a signal
arrives, a pre-set reflex arc fires in the same pass, and the outcome
is filed where Ember reads it. **Nerves never decide.** They react
inside rules written down in `reflexes.json`, every firing is recorded
in `signals.jsonl`, and every arc is individually disable-able
(`nerve.py arcs disable <id>`; overrides live in the state dir's
`nerve-state.json`, so the shipped definitions stay auditable).

```
python3 nerve.py signal <type> [--source X] [--payload JSON]
python3 nerve.py run-arcs        # evaluate arcs against new signals
python3 nerve.py sense           # proprioception snapshot
python3 nerve.py arcs [list|enable <id>|disable <id>]
python3 nerve.py unfreeze        # lift a freeze_dispatch freeze
python3 nerve.py queue           # print reflex-queue.md
```

### Signal taxonomy

Signals append `{seq, ts, source, type, payload}` to `signals.jsonl`
in the active state dir. Reflex firings and cooldown suppressions are
appended to the same log (`reflex_fired` / `reflex_suppressed`), so
the bus is its own audit trail.

| Signal | Meaning |
|---|---|
| `lane_stall` | a lane produced no artifact movement inside its escalation window |
| `lane_landed` | a lane's proof artifact landed |
| `lane_blocked_tap` | a lane is blocked on Christian's tap (sign-in, trust prompt, approval) |
| `machine_online` / `machine_offline` | a fleet machine came up / went down |
| `mail_arrived` | new mail worth a look landed |
| `usage_moved` | a usage/limit gauge moved materially |
| `cortisol_ceiling` | cortisol crossed the recovery ceiling (85) |
| `deadline_near` | a deadline entered its warning window |
| `look_report` | sensory: one OBSBOT look completed — scene text, brightness, frame-diff in the payload |
| `person_present` / `person_absent` | sensory: the vision model saw / did not see a person in the room |
| `motion_detected` | sensory: frame differencing vs the previous look tripped (payload carries `after_hours`) |
| `room_lit` / `room_dark` | sensory: center-frame brightness above / below the lit threshold (40/255) |
| `listen_report` | sensory: one OBSBOT mic level sample — mean/peak dB in the payload |
| `sound_spike` | sensory: mic peak crossed −20 dBFS (payload carries `after_hours`) |
| `flipper_connected` / `flipper_absent` | attached limb: `flipper.py sense` found the Flipper Zero "Yiger" present / absent on Star Forge by live PnP enumeration (device facts in the payload, labeled with their last CLI-verification date) |

One signal also **pulses the endocrine layer**: `lane_blocked_tap`
fires the existing endocrine `blocker` event (adrenaline +18,
cortisol +6) — a tap-block is felt, not just filed. Other signal types
stay nerve-local in v1: Ember already logs endocrine outcome events at
dispatch time, and double-logging them from the bus would corrupt the
hormone bookkeeping.

### Reflex arcs (reflexes.json)

An arc is `{id, name, trigger_type, condition, action, cooldown_secs,
enabled}`. `condition` is null (match every signal of the type) or a
dict of payload checks — plain keys are equality, `min_<field>` /
`max_<field>` are numeric bounds. The action vocabulary is **fixed
for v1**:

| Action | What it does |
|---|---|
| `surface_tap` | queue item in `reflex-queue.md`, flagged PRIORITY |
| `escalate` | queue item flagged URGENT |
| `freeze_dispatch` | writes `freeze.json`; `endocrine.py recommend` refuses new starts and says why until `nerve.py unfreeze` |
| `log_only` | a `(note)` line in the queue — visible, not a work item |

Shipped arcs:

| Arc | Trigger | Action | Cooldown | Why |
|---|---|---|---|---|
| `tap-block-immediate` | `lane_blocked_tap` | surface_tap | 60s | the Dec 17 lesson: a lane sat blocked on a Trust dialog from 05:54 until a noon audit noticed — a tap surfaces in the same run, never buried |
| `cortisol-freeze` | `cortisol_ceiling` | freeze_dispatch | 900s | past the ceiling, new starts stop until a human-paced review lifts the freeze |
| `stall-watch` | `lane_stall` | escalate | 300s | a stall becomes urgent the moment it is signaled, not at the next audit |
| `machine-down` | `machine_offline` | log_only | 600s | machines sleep; the pattern is noted without paging anyone |
| `night-watch-motion` + `night-watch-sound` | `motion_detected` / `sound_spike` with `after_hours: true` | escalate | 900s | the night-watch arc (one logical arc, two entries — the engine matches one trigger type per arc): movement or a loud sound in Christian's room between 23:00 and 06:00 ET is the one sensory event surfaced URGENT immediately; daytime sense signals are logged and ignored |

Per-arc cooldowns are enforced against signal timestamps: a duplicate
signal inside the cooldown is recorded as `reflex_suppressed` and does
not re-fire the arc.

### Proprioception (`nerve.py sense`)

`sense` writes `proprioception.json` + a readable `proprioception.md`:
the body reporting where its own limbs are, **from on-disk records
only — no network probing in v1**, with one exception: the Flipper
RF limb is probed live through `flipper.py`'s own status route
(PnP enumeration over Star Forge SSH), because no on-disk record can
settle its presence. Limbs: the LIMBIC state itself
(event count, last tick, levels, recovery flag), heartbeat freshness
(`heartbeat.md`), the fleet claims board
(`~/workspace/fleet-ops/claims/ACTIVE.md`), the reflex queue, the
signal bus, and the Flipper Zero "Yiger" (connected / absent from the
live probe; **UNKNOWN** whenever Star Forge is unreachable — never a
guess). Anything the records don't support — machine last-seen
above all — is reported **UNKNOWN**, plainly.

### Eyes and ears (eyes.py + sense.py — the OBSBOT organ)

The fleet's sensory organ is Christian's OBSBOT Tiny 2 Lite on Star
Forge, wired in Dec 18. `eyes.py` (this folder, VM side) is the bridge;
`C:\Users\c10de\obsbot\sense.py` (Star Forge side) does the sensing.
The camera only opens inside Christian's interactive session, so each
look/listen runs sense.py there via the `ObsBotSense` one-shot
scheduled task (the Dec 17 pattern), triggered over SSH.

**A look** homes the camera, captures center / −60° / +60° frames at
tilt 0, and homes again (verified 0/0/0 in the report — the standing
rule). The center frame is described **on Star Forge** by the local
Ollama vision model (`qwen3-vl:8b`): person present?, lights on?, 2–3
factual lines. VM-side, the pulled center frame is differenced against
the previous look's reference thumbnail (a 160×90 grayscale derivative
— the only visual artifact kept anywhere) for motion. **A listen**
samples the OBSBOT mic through ffmpeg DirectShow for a short window
(default 10 s) and reduces it to mean/peak dB via `volumedetect`. The
temp WAV is deleted on Star Forge the moment levels are computed — v1
hears *levels only*: no retention, no transcription.

Signals out: `look_report` (always per look), `person_present` /
`person_absent`, `room_lit` / `room_dark` (center brightness vs
40/255), `motion_detected` (mean abs diff ≥ 6.0 and ≥ 2% of pixels
changed), `listen_report` (always per listen), `sound_spike` (peak ≥
−20 dBFS). Alert signals (`motion_detected`, `sound_spike`) carry an
`after_hours` stamp (23:00–06:00 ET) computed by the organ itself —
that stamp is what the night-watch arcs key on.

**What never leaves Star Forge:** raw video and raw audio. Frames are
pulled to the VM only as working copies for differencing and are
deleted when the look finishes; the vision description is computed on
Star Forge, so what travels is the derived signal set (text + numbers)
— the same privacy shape as the rest of the bus. Sensing only: no
recording retention, no streaming, no actuation — the organ reports,
the nerves react, Ember decides. Evidence: `demo/eyes-ears-test-output.txt`
(live look + listen, throwaway bus state).

### The v1 actuation boundary

Arcs **fire, record, set harness-internal flags, and surface** —
nothing more. A firing never restarts a lane, sends a message, spends,
or touches anything outside the state dir. Actuation beyond the
harness is Ember's job, triggered by reading `reflex-queue.md` (the
one binding exception is the freeze: `recommend` refuses while
`freeze.json` exists, and refusal is not a decision — it starts
nothing, it only declines to start). `endocrine.py state` shows the
open-item count as a `REFLEXES:` line. A faster always-on loop that
runs `run-arcs` on a cadence is a separate optional job — Ember wires
it; this layer is the engine it would call. Evidence:
`demo/nerve_test.py` → `demo/nerve-test-output.txt` (five checks,
throwaway state).

## Safety bounds (summary)

- Levels clamp to 0–100; sensitivities to 0.40–1.60; tolerance to
  0.25–1.00; set points to their per-hormone bands.
- Per-dream change is capped (~3% of range) — no single night rewires the
  system.
- Recovery mode is a signal, not a kill switch, until Christian approves
  Enforce mode.
- Modes: every mode auto-expires; MANIA is hard-capped at 30 minutes
  with a 12-event budget, a live cortisol ceiling, and a mandatory
  post-surge recovery cooldown of equal length; LOW POWER overrides
  MANIA in any conflict; persona trust tables are fully isolated from
  each other and from the base table.
- Nervous layer: arcs only fire inside the fixed v1 action vocabulary
  (surface_tap / freeze_dispatch / escalate / log_only), each with a
  cooldown, each individually disable-able; nerves react, they never
  decide, and no arc actuates anything outside the state dir.
- All state is local files in this folder; deleting `hormones.json`
  resets the fleet's "mood" to set points with no other effect.

## Deployment

LIMBIC runs as **one canonical state plus code satellites** (full record:
`DEPLOY.md`, Dec 18, 2026).

- **Canonical state:** the live `hormones.json` / `events.jsonl` on Ember's
  VM (`~/workspace/endocrine-harness/`) is the only true body. Nothing else
  is a source of hormone truth.
- **Satellites get code only** — the engine files plus a `SATELLITE.md`
  naming the machine's role. They sense and signal locally; anything that
  matters flows back to Ember through Ember's lanes, and **Ember commits
  it to the central state**. Satellites never write VM state directly and
  never fork the hormone state.
- **Scratch rule:** a satellite's local state dir is scratch/test only
  (smoke tests run under a throwaway `LIMBIC_STATE_DIR`, e.g.
  `scratch-smoke`) and must be labeled as such. Local levels on a
  satellite are never reported as the fleet's real mood.
- **Roster:** Star Forge (`C:\Users\c10de\limbic\` — senses/Hermes/heavy
  lanes) VERIFIED Dec 18, 2026; Mac (`/Users/moof/limbic\` — Claude
  lanes/browser) pending, device offline at deploy time; Linky
  (`C:\Users\cdecollibus2180\limbic\` — school/CAN) STAGED, deploys on
  next wake. Statuses live in `DEPLOY.md`, not here.
- **Attached limb — Flipper Zero "Yiger"** (Star Forge, USB/COM3):
  the fleet's RF limb. Senses: Sub-GHz receive, IR receive,
  NFC/RFID reads. Actuation is Christian's-own-devices-only and
  on-order: IR transmit, GPIO/UART bridge; rolling-code fobs are
  analyze-only. Bridge: `flipper.py status|sense`; presence is
  verified by live PnP enumeration over the Star Forge SSH route,
  and `sense` emits `flipper_connected` / `flipper_absent` nerve
  signals with the device facts as payload (device facts are
  labeled with their last CLI-verification date — enumeration
  proves presence tonight, it does not freshen firmware/storage
  facts). Registry row: DEPLOY.md, "Attached limbs".
