---
name: context-overhead
description: Use when an agent session is already big before the first word -- a long CLAUDE.md or AGENTS.md, a memory index that keeps growing, a long skill list, MCP servers that are always on -- or when the user asks what loads at the start of every session, why a new thread starts at 40-60K tokens, or how to make a rule arrive only when it applies. Measures the real first request, hides skills behind a route table, keeps MCP servers off until a task needs one, and turns always-loaded rules into a hook that prints a rule only when a prompt or tool call matches it.
---

# Cut what loads before the first word

Everything loaded at session start is sent again with every request of that session. Most of it is not
needed in most sessions. This skill measures it and moves it to the moment it is needed. Nothing is
dropped: each rule, skill and server stays reachable, and a check fails when one is not.

Scripts are in `<skill>/scripts/` (`<skill>` = the folder holding this file). Python 3.9+, standard
library only, no network. Each has `--help`. Checks only read; writing takes `--write` or `--apply`.

| Script | Job |
|---|---|
| `overhead_check.py` | Size of the always-loaded files against a budget; `--measured` = the real first request of recent sessions |
| `skills_on_demand.py` | Hide skills from the always-loaded list, and fail when a hidden one has no route |
| `mcp_on_demand.py` | MCP servers off by default; on for one workspace or one command |
| `memory_guard.py` | The hook: match a prompt or tool call against `rules.json`, print only the rules that apply |
| `memory_guard_replay.py` | Run the rules over past sessions: which fire, how often, on what |
| `guard_hook_antigravity.py` | The same rules in Antigravity |
| `overhead_hooks_install.py` | Report, install or remove the hooks; adds starter files |
| `overhead_paths.py` | Prints which files the scripts use |

What works where: files, skills, MCP and the hooks in Claude Code; the guard in Antigravity;
`--measured` also reads opencode and Codex sessions; hooks for those two are not built yet. Another harness can call `memory_guard.py check`
from its own hook with the neutral JSON in its `--help`.

## Order of work

Do one step, open a new session, measure, then do the next. Tell the user before you change their
settings or shorten their instruction files.

1. **Measure.** `overhead_check.py --measured` for the real number, `--report` for the files behind it.
   Tokens for files are estimated at 4 characters each; `--measured` is what the harness recorded.
2. **Skills.** Often the biggest block. `skills_on_demand.py --init` writes a config and a route table
   from the skills it finds. Edit both (next section), then `--apply`.
3. **MCP servers.** `mcp_on_demand.py` lists what is on, `--apply` turns all off, `--on NAME` brings one back.
4. **Rules.** Move always-loaded rules into `rules.json` (below), prove they arrive, then shorten the file they came from.
5. **Indexes.** A memory index keeps one line per topic. The `index-tighten` skill does that without losing lines.

Then keep it: `overhead_check.py` is silent within budget and exits `1` past it, so it fits a commit hook or a weekly job.

## Skills on demand

`skills/skill-overrides.json` in the root:

| key | meaning |
|---|---|
| `own` | globs of `SKILL.md` files you own, relative to the root; `--apply` adds `disable-model-invocation: true` to them |
| `targets` | workspaces that get the overrides, relative to `CONTEXT_OVERHEAD_WORKSPACES` (`.` = that folder) |
| `name-only` | the bare name stays listed, so the agent can still load it. Use it for bundled skills, which have no file to read |
| `user-invocable-only` | hidden from the agent, still typed as `/name`, read by path |
| `off` | gone |

Every hidden skill must be named in `skills/skill-routes.md` or in a rule; the check fails otherwise. Put one pointer to
the route table in the always-loaded file: "Skills are off by default; the table is at PATH". `--path NAME` prints a hidden
skill's file, and the agent reads that file at the step that needs it. A skill that must trigger by itself needs a rule.

## Rules that arrive with the action

A rule in `guard/rules.json`:

```json
{
  "id": "package-publish",
  "kind": "tool",
  "tool": "bash",
  "when": {"command": "\\bnpm\\s+publish\\b"},
  "rule": "Publishing is public and cannot be undone. Check the version and the file list, then ask the user.",
  "source": "docs/releasing.md",
  "examples": {
    "violate": [{"kind": "tool", "tool": "bash", "args": {"command": "npm publish"}}],
    "clean": [{"kind": "tool", "tool": "bash", "args": {"command": "npm pack"}}]
  }
}
```

- `kind`: `prompt` (matches `when.prompt`: what the user typed or pasted, without the blocks a harness attaches), `tool`, `standing` (a pre-approval with `grants` and `expires`), or `pin` (text only).
- `tool` is a regex on the whole tool name: `bash`, `write`, `edit`, `task`, or an MCP name such as `github_create_issue`.
- `when`: every field must match (`command`, `path`, `text`, `prompt`, `cwd`, `branch`, `body`). `unless`: any match silences it.
- `once`: one time per session, and again after a compact. `effect`: `inject`, `ask` or `block`; the last two are only
  advice until `MEMORY_GUARD_MODE=enforce`. `driver_only`: skip it in subagents.
- `source`: the doc with the full rule. `{root}` in the text prints as the root folder's path. At most 260 characters.
- Top level: `scope.cwd`, a regex that keeps the guard silent in other folders, and `start_rules`, the ids Antigravity
  shows at the start (it cannot show advice on an allowed tool call).

After every edit: `memory_guard.py lint && memory_guard.py test`, then `memory_guard_replay.py --rule ID`. A rule that
fires many times per session is too wide. One that never fires may be too narrow. `lint` also fails on a regex that is slow on long text:
start a pattern that opens with `.*` or `(?=.*)` with `^`, or it can outlast the hook's timeout and no rule arrives.

**Move a rule safely:** write it with examples; replay it; open a new session, do the thing that should trigger it, and
ask the agent to quote the rule. Only then remove it from the always-loaded file. Keep there only what no matcher can catch.

## Where the files live

`overhead_paths.py` prints it. The root is `CONTEXT_OVERHEAD_ROOT`, else the nearest folder above the scripts that
has `guard/rules.json` (so a copy inside a repo uses that repo's rules), else `~/.config/context-overhead/`. Other settings come from the
environment, `<root>/guard/config.env`, then `~/.config/context-overhead/config.env`. None of it is in the skill folder, so
updating the skill never overwrites your rules.

## Traps

- **Changes reach new sessions only.** Measure in a fresh one. In a running one use `/mcp` for servers.
- **Agents often write files through the shell**, so a rule on a `write` or `edit` path never sees it. Add a `bash` twin
  that matches the file being written, not any mention of it.
- **Bundled skills have no file.** Leave them `name-only`; hidden completely, they are out of the agent's reach.
- **Subagents have their own context.** The guard counts them apart from the main thread, so `once` rules fire there too.
- **`~/.claude.json` can hold secrets.** `mcp_on_demand.py` prints names only and keeps its backup private. Never copy either into a repo.
- **`--apply` for MCP covers every known workspace** under `CONTEXT_OVERHEAD_WORKSPACES`, or under the current folder when that is not set.
