# Install auto-thread

Work toward one goal across several agent threads. Install is a folder copy: your own settings are not touched.
What it does and every command: [`SKILL.md`](./SKILL.md).

## Requirements

- `python3` 3.9+ (stdlib only). Windows: `py` in place of `python3`.
- Claude Code, signed in: the CLI or the VS Code extension. Or another agent with a one-shot command.

## Install

```sh
cp -R auto-thread ~/.claude/skills/auto-thread
```

## Check it works

```sh
python3 <skill>/scripts/test_auto_thread.py
python3 <skill>/scripts/auto_thread.py start --goal "say hello" --dry-run
```

The first runs the whole loop with fake agents. The second prints the prompt a thread would get, and starts nothing.

## Uninstall

Stop any active run, then delete the skill folder, the state folder and the config file if you made one.

```sh
rm -rf ~/.claude/skills/auto-thread ~/.local/state/auto-thread ~/.config/auto-thread
```

<details>
<summary><b>Config</b></summary>

`~/.config/auto-thread/config.env` (`%APPDATA%\auto-thread\config.env` on Windows), `KEY=value` lines. None are required.
An environment variable with the same name in capitals wins, and a flag wins over both.

| Key | Default | Meaning |
|---|---|---|
| `auto_thread_max_threads` | 3 | new threads per run (1 to 50) |
| `auto_thread_ctx_k` | 160 | context, in thousands of tokens, at which a thread captures |
| `auto_thread_budget_usd` | off | no new thread past this estimated cost |
| `auto_thread_thread_hours` | 6 | longest one thread may run; waiting for a usage limit does not count, and the clock starts again after it |
| `auto_thread_permission_mode` | auto | `auto`, `acceptEdits` or `dontAsk` |
| `auto_thread_capture_step`, `auto_thread_capture_step_file` | update the notes of every area touched, then write a handoff | how your setup captures its work |
| `auto_thread_agent_cmd` | Claude Code | another agent's one-shot command |
| `auto_thread_claude_bin` | found | path of the Claude Code binary |
| `auto_thread_state_dir` | `~/.local/state/auto-thread` | runs, logs and prompts |

With no capture step set, the one from the `thread-cost` skill's config is used when that skill is set up.

</details>

<details>
<summary><b>Other harnesses</b></summary>

`--agent-cmd` takes any command that runs one prompt and exits. The prompt arrives on stdin, or in place of
`{prompt}` or `{prompt_file}`. For example:

```sh
--agent-cmd "codex exec -"
--agent-cmd "opencode run {prompt}"
```

These two are not tested here; check the flags against your version. The agent has to be allowed to run
`auto_thread.py report`, which is how a thread hands over.

</details>

<details>
<summary><b>What it writes</b></summary>

- One folder per run in the state folder: the goal, each thread's prompt, log and report. Logs hold whatever the agent
  printed, so treat them as private.
- For Claude Code, a settings file in that folder with two hooks, given only to the run's own threads.
- No network access of its own. The agent it starts uses its own sign-in.

</details>
