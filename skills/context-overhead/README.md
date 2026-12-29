<p align="center"><img src="assets/banner.svg" alt="context-overhead" width="100%"></p>

**Cut what your agent loads before you type the first word.**

- Instructions, skill lists and MCP servers are sent with every request, needed or not. The setup this came from opened at 47K tokens and now opens at about 30K.
- Rules arrive when they apply: a hook reads each prompt and tool call, and prints a rule only when it matches.
- Nothing gets lost. A hidden skill must have a route and a rule must have examples, or the check fails.

## Quick start

1. Copy the folder into your harness: [install a skill](../../README.md#install-a-skill).
2. See what a session costs before it starts, in a project you use:

   ```sh
   python3 <skill>/scripts/overhead_check.py --measured
   ```

3. Install the hooks and the starter files. The first line only reports:

   ```sh
   python3 <skill>/scripts/overhead_hooks_install.py
   python3 <skill>/scripts/overhead_hooks_install.py --write
   ```

4. Put your own rules in `~/.config/context-overhead/guard/rules.json`, and test them:

   ```sh
   python3 <skill>/scripts/memory_guard.py lint
   python3 <skill>/scripts/memory_guard.py test
   ```

Or ask your agent: "use the context-overhead skill to make my sessions start smaller".

## What's inside

| Script / file | What it does |
|---|---|
| `scripts/overhead_check.py` | Measure the always-loaded files, and the real first request |
| `scripts/skills_on_demand.py` | Hide skills until a task needs one, and check each still has a route |
| `scripts/mcp_on_demand.py` | Keep MCP servers off, and turn one on for a task |
| `scripts/memory_guard.py` | The hook that prints a rule when it applies |
| `scripts/memory_guard_replay.py` | Try your rules on past sessions to find the noisy ones |
| `scripts/guard_hook_antigravity.py` | The same rules in Antigravity |
| `scripts/overhead_hooks_install.py` | Report, install and remove the hooks |
| `scripts/overhead_paths.py` | Show which files are in use |
| `scripts/test_context_overhead.py` | Self-test in a throwaway home folder |
| `examples/` | Starter rules and budgets |

## How it works

1. Measure a new session.
2. Hide the skills you rarely use. A small table says where each one is.
3. Turn MCP servers off until a task needs one.
4. Move rules out of the always-loaded file and into matchers.
5. Measure again.

<details>
<summary><b>What a rule looks like</b></summary>

```json
{
  "id": "package-publish",
  "kind": "tool",
  "tool": "bash",
  "when": {"command": "\\bnpm\\s+publish\\b"},
  "rule": "Publishing is public and cannot be undone. Check the version and the file list, then ask the user.",
  "examples": {
    "violate": [{"kind": "tool", "tool": "bash", "args": {"command": "npm publish"}}],
    "clean": [{"kind": "tool", "tool": "bash", "args": {"command": "npm pack"}}]
  }
}
```

- The agent sees the text only when it is about to run `npm publish`.
- The examples are tests: `memory_guard.py test` fails if the rule misses one or fires on the other.
- A rule is advice by default. It can also ask or block: set `MEMORY_GUARD_MODE=enforce`.
- For one hard stop while the rest stay advice, give that rule `"effect": "block"` and `"always": true`.

</details>

<details>
<summary><b>What works in which harness</b></summary>

| | Claude Code | Antigravity | opencode | Codex |
|---|---|---|---|---|
| Measure the first request | yes | no | yes | yes |
| Rules on prompts | yes | yes | not built yet | not built yet |
| Rules on tool calls | yes | shown at the start | not built yet | not built yet |
| Skills and MCP on demand | yes | no | not built yet | not built yet |

- **Codex and opencode** can run rules (Codex with hooks, opencode with a plugin) and can turn skills and MCP servers off in their own settings. These scripts do not set that up yet.
- **Any other harness** can call `memory_guard.py check` from its own hook.

</details>

<details>
<summary><b>Requirements</b></summary>

- `python3` 3.9+, standard library only.
- `git`, only for rules that match on a branch.
- No network access.

</details>

<details>
<summary><b>Limits and traps</b></summary>

- Changes reach new sessions, not the one you are in.
- File sizes are estimated at 4 characters per token. `--measured` reads what the harness recorded.
- A rule matches text. It cannot tell what the agent means, so keep the few rules no pattern can catch in your main file.

</details>

## Works well with

- [`index-tighten`](../index-tighten/README.md): this skill cuts what loads at the start; that one cuts what each lookup costs.

## Files

- [`SKILL.md`](SKILL.md): what the agent reads, with every rule and config key
- [`INSTALL.md`](INSTALL.md): full install and uninstall

<sub>Part of <a href="../../README.md">agnostic-skills</a> · MIT</sub>
