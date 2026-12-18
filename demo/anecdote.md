## Tweet

my fleet got bored. LIMBIC paid +6.10 dopamine for the first easy filing win and only +3.63 by the fifth, so at round 6 — dopamine 73.7 — it quit farming the easy task and picked the hard research dive. Nobody programmed the switch. The state changed.

251 characters

## Show HN / Reddit

LIMBIC is a limbic system for your agent fleet: an endocrine state layer whose recommend step ranks candidate tasks under the fleet's current hormone state. In a 16-round run of the real engine, the easy filing task (value 20, effort 1) won the first five rounds while its dopamine payout fell from +6.10 to +3.63 and its tolerance factor fell from 1.00 to 0.37. At round 6, with dopamine at 73.7, the hard research task (value 34, novelty 1.0, effort 2) overtook it, 24.51 to 24.50, and stayed on top through round 16. That matters because the rotation away from reward farming is emergent — no rule says "switch tasks after five repeats"; the ranking flipped because repeated wins paid less and rising dopamine made novelty score higher.

## README — Emergent behavior (draft)

In the boredom demo, LIMBIC's recommend step ranked four candidate tasks each round for 16 rounds and the loop took its top pick. The easy filing task won rounds 1–5, but its dopamine payout shrank with every repeat win: +6.10 in round 1, then +5.29, +4.63, +4.08, and +3.63 in round 5. At round 6, with dopamine up to 73.7 from its 50.0 start, the hard research task edged it out, 24.51 to 24.50, and stayed the top pick through round 16; the two filler candidates never ranked first. The scenario flipped on iteration 1, with no parameter retuning.

The mechanism is tolerance. Dopamine pays on surprise — actual minus predicted — times a per-task-class tolerance factor, and each repeat win for a class multiplies that factor by 0.82 (floor 0.25), so the same win pays less every time; filing's factor fell from 1.00 to 0.37 across its five wins. Meanwhile a rising dopamine level raises the novelty term in scoring, so high-novelty tasks climb until one overtakes the farmed task — nobody programmed a switch, the ranking flipped because the state changed.

The full round-by-round trace lives in demo/boredom-trace.txt and reproduces with `python3 demo/scenario.py`.
