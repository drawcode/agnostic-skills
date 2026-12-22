# Install index-tighten

Keep markdown indexes under a size budget. Install is a folder copy plus one config file in your repo.
What it does and every config key: [`SKILL.md`](./SKILL.md).

## Requirements

- `python3` 3.9+ (stdlib only). Windows: `py` in place of `python3`.
- `git`, only when the config sets `tracked_only`.

## Install

1. Put the `index-tighten` folder where your harness looks for skills (details in the toggle below).

   ```sh
   cp -R index-tighten ~/.claude/skills/index-tighten
   ```

2. Copy the example config to the root of the repo that holds your indexes:

   ```sh
   cp ~/.claude/skills/index-tighten/profiles/example.json <repo>/index-tighten.json
   ```

3. Edit its `indexes` list: one `glob` per kind of index, with its own budget.

There are no hooks to wire.

## Check it works

```sh
python3 <skill>/scripts/test_index_tighten.py      # prints PASS
cd <repo> && python3 <skill>/scripts/index_tighten.py check
```

`check` only reads. It exits `1` when an index is over its budget, which is a finding and not a failure.

## Uninstall

Delete the skill folder and the config:

```sh
rm -rf ~/.claude/skills/index-tighten
rm <repo>/index-tighten.json
```

Archives and child indexes it wrote are plain markdown in your repo. Keep them: they hold the moved lines.

<details>
<summary><b>Per-harness locations</b></summary>

- Claude Code: `~/.claude/skills/index-tighten` (all projects), or `<repo>/.claude/skills/index-tighten`.
- Codex, opencode: `~/.agents/skills/index-tighten`, or the harness's own skills folder.
- Other harnesses: any fixed folder, with a pointer to its `SKILL.md` in your always-loaded rules (`AGENTS.md`, `GEMINI.md`, and so on).

</details>

<details>
<summary><b>Where it looks for the config</b></summary>

1. `--config FILE`
2. The `INDEX_TIGHTEN_CONFIG` environment variable
3. The first `index-tighten.json` or `.index-tighten.json`, walking up from the current folder

Every path in the config is relative to the config's own folder.

</details>

<details>
<summary><b>What it writes</b></summary>

- `check` and `plan` write nothing.
- `apply` changes the indexes your config names, and writes archive, full-text and child files next to them.
- `refresh` writes only with `--apply`.
- No network access, no cache, nothing outside your repo.

</details>
