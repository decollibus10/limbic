# LIMBIC MCP server — registration guide

`limbic_mcp.py` (this folder) exposes the LIMBIC harness as an MCP server
over stdio: stdlib-only Python, no SDK, no network listener. Any MCP-capable
agent can now consult the fleet's limbic state directly — read levels,
rank candidate work, fire outcome events, post nerve signals — instead of
Ember shelling `endocrine.py` / `nerve.py` on its behalf.

## Tools (v1)

| Tool | What it does |
|---|---|
| `limbic_state` | Hormone levels, modes, persona, knobs, lane trust (+ JSON levels summary) |
| `limbic_recommend` | Rank candidate tasks `{name, value, effort, lane, task_class}` against current state |
| `limbic_event` | Fire an endocrine event (`task_success`, `lane_failed`, `cliff_projected`, `dose`, …) |
| `limbic_signal` | Post a nerve signal; optional `run_arcs` to fire reflex arcs immediately |
| `limbic_tick` | Advance decay toward set points (the heartbeat cron normally does this) |
| `limbic_modes` | Mode + persona status (read-only — toggling modes stays an Ember/CLI decision in v1) |

Test proof: `python3 test_mcp.py` — a real MCP client handshake + one call
per tool against a throwaway state dir. 11/11 checks passed Dec 18, 2026;
transcript in `mcp-test-output.txt`.

## ⚠️ Canonical state rule (read before registering anywhere)

There is exactly ONE true hormone state: `~/workspace/endocrine-harness/`
on **Ember's VM**. The server passes `LIMBIC_STATE_DIR` through to the
harness; with no env var it uses its own folder.

- **On Ember's VM** — register with no env var. Agents here share the
  canonical state, which is the point.
- **On a satellite (Star Forge / Mac / Linky)** — the local state dir is
  scratch/test only (see DEPLOY.md). A satellite agent running this server
  against its local folder would fork the fleet's mood. Satellites should
  either not run the server, or run it with `LIMBIC_STATE_DIR` pointed at a
  clearly-labeled scratch dir for testing. Live consultation from a
  satellite goes through Ember until a network transport exists.
- `limbic_mcp.py` is **not yet in the satellite copy list** (the 10 files
  in DEPLOY.md). Add it on the next satellite deploy round.

## Register it

### Claude Code (VM or any machine with the harness)

```sh
claude mcp add limbic -- python3 /home/hatch/workspace/endocrine-harness/limbic_mcp.py
```

Or project `.mcp.json`:

```json
{
  "mcpServers": {
    "limbic": {
      "command": "python3",
      "args": ["/home/hatch/workspace/endocrine-harness/limbic_mcp.py"]
    }
  }
}
```

Claude Desktop uses the same `mcpServers` shape in
`claude_desktop_config.json`.

### Codex (`~/.codex/config.toml`)

```toml
[mcp_servers.limbic]
command = "python3"
args = ["/home/hatch/workspace/endocrine-harness/limbic_mcp.py"]
```

### Star Forge (Windows, scratch-state testing only)

```json
{
  "mcpServers": {
    "limbic": {
      "command": "python",
      "args": ["C:\\Users\\c10de\\limbic\\limbic_mcp.py"],
      "env": { "LIMBIC_STATE_DIR": "C:\\Users\\c10de\\limbic\\scratch-mcp" }
    }
  }
}
```

### Hermes

Hermes' MCP client configuration format was **not verified** at build
time (Dec 18, 2026) — do not copy the snippets above into Hermes blind.
When a Hermes lane picks this up: check Hermes' current docs for its MCP
client config, register the same command/args, and update this section
with the verified format.

## Etiquette for agents using it

- Read `limbic_state` (or let the heartbeat tick) before a dispatch
  decision; call `limbic_recommend` instead of guessing rankings.
- Report outcomes honestly with `limbic_event` — a landed lane that never
  fires `lane_landed` starves the trust table, and a failed lane that
  never fires `lane_failed` corrupts it.
- Nerves react, hormones decide: occurrences go to `limbic_signal`,
  outcomes go to `limbic_event`.
