# LIMBIC cold bug hunt — findings (goldfish review, 2026-12-18)

Scope: endocrine.py, modes.py, pharma.py, nerve.py, eyes.py, dream.py,
demo/*.py, test_run.py, judged against SPEC.md. The known/fixed
nerve.py `cmd_unfreeze`/`--source` defect is NOT re-reported.

Method / evidence note: every finding below is a deterministic code-path
proof — the exact triggering input, the unguarded line it reaches, and
the Python semantics that make the outcome unavoidable — with file:line
citations verified by direct reads. Live state was never touched
(`hormones.json` / `events.jsonl` in this folder were only read).
Runtime reproductions were not executed in this pass: an
execution-risk block on this directory's code was raised mid-audit, so
findings rest on static proof, not on observed run output. Each
finding names the throwaway-state command
(`LIMBIC_STATE_DIR=/tmp/limbic-bughunt …`) that will confirm it in one
run when execution is cleared.

Severity counts: critical 0 · high 5 · medium 9 · low 7 (21 findings)

| ID | file:line | Sev | Cat | Finding + evidence |
|---|---|---|---|---|
| F-01 | pharma.py:509-518 (tick) vs pharma.py:~381 (`ph["last_tick"] = …` in apply_pharma_tick) | high | d/b | **Standalone `pharma.py tick` (no hours) double-counts time forever.** It computes elapsed hours from the *top-level* `state["last_tick"]` — endocrine's field — but `apply_pharma_tick` only ever writes `ph["last_tick"]` (the pharma sub-state), and nothing in pharma.py's main updates the top-level field. Deterministic proof: run `LIMBIC_STATE_DIR=/tmp/limbic-bughunt python3 pharma.py tick` twice in a row; the second run recomputes the *same* elapsed interval from the unchanged top-level `last_tick` and re-applies PK decay, drifts, crash/rebound release and dependence decay for that interval again. The field it reads is a dead store for its own writes. No demo test calls pharma.py's CLI at all (see blind spots), so nothing catches this. |
| F-02 | nerve.py:363-370 (cmd_unfreeze); nerve.py:~270-280 (fire_arc freeze write) | high | b/e | **A corrupt/partial freeze.json makes dispatch un-unfreezable.** `fire_arc` writes freeze.json with a plain `open(…, "w")` + `json.dump` (non-atomic: a crash/kill mid-write leaves an empty or truncated file). `endocrine.py cmd_recommend` (endocrine.py:686-695) defensively catches `JSONDecodeError` on that file — but `cmd_unfreeze`, the *only* tool that lifts a freeze, does a bare `json.load(fh)` with no try/except. Trigger: truncate freeze.json in a throwaway dir, then `LIMBIC_STATE_DIR=/tmp/limbic-bughunt python3 nerve.py unfreeze` → uncaught `JSONDecodeError` traceback, freeze file still present, recommend still refuses (exit 3). The recovery path fails on exactly the corruption the writer can produce. |
| F-03 | endocrine.py:148-154 (save_state), modes.py:save_personas (~same `.tmp`+`os.replace` pattern), pharma.py:470-476 (_save_state), nerve.py:save_nerve_state | high | b | **No locking anywhere; fixed shared `.tmp` name + load→modify→save races lose events.** Every saver writes the *same* path `STATE_PATH + ".tmp"`: two concurrent writers truncate/write each other's temp file, and `os.replace` can publish the other writer's half-written content. Independently, the whole design is read-modify-write with no lock: two concurrent `endocrine.py event …` processes both load the same state, each adds its own pulse and sets `event_count += 1`, last save wins — one event's hormone/trust/tolerance changes are silently lost while *both* events are appended to events.jsonl, so the log and the state permanently diverge. SPEC's deployment model is exactly concurrent supervisors logging events. Confirm: fire 20 parallel `event task_success` against one throwaway dir; event_count and tolerance will reflect fewer than 20. |
| F-04 | endocrine.py:128-145 (load_state); modes.py:load_personas; nerve.py:load_nerve_state / read_signals; dream.py:load_dream_state / read_new_events; pharma.py:_load_state | high | b/e | **Missing file is handled; empty/corrupt file crashes every command with a raw traceback.** `load_state` only special-cases `os.path.exists == False`; a 0-byte or truncated hormones.json (the residue of F-03's temp-file race, a killed writer, or a full disk) raises uncaught `json.JSONDecodeError` from `json.load`. Same bare `json.load` pattern in personas, nerve-state, signals (one partial last line kills `read_signals` and therefore `run-arcs`/`sense`), dream-state and the dream event replay. There is no quarantine/backup/reset path despite SPEC framing deletion of hormones.json as the reset mechanism. Also, `load_state`'s migration only setdefaults the modes keys — a JSON-valid but partial state (`{}`) then dies later with `KeyError` on `state["hormones"]` / `state["lane_trust"]` / `state["event_count"]` (trust_table, cmd_state), which are never migrated. Trigger: `printf '' > $LIMBIC_STATE_DIR/hormones.json; python3 endocrine.py state` → traceback, exit 1. |
| F-05 | endocrine.py:~707-716 (LOW POWER branch of cmd_recommend) | high | c | **`recommend` crashes on an empty candidate list while LOW POWER is on.** The branch does `max(scored, …)` with no emptiness check; with `[]` candidates, no live cliffs (no pre-mortems) and lowpower active, `scored == []` and `max([])` raises `ValueError`, uncaught → traceback. Trigger: `mode on lowpower`, then `echo '[]' \| python3 endocrine.py recommend` in a throwaway dir. (Without lowpower the same empty input exits 0 printing nothing — a silent no-op success, see F-14.) SPEC defines LOW POWER as the safety mode; it is the worst place for recommend to crash. |
| F-06 | endocrine.py: main argparse (`--value/--predicted/--hours/--stakes/--amount/--intensity`, all `type=float`); endocrine.py:clamp (~L95); modes.py:activate_mode; pharma.py:dose amount clamp | high | c | **NaN/Inf are accepted everywhere and `clamp` converts NaN to the maximum.** No `math.isfinite` check exists in any module. Python semantics: `min(100.0, nan)` returns `100.0` (NaN comparisons are False), so `clamp(nan, 0, 100) == 100`. Consequences by entry point: `event task_success --value nan` drives the dopamine pulse computation with NaN and clamps the level to 100; `event dose --amount nan` becomes a maximum (3.0) dose in pharma.dose's `clamp(amount, 0.1, 3.0)`; `mode on X --intensity nan` activates at intensity 100. `--value inf` is stored into events.jsonl by `json.dumps` as the non-standard literal `Infinity`, which strict JSON parsers outside Python reject. Trigger (any one): `python3 endocrine.py event user_approval --value nan` in a throwaway dir, then `state`. |
| F-07 | endocrine.py:cmd_persona (~L790-800, switch-unknown path); endocrine.py:cmd_event (~L600-615, ValueError path) | medium | b/e | **Failed commands log events they never save state for.** Both handlers call `apply_tick(state)` first; apply_tick *immediately appends* mode_expired and pharma-withdrawal records to events.jsonl via `log_event` (endocrine.py:apply_tick). But the unknown-persona path returns 2 **without** `save_state`, and cmd_event's dose-refusal path returns 2 **without** `save_state` (cmd_mode's failure paths, by contrast, do save). Result: events.jsonl claims an expiry/withdrawal happened while hormones.json still shows the mode active / old levels — the two state files contradict each other after any refused dose or mistyped persona. Trigger: active mode about to expire + `persona switch nobody` in a throwaway dir; diff events.jsonl against hormones.json. |
| F-08 | dream.py:36-40 (DREAM_STATE/JOURNAL/LESSONS hardcoded to HERE); dream.py:read_new_events / dream() watermark update | medium | b/d | **dream.py ignores LIMBIC_STATE_DIR for its own files, and its watermark silently loses events after log truncation.** Journal, lessons and dream-state.json are always written into the live harness folder even for a throwaway-state run — a test or secondary-state dream mutates the real journal and advances the real watermark. Worse, consumption is positional: `lines[consumed:]`. If events.jsonl is ever rotated/truncated/replaced with a shorter file (exactly what test_run.py does to the live log, see F-19), `consumed > len(lines)` yields `[]` forever until the new log grows past the old count; every event in between is silently never replayed, with no error. |
| F-09 | nerve.py:cmd_signal + endocrine_pulse (~L215-235); nerve.py:condition_matches (~L185-200) | medium | a/c/e | **Non-object `--payload` JSON is accepted at signal time and crashes run-arcs later.** `cmd_signal` only checks that `--payload` *parses*, not that it is a dict. `--payload '[1,2]'` or `'5'` is stored; `endocrine_pulse` survives it (blanket `except Exception`), but in `run-arcs`, `condition_matches` calls `payload.get(...)` for any arc with a dict condition (both night-watch arcs) → `AttributeError` on a list/int payload, killing the whole run-arcs pass mid-log and leaving `processed_seq` unsaved, so the poisoned signal re-crashes every subsequent run. Trigger: `nerve.py signal motion_detected --payload '[1]'` then `nerve.py run-arcs` in a throwaway dir. Related: `condition_matches` also does unguarded `float(got)` — a `min_`/`max_` condition meeting a non-numeric payload value raises ValueError the same way (no shipped arc uses min_/max_, so that half is latent). |
| F-10 | nerve.py:~355-358 (cmd_run_arcs tail); nerve.py:append_signal (~L140-150) | medium | b | **run-arcs can permanently skip a live signal, and seq numbers can duplicate.** `append_signal` derives `seq` by counting lines, then appending — two concurrent `nerve.py signal` processes get the same seq. And `cmd_run_arcs` finishes with `processed_seq = len(read_signals())` re-read *after* processing: a real signal appended by another process during the run is counted in that length and marked processed without ever being evaluated against any arc. SPEC's audit model (`seq == line number`, processed watermark) assumes a single writer that the CLI does not enforce. |
| F-11 | endocrine.py:score_task (~L520-540); endocrine.py:cmd_recommend file/stdin load (~L697-702) | medium | a/c | **Candidate input is trusted blindly.** `cmd_recommend` accepts any JSON: a top-level *object* (single candidate, a plausible user error) is iterated as its keys, and `score_task` then calls `.get` on a string → AttributeError traceback; a list entry that isn't an object crashes the same way. Inside score_task: `float(task.get("value"))` on `null`/non-numeric strings raises; `effort` is only guarded against 0 (`float(...) or 1.0`) — a **negative** effort passes through and *divides* the score by a negative number, silently inverting that candidate's ranking instead of being rejected. No validation error, no exit-2 path, for any of these. |
| F-12 | modes.py:activate_mode (minutes handling); endocrine.py:parse_duration (~L730-745) | medium | a/c/d | **Durations are unvalidated: garbage crashes, non-positive durations activate already-dead modes.** `parse_duration("abc")`, `"10x"`, `"m"` or `""` → `float('')`/`float('abc')` ValueError, uncaught in cmd_mode → traceback. `--for 0` or `--for -5m` parses fine: `minutes = min(-5, max_minutes)` stays −5, the mode is announced "ON … for -5 min" with `expires_at` in the past, and only the *next* command's tick notices. `--for nan` reaches `timedelta(minutes=nan)` → ValueError crash inside activate_mode, after apply_tick has already logged expiry events (compounds F-07). No lower bound or finiteness check exists in either function. |
| F-13 | endocrine.py:apply_event cliff_projected branch (~L435-455); modes.py:register_cliff / cliff_proximity / live_cliffs | medium | c | **Negative/past cliffs pay the maximum cortisol pulse and are then instantly pruned.** `--hours -10` is accepted (`type=float`, no range check despite the `--stakes` help text implying 0-100 bounds, which are also unenforced). `cliff_proximity(-10)` clamps to 1.0 (maximum), so a cliff *in the past* pre-raises cortisol at full `stakes × 0.25 × amp` strength — then `live_cliffs` computes negative remaining hours and `prune_cliffs` deletes it on the next tick, so the pre-mortem that should justify the pulse never appears in recommend. Negative stakes invert the effect (cortisol *down* from a "cliff"). Trigger: `event cliff_projected --task-class x --hours -10 --stakes 80` in a throwaway dir; compare cortisol delta vs `--hours 1`. |
| F-14 | endocrine.py:cmd_state event_count print (~L668); endocrine.py:log_event call sites | medium | e/b | **`state`'s "events logged: N" undercounts events.jsonl by construction.** `event_count` is incremented only inside `apply_event`. But `log_event` is also called — without incrementing — for mode_on/mode_off (cmd_mode), persona_switch (cmd_persona), mode_expired and pharma withdrawal onsets (apply_tick), and blocker events originating from nerve.py's endocrine_pulse. After any of those, the printed count and the actual line count of events.jsonl disagree, and the count is presented as the log's size. It is a display lie that also makes eyeball-verification of F-03/F-07 divergence harder. |
| F-15 | pharma.py:dose (~L150-160, amount clamp + refusal ordering); pharma.py:main dose branch (496-503) | medium | c/e | **Standalone pharma dosing silently rewrites bad amounts and leaves no event record.** `amount = clamp(float(amount), 0.1, 3.0)`: a negative or zero amount (e.g. `--amount -5`, which argparse passes through) is silently converted into a real 0.1 dose — doses_taken increments, tolerance and dependence are charged — instead of being refused. And unlike the endocrine path, `pharma.py dose` never appends a dose record to events.jsonl (main saves state and prints notes only), although SPEC §Pharmacology states "Dosing is an event"; the dream pass, which replays events.jsonl, therefore never sees standalone doses. |
| F-16 | modes.py:mode_context (~L235-250); endocrine.py:derived_knobs / cmd_recommend lowpower check (L712) | low | c | **Intensity 0 modes still exert their hard effects.** `activate_mode` clamps intensity into [0,100] and accepts 0. An AUDITOR entry at intensity 0 is in `active_modes`, and mode_context computes depth `1 + (inten>=34) + (inten>=67)` = **1** — verification penalties apply at dial 0, though SPEC's table starts at "1 pass at intensity 1–33". A MANIA entry at intensity 0 still doubles the parallelism cap and raises its ceiling to 10 in derived_knobs (cap logic keys on presence, not factor), and a LOW POWER entry at intensity 0 still triggers recommend's single-candidate branch (its check is `is not None` on a 0.0 value). The dial's zero is not zero. |
| F-17 | pharma.py:apply_pharma_tick, discontinuation-noise block (after the substep loop, ~L360-375) | low | c/d | **Sertraline discontinuation noise is per-*call*, not per-*hour*.** The substep loop integrates PK at 0.25h granularity, but the noise block runs once per `apply_pharma_tick` invocation: it multiplies one hormone's sensitivity by 1.10/0.90 exactly once and decrements `discontinuation_hours_left` by the full `hours`. So one 48h tick applies 1 noise step; forty-eight 1h ticks apply 48 (sensitivity pinned at a clamp bound long before the window ends). Same total simulated time, wildly different state — tick granularity is an observable input, contradicting SPEC's "48h of receptor-sensitivity noise". pharma_test (d4) only asserts *some* noise appeared, so it cannot catch this. |
| F-18 | eyes.py:wait_for_result (~L115-135); eyes.py:run / main (~L215-250); eyes.py:now_iso / triggered_at | low | d/e | **eyes.py: three honesty/robustness defects.** (1) `wait_for_result` compares `datetime.fromisoformat(result["ts"]) >= triggered_at` where `triggered_at` is timezone-*aware*; nothing normalises a naive `ts` from Star Forge (nerve.py's heartbeat reader explicitly fixes naive stamps — eyes.py doesn't), so a naive stamp raises TypeError mid-poll instead of retrying, and the `try` there has only a `finally` (temp-file cleanup), no retry-on-bad-JSON either: a sense_result.json read while it is still being written crashes the look outright rather than waiting for the next poll. (2) `run()` returns success unconditionally: if `result["errors"]` is non-empty, or captures/audio are missing so **zero** signals are built, main still exits 0 — a failed sense is indistinguishable from a quiet room. (3) A failed frame pull is folded into the look_report payload as a note while the command still exits 0 and emits the remaining signals as if the look succeeded. |
| F-19 | test_run.py:main (backup/restore block) | low | f/b | **The self-test gambles the live state it claims to protect.** Unlike the demo tests, test_run.py operates on the harness folder itself: it moves live hormones.json/events.jsonl to `.testbak`, runs against live paths, and restores in a `finally`. A SIGKILL, power loss or VM death mid-run skips the finally — live state is left deleted with the only copy in `hormones.json.testbak`, and the next real command silently starts from default set points. The `finally` also deletes any hormones.json/events.jsonl present before restoring, so a crash *during restore* can lose both copies. |
| F-20 | nerve.py:endocrine_pulse (~L215-235); nerve.py:cmd_signal | low | e | **The one endocrine pulse the nerve layer promises can fail silently.** `endocrine_pulse` catches `Exception` and returns a failure string; cmd_signal prints it but still exits 0. If hormones.json is corrupt (F-04) or endocrine import fails, a `lane_blocked_tap` — the signal SPEC says "is felt, not just filed" via the blocker event (+18 adrenaline/+6 cortisol) — is logged with no pulse and a success exit code, so a caller chaining on exit status believes the full contract happened. The failure is demoted to a substring of stdout. |
| F-21 | endocrine.py / modes.py / pharma.py: `datetime.fromisoformat(state["last_tick"])` and modes.parse_ts comparisons (apply_tick; mania_cooldown_active; process_expiries; live_cliffs) | low | d | **Timezone-naive timestamps in state crash the tick.** All writers in-repo emit aware UTC stamps, but no reader normalises: a state file whose `last_tick`, a mode's `expires_at`/`cooldown_until`, or a cliff's `registered_at` lacks an offset (hand edit, older/other writer, restore from a tool that strips offsets) makes `(aware_at − naive_last)` or `at >= exp` raise `TypeError: can't compare offset-naive and offset-aware datetimes` — inside apply_tick, i.e. inside *every* endocrine command. nerve.py's `parse_ts` has the same shape and its sense heartbeat path shows the intended fix (`ts.replace(tzinfo=timezone.utc)`), which the endocrine/modes readers never apply. Latent (needs an out-of-band writer), hence low. |

## Argparse audit (category a) — clean bills

Checked every handler's `args.*` reads against its parser, in full:
endocrine (tick/event/state/recommend/mode/persona), pharma
(dose/compounds/tick), nerve (signal/run-arcs/sense/unfreeze/queue/arcs),
eyes (look/listen/sense), dream (--dry-run), and the demo scripts' own
parsers. **No missing-attribute or wrong-dest defects remain** in the
class of the fixed nerve.py `--source` bug: nerve's unfreeze subparser
does define `--source` (nerve.py main) and cmd_unfreeze reads exactly
that; endocrine's cmd_event reads hours/stakes/compound/amount via
`getattr` for fields its parser does define; pharma's dose reads only
`compound`/`amount`, both defined. The CLI-surface defects that do
exist are validation-shaped, not dest-shaped: optional positionals
that should be required (`mode on/off` and `persona switch` accept a
missing `name` and fail later with a generic message instead of an
argparse error — folded into F-12's family), and the unvalidated
numeric inputs in F-06/F-11/F-12/F-13/F-15.

## Test blind spots (category f)

Code paths no demo/self test exercises (a blind spot is listed only
where it hides a finding above or suspicious code):

1. **pharma.py's entire CLI** (dose/compounds/tick as a subprocess) —
   pharma_test.py imports functions only. Hides F-01 and F-15.
2. **dream.py non-dry-run** — test_run.py runs only `--dry-run`; no
   test anywhere runs a real dream. Journal/lessons/watermark writes
   (F-08) are completely unverified, including lesson promotion.
3. **eyes.py: everything except one live look+listen capture** in
   demo/eyes-ears-test-output.txt. build_signals thresholds,
   diff_vs_reference first-run/returning-run, wait_for_result timeout
   and stale-result rejection, after_hours boundaries (22:59/23:00,
   05:59/06:00) — none tested. Hides F-18.
4. **nerve.py**: unfreeze with corrupt/absent freeze (F-02), `queue`,
   `arcs list`, arcs enable/disable with an unknown id, signal with
   invalid or non-dict payload (F-09), sense with missing/corrupt
   hormones.json, the machine-down log_only arc, and **both
   night-watch arcs** — the only sensory arcs — are never fired in
   nerve_test.py.
5. **Modes with zero test coverage despite full SPEC sections**:
   AUDITOR's verification penalty/bonus in recommend, SENTINEL's
   trust halving/×1.5 and unproven-lane penalty, MANIA's 12-event
   budget ending a surge (only expiry is tested), MANIA's cortisol
   ceiling via the endocrine event path, LOW POWER blocking/ending
   MANIA, and every mode's reactivation cooldown. modes_test.py
   covers anxiety/adhd/personas/mania-expiry/lowpower only.
6. **endocrine recommend**: stdin input, empty candidate list (F-05),
   non-list / non-dict candidate JSON (F-11), recovery-mode −25 path,
   and the freeze-refusal exit-3 path is tested only via nerve_test's
   happy freeze, never a corrupt freeze (F-02).
7. **Error/corruption paths generally**: no test feeds any module an
   empty, truncated or partial state file (F-04), a NaN/Inf value
   (F-06), a negative duration/hours/amount (F-12/F-13/F-15), or runs
   two writers concurrently (F-03/F-10). The whole failure surface of
   the harness is untested; every demo test is a happy-path test.
8. **demo/scenario.py** monkeypatches endocrine.STATE_PATH/EVENTS_PATH
   but not PERSONAS_PATH — a persona-active default state leaking into
   the demo would silently change its scoring, and no check would
   notice (it also never exercises lane trust, by design).

---

## Phase 2 — fix results (2026-12-18)

Method: every finding was first reproduced on throwaway state
(`LIMBIC_STATE_DIR=/tmp/limbic-*`; F-08/F-19 additionally in a copied
tree under /tmp so the live folder was never written — live
`hormones.json`/`events.jsonl` md5-verified unchanged at the end).
Each fix is minimal and in the codebase's existing style; the
reproduction was then re-run to show the defect gone.

Files changed: `endocrine.py`, `modes.py`, `pharma.py`, `nerve.py`,
`dream.py`, `eyes.py`, `test_run.py`. (The known/fixed nerve.py
`unfreeze --source` specimen was not touched.)

Shared infrastructure added for F-03/F-04: a simple `fcntl.flock`
state lock on `<state-dir>/.limbic.lock`, held for the whole CLI
command by endocrine.py, pharma.py, nerve.py, and dream.py (same
lock file, so the CLIs serialize against each other; library
callers are unaffected), and atomic JSON writes via a UNIQUE temp
file (`<path>.tmp.<pid>.<uuid>`) + `os.replace` in every saver.

| ID | Reproduced? | Fixed? | Fix summary | Regression evidence |
|---|---|---|---|---|
| F-01 | YES — two standalone `pharma.py tick` runs both computed 2.000h and re-applied PK decay (conc fell twice for one interval) | YES | Standalone tick now reads the pharma clock `ph["last_tick"]` (top-level only as first-run fallback); endocrine's `apply_tick` computes pharma hours from pharma's own last_tick, so neither path re-applies the other's interval | Re-run: tick1 = 2.000h (conc 0.78), tick2 = 0.000h (conc unchanged); a following endocrine tick also leaves conc unchanged. Pharma test 21/21 |
| F-02 | YES — truncated freeze.json → `unfreeze` exit 1 JSONDecodeError, freeze still present | YES | `fire_arc` writes freeze.json atomically (unique tmp + replace); `cmd_unfreeze` catches OSError/JSONDecodeError, warns, and lifts the freeze anyway | Re-run: exit 0, freeze file removed |
| F-03 | YES — 20 parallel `event task_success` → event_count 16, 17 log lines (lost updates + tmp/log divergence) | YES | State lock (above) around every CLI command + unique-tmp atomic writes in endocrine/modes/pharma/nerve/dream savers | Re-run: 20 parallel events → event_count 20, 20 log lines |
| F-04 | YES — empty hormones.json → traceback exit 1; `{}` → KeyError 'last_tick' | YES | endocrine `load_state` quarantines corrupt/non-dict files to `hormones.json.corrupt`, resets to defaults with a stderr warning, and backfills ANY missing top-level/hormone key from defaults; same quarantine/default pattern in modes personas, nerve state, dream state; nerve `read_signals` and dream event replay skip malformed lines; pharma `_load_state` exits cleanly with a pointer to the endocrine reset; nerve `sense_limbic` reports UNKNOWN on corrupt hormones | Re-run: empty file → exit 0 with warning + quarantine file; `{}` → exit 0 |
| F-05 | YES — lowpower + `[]` candidates → ValueError max() empty, exit 1 | YES | `cmd_recommend` returns a plain "no candidates to recommend." (exit 0) when the scored list is empty, before the LOW POWER branch | Re-run: exit 0 with that message |
| F-06 | YES — `--value nan` → dopamine clamped to 100 and `NaN` written to events.jsonl; dose `--amount nan` → maximum 3.0 dose; `--intensity nan` → mode on at 100; `--value inf` → `Infinity` literal in the log | YES | `finite_float` argparse type on all numeric CLI args in endocrine + pharma; `clamp(NaN)` returns the low bound; `apply_event` and pharma `dose` reject non-finite numbers for library callers | Re-run: all four variants exit 2 at argparse, state untouched (dopamine 50, no modes, no doses) |
| F-07 | YES — expiring mode + `persona switch nobody` → exit 2, events.jsonl grew by the expiry record, hormones.json still showed the mode active | YES | `cmd_persona` unknown-switch path and `cmd_event` ValueError path now `save_state` before returning 2 (matching cmd_mode) | Re-run: exit 2, mode shown expired/inactive in saved state, consistent with the log |
| F-08 | YES — in a copied tree, a throwaway-state dream wrote dream-journal.md/dream-state.json into the code folder (HERE), nothing into the state dir | YES | Dream journal/lessons/state now live in the active state dir (`en.STATE_DIR`; unchanged when no env var is set); watermark handles truncation: `consumed > len(lines)` restarts consumption from the top, and the saved watermark is the log's actual length | Re-run in copy: journal + dream-state landed in the state dir, none in the code folder; after truncating the log to 1 new event, dream 2 replayed that 1 event instead of 0 |
| F-09 | YES — `signal motion_detected --payload '[1]'` accepted (exit 0), then `run-arcs` crashed AttributeError, exit 1 | YES | `cmd_signal` refuses a non-object `--payload` with exit 2; `condition_matches` treats non-dict payloads as {} and returns no-match (not a crash) on non-numeric min_/max_ values | Re-run: signal exit 2; run-arcs exit 0 |
| F-10 | YES — 10 parallel `nerve.py signal` produced seqs [1..9, 8] (duplicate seq) | YES | Nerve CLI takes the shared state lock (serializes seq allocation); `cmd_run_arcs` sets `processed_seq` to the max seq present when the run STARTED instead of re-reading the log length, so signals appended mid-run are no longer marked processed unseen | Re-run: 10 parallel signals → seqs 1..10, no duplicates |
| F-11 | YES — top-level object input → AttributeError traceback; negative effort silently inverted a candidate's ranking | YES | `cmd_recommend` validates the input is a list of objects and turns per-candidate ValueErrors into a clean exit 2; `score_task` rejects non-dict candidates, non-numeric/non-finite fields, and effort ≤ 0; candidate-file read errors are a clean exit 2 | Re-run: both cases exit 2 with a plain message, no traceback |
| F-12 | YES — `--for abc` → ValueError traceback; `--for=-5m`/`0` → mode announced ON with expires_at in the past; `--for=nan` → ValueError crash inside activate_mode | YES | `parse_duration` raises a clean ValueError for garbage/non-finite/non-positive durations and `cmd_mode` converts it to exit 2 (state saved); `activate_mode` itself refuses non-finite intensity and non-positive minutes | Re-run: abc/-5m/0/nan all exit 2, no mode activated |
| F-13 | YES — `--hours -10` paid cortisol +10.0 (≈ the +9.86 of a genuine 1h cliff) then was instantly pruned; `--stakes -80` drove cortisol DOWN −8.61 | YES | `apply_event` cliff branch and `modes.register_cliff` reject hours < 0 and stakes outside 0–100 with ValueError → clean exit 2, no cliff registered, no pulse | Re-run: negative hours and negative stakes both produce cortisol delta 0.0; `--hours 1 --stakes 80` still pays +9.86 |
| F-14 | YES — after one `mode on`, state printed "events logged: 0" while events.jsonl had 1 line | YES | `cmd_state` reports the log's actual line count; the stored `event_count` is now also incremented for tick-logged expiry/withdrawal events and for mode/persona log records; nerve `sense_limbic` counts the log the same way | Re-run: stored count 1, log lines 1, display "events logged: 1" |
| F-15 | YES — `pharma.py dose caffeine -5` silently became a real 0.1 dose (doses_taken 1) and wrote NO events.jsonl record | YES | `pharma.dose` refuses non-positive/non-finite amounts ( endocrine dose path surfaces this as its existing refusal); standalone `pharma.py dose` now appends the dose record to events.jsonl on success | Re-run: exit 2, doses_taken 0; a valid standalone dose appends a `dose` line to events.jsonl |
| F-16 | YES — AUDITOR at intensity 0 still imposed a −10 verification penalty; LOW POWER at 0 still returned a single candidate; MANIA at 0 still doubled the parallelism cap (2 → 4) | YES | `mode_context`: AUDITOR depth is 0 at intensity 0, and the `mania`/`lowpower` context flags require factor > 0 (presence alone is no longer an effect); recommend's LOW POWER branch keys on `mode_factor > 0` | Re-run: auditor-0 candidate scores with no penalty note; lowpower-0 returns the full ranked list; mania-0 cap back to the un-doubled value |
| F-17 | YES — one 48h tick applied noise_index 1 step; forty-eight 1h ticks applied 48 steps for the same simulated time | YES | Discontinuation noise moved inside the PK substep loop: one jitter per 0.25h substep, decrementing `discontinuation_hours_left` by dt | Re-run: one 48h tick → noise_index 192; forty-eight 1h ticks → noise_index 192 (identical). Pharma test d4 still passes |
| F-18 | YES — naive `ts` comparison raises TypeError (reproduced directly); mocked run with `errors: ["camera failed"]` and zero signals still exited 0 via main | YES | `wait_for_result` retries on partial/bad JSON instead of crashing and attaches the trigger's tz to naive result stamps; a failed frame pull raises instead of folding into a successful look payload; `main` exits 1 on reported sense errors, zero built signals, or trigger/pull failures | Re-run (mocked ssh/scp): wait_for_result survived a partial-JSON first read and a naive-ts result and returned it; main with errors → exit 1 |
| F-19 | YES — in a copied tree, SIGKILL 0.15s into test_run left hormones.json/events.jsonl deleted with the only copies in `.testbak` files | YES | `test_run.py` rewritten to run the real CLI against a throwaway `LIMBIC_STATE_DIR` (tempfile.mkdtemp, removed in finally) — live state is never moved, backed up, or restored | Engine regression below passes end-to-end on the throwaway dir; live hormones.json/events.jsonl md5 unchanged across the whole Phase 2 run |
| F-20 | YES — corrupt hormones.json → signal logged, pulse failed, exit still 0 | YES | `cmd_signal` returns exit 1 when the pulse result is a failure (the signal stays logged; the failure is no longer demoted to a stdout substring) | Re-run with a genuinely failing pulse (hormones.json made unreadable as a directory): exit 1. Note: with a merely corrupt-JSON hormones.json the F-04 reset now makes the pulse succeed, so exit 0 there is correct — the pulse did happen |
| F-21 | YES — naive `last_tick` in state → TypeError on every endocrine command, exit 1 | YES | Naive timestamps are normalized to UTC at every reader: endocrine `parse_ts_aware` (apply_tick + pharma clock), `modes.parse_ts`, `nerve.parse_ts`, pharma standalone tick | Re-run: state with naive last_tick → exit 0 |

Not confirmed: none. Reverted: none. Left unfixed: none — F-03/F-10
got the pragmatic minimal version the task allowed (one flock per
CLI command + unique-tmp atomic writes), not a redesign.

### Full regression suite (all on throwaway state, after all fixes)

- engine test (`python3 test_run.py`): **ALL CHECKS PASSED**
  (dopamine 50→100, cortisol 30→54, filing tolerance 0.45 after
  4 identical wins, lane trust as expected)
- boredom demo (`demo/scenario.py`): **FLIP: round 6** (unchanged)
- modes test (`demo/modes_test.py`): **ALL 5 MODE CHECKS PASSED (a–e)**
- pharma test (`demo/pharma_test.py`): **ALL 21 PHARMA CHECKS PASSED**
- nerve test (`demo/nerve_test.py`): **ALL NERVE CHECKS PASSED**
  (a–e + arcs disable/enable + state line)

Live-state safety: `hormones.json` and `events.jsonl` in this folder
were md5-checked before and after Phase 2 — unchanged.
