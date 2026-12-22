<p align="center"><img src="assets/banner.svg" alt="index-tighten" width="100%"></p>

**Keep the markdown indexes your agent loads small, without losing a line.**

- An index grows a line per piece of work until opening it costs 5-20K tokens. This keeps each one under a budget you set.
- Nothing is deleted: old entries move to an archive, and shortened lines keep their full text in a file beside the index.
- A verify step refuses to write if any line would go missing.

## Quick start

1. Copy the folder into your harness: [install a skill](../../README.md#install-a-skill).
2. Copy the example config to the root of the repo that holds your indexes, and edit the globs:

   ```sh
   cp <skill>/profiles/example.json index-tighten.json
   ```

3. Measure, preview, then shrink:

   ```sh
   python3 <skill>/scripts/index_tighten.py check   # which indexes are too big
   python3 <skill>/scripts/index_tighten.py plan    # what would change; writes nothing
   python3 <skill>/scripts/index_tighten.py apply   # shrink only the ones over budget
   ```

## What's inside

| Script / file | What it does |
|---|---|
| `scripts/index_tighten.py` | Measure, plan, apply, and refresh links to old iterations |
| `scripts/test_index_tighten.py` | Self-test on a made-up folder; needs no repo |
| `profiles/example.json` | Starting config, with a rule per kind of index |

## How it works

For each index over budget it takes these steps in order, and stops as soon as the index fits:

1. Drop exact duplicate lines.
2. Move replaced iterations to an archive.
3. Shorten long descriptions.
4. Move big sections into their own index.
5. Group a flat list by a label on each line.

Same files and config in, same files out. A second run changes nothing.

<details>
<summary><b>Pick the right steps for each index</b></summary>

- **Loaded in every session** (an agent memory index): only `dedupe` and `trim`, so no rule leaves the file.
- **Newest first** (iterations, a changelog): add `overflow`, which keeps the first entries and archives the rest.
- **Sorted into sections:** the defaults. Pin the sections a reader needs at a glance.
- **Written by another script:** exclude it, or the two will undo each other.

</details>

<details>
<summary><b>Run it as a routine</b></summary>

- `check` exits `1` when something is over budget, so a commit hook or a weekly job can use it.
- Never run `apply` inside a hook. Run `plan`, read it, then `apply`.
- In a shared repo, pull first and commit only the files it wrote.

</details>

<details>
<summary><b>Requirements</b></summary>

- `python3` 3.9+, standard library only.
- `git`, only when the config sets `tracked_only`.
- No network access.

</details>

<details>
<summary><b>Limits and traps</b></summary>

- A shortened line ends in ` ...`. Open the full-text file beside the index when in doubt.
- Entries are top-level `-` or `*` bullets. Tables, code blocks and `<details>` are kept as they are.
- With `tracked_only`, a new child index is measured only after it is committed.
- An index that is still over after every step needs a person: a bigger budget or a better grouping.

</details>

## Works well with

- [`context-overhead`](../context-overhead/README.md): this skill cuts what each lookup costs; that one cuts what loads before your first word.

## Files

- [`SKILL.md`](SKILL.md): what the agent reads, with every config key
- [`INSTALL.md`](INSTALL.md): full install and uninstall

<sub>Part of <a href="../../README.md">agnostic-skills</a> · MIT</sub>
