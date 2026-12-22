# Install context-overhead

Make agent sessions start smaller. Install is a folder copy plus a few hooks.
What it does and every config key: [`SKILL.md`](./SKILL.md).

## Requirements

- `python3` 3.9+ (stdlib only). Windows: `py` in place of `python3`.
- Claude Code or Antigravity for the hooks. Measuring also reads opencode and Codex sessions.

## Install

1. Put the `context-overhead` folder where your harness looks for skills, and leave it there. The hooks call its scripts by absolute path.

   ```sh
   cp -R context-overhead ~/.claude/skills/context-overhead
   ```

2. See what would change, then write it:

   ```sh
   python3 <skill>/scripts/overhead_hooks_install.py
   python3 <skill>/scripts/overhead_hooks_install.py --write
   ```

3. Replace the example rules in `~/.config/context-overhead/guard/rules.json` with your own.

Skills and MCP servers stay as they are until you run their scripts. `SKILL.md` has the order.

## Check it works

```sh
python3 <skill>/scripts/test_context_overhead.py    # ends with OK
python3 <skill>/scripts/overhead_hooks_install.py   # ends with "wired"
python3 <skill>/scripts/memory_guard.py check --tool bash --command "npm publish"
```

The last one prints the `package-publish` example rule. In a new session, ask the agent to write release notes: the
`release-notes` rule should reach it.

## Uninstall

```sh
python3 <skill>/scripts/overhead_hooks_install.py --uninstall --write
rm -rf ~/.claude/skills/context-overhead
```

Your other hooks stay. Your rules stay too, in `~/.config/context-overhead/`; delete that folder when you no longer want them.

- **MCP servers you turned off:** `mcp_on_demand.py --on NAME`, or `/mcp` in a session. Do this before you delete the folder.
- **Skills you hid:** remove `skillOverrides` from `.claude/settings.local.json`, and `disable-model-invocation` from your own skills.

<details>
<summary><b>Per-harness locations</b></summary>

- Claude Code: `~/.claude/skills/context-overhead` (all projects), or `<repo>/.claude/skills/context-overhead`.
- Antigravity: any fixed folder. The installer writes `~/.gemini/config/hooks.json` when `~/.gemini` exists; `--harness antigravity` forces it.
- opencode, Codex: any fixed folder, for `overhead_check.py --measured`.

</details>

<details>
<summary><b>Keep the rules in a repo</b></summary>

Rules shared by a team, or by several machines, belong in a repo:

1. Put them in `<repo>/guard/rules.json`, and budgets in `<repo>/guard/always-loaded.json`.
2. Point the scripts at the repo in `~/.config/context-overhead/config.env`:

   ```sh
   CONTEXT_OVERHEAD_ROOT=~/code/my-notes
   CONTEXT_OVERHEAD_WORKSPACES=~/code
   ```

If the skill folder itself is inside that repo, step 2 is not needed. `overhead_paths.py` prints what is in use.

</details>

<details>
<summary><b>Limit the rules to some folders</b></summary>

Add a scope at the top of `rules.json`. The guard is silent everywhere else:

```json
"scope": {"cwd": "/code/(work|tools)(/|$)"}
```

</details>

<details>
<summary><b>What it writes</b></summary>

- `overhead_hooks_install.py --write`: `settings.json` and `hooks.json`, each with a dated backup beside it, and the starter files when missing.
- `skills_on_demand.py --apply`: `.claude/settings.local.json` in each target workspace, and one line in each `SKILL.md` you listed as your own.
- `mcp_on_demand.py --apply`, `--on`, `--off`: the list of disabled servers in `~/.claude.json`, with one backup beside it.
- The guard: which rules a session has seen, in `~/.cache/memory-guard/`.
- No network access.

</details>
