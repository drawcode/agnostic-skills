# Install api-call-optimizer

Find and fix wasted API calls in scripts. Install is a folder copy: no hooks and no config.
What it does and every pattern: [`SKILL.md`](./SKILL.md).

## Requirements

- `python3` 3.9+ (stdlib only). Windows: `py` in place of `python3`.

## Install

Put the `api-call-optimizer` folder where your harness looks for skills:

```sh
cp -R api-call-optimizer ~/.claude/skills/api-call-optimizer
```

## Check it works

```sh
python3 <skill>/scripts/api_audit.py --selftest
python3 <skill>/scripts/call_cache.py --selftest
```

Both exit `0`. The first one audits a built-in sample with known waste, and fails if it misses any.

On your own files, `api_audit.py` exits `1` when it has a high finding. That is a result, not a failure.

## Uninstall

```sh
rm -rf ~/.claude/skills/api-call-optimizer
```

Copies of `call_cache.py` that you put beside your own scripts stay there.

<details>
<summary><b>Per-harness locations</b></summary>

- Claude Code: `~/.claude/skills/api-call-optimizer` (all projects), or `<repo>/.claude/skills/api-call-optimizer`.
- Codex, opencode: `~/.agents/skills/api-call-optimizer`, or the harness's own skills folder.
- Other harnesses: any fixed folder, with a pointer to its `SKILL.md` in your always-loaded rules (`AGENTS.md`, `GEMINI.md`, and so on).

</details>

<details>
<summary><b>What it writes</b></summary>

- `api_audit.py` only reads.
- `call_cache.py` writes one JSON file, at the path you give it. The default is `call_cache.json` in the system temp folder.
- No network access.

</details>
