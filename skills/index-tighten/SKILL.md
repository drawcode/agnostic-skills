---
name: index-tighten
description: Use when markdown indexes (a memory index, a docs README, an index-*.md, an iterations list) have grown big enough to cost real tokens every time an agent loads them -- measure every index against a byte and entry budget, and deterministically shrink the ones over it by dropping duplicates, moving superseded iterations to an archive, trimming long hooks (full text kept in a sidecar), nesting big sections into child indexes, grouping a flat list into child indexes by a key on each line, and optionally overflowing the tail of a newest-first list. Nothing is deleted and a verify step refuses to write if any line would vanish. Also use to wire a size check into a commit hook or a periodic routine, or when a knowledge-base repo asks "which index is too big".
---

# Tighten indexes that grew too big

An index earns its place by being cheap to read. Left alone, each one grows a line per piece of
work, and the hooks grow a clause per status change, until a file meant to point somewhere costs
5-20K tokens on every load. This skill keeps every index under a budget with one script and a
config file, the same way every time.

Script: `<skill>/scripts/index_tighten.py` (`<skill>` = the folder holding this file). Python 3
stdlib only, plus `git` when `tracked_only` is on. Read-only unless `apply`. Self-test on a
synthetic fixture, no repo needed: `python3 <skill>/scripts/test_index_tighten.py`.

## Commands

```bash
python3 <skill>/scripts/index_tighten.py check            # measure; exit 1 when any index is over
python3 <skill>/scripts/index_tighten.py plan             # what apply would do; writes nothing
python3 <skill>/scripts/index_tighten.py apply            # tighten only the indexes over budget
python3 <skill>/scripts/index_tighten.py refresh          # entries that lead with an old iteration; --apply writes
python3 <skill>/scripts/index_tighten.py plan --only 'docs/*' --force --json
```

| flag | meaning |
|---|---|
| `--config F` | config file; else `$INDEX_TIGHTEN_CONFIG`; else the first `index-tighten.json` or `.index-tighten.json` walking up from the current directory |
| `--root D` | override the folder globs are relative to (default: the config's folder, or `root` in it) |
| `--only GLOB` | only indexes whose root-relative path matches |
| `--force` | plan/apply every matched index, not only those over budget |
| `--json` | one JSON object on stdout |

Exit: `0` within budget (check) or done (plan/apply) / `1` over budget, or still over after the
steps ran (the row stays `over`: it needs a person, a bigger budget or a better `group_key`) / `2` bad config or input / `3` verify failed, nothing written.

stdout is TSV, one row per index: `state bytes tokens entries path [-> after; actions] [dead_links=N] [broken=N] [stale_iter=N]`.
`broken` = an entry whose `[label` was cut off before its link; `stale_iter` = the newest `-iterN` the index links for a
thread is older than one on disk (needs `supersede_pattern`). Content counts never change the exit code.
Every path printed is relative to the root. Summary on stderr.

## What a run does to one over-budget index

The steps run in this order (each only if listed in `ops`) and stop as soon as the index is under its **target**
(`max_bytes` and `max_entries` times `target_ratio`, default 0.8, so it does not re-trip next week):

1. **dedupe** -- drop exact duplicate entry lines. Same link with different text is only reported (`DUP_LINK`).
2. **supersede** -- an entry whose first link matches `supersede_pattern` (named groups `stem` and
   `n`, e.g. `-iter12.md`) moves to the archive unless it is the highest `n` for that stem in the
   file. Entries matching `superseded_marker` move too.
3. **trim** -- a hook (text after `hook_sep`) over `max_hook_chars` is cut at the last top-level
   `;` or `,` that fits (never inside a link, code span, bold or parentheses), keeps its last link,
   and ends ` ...`. The untrimmed line goes to the sidecar, replacing an older copy with the same link.
4. **nest** -- biggest level-`nest_level` section first, each with at least `min_section_entries`
   entries and not matching `pinned_sections`, moves whole into a child index; the section keeps one
   pointer line. Skipped when the index has fewer than two sections with entries. If the child
   already exists, new entries go in at its top.
5. **group** -- nest a flat list: each entry gets a key from the first `group_key` regex that
   matches its line (named group `key`, else group 1; default a leading `Label:`). A key with at
   least `min_section_entries` entries, and no more than `group_max_share` of its list (default
   0.6, so one key never swallows the whole index), moves to a child index; a pointer takes the
   place of its first entry. Biggest group first.
6. **overflow** -- opt-in (not in the default `ops`), for newest-first lists only: the largest
   unpinned list keeps its first `overflow_keep` entries; the rest move to the archive.

Archives, sidecars and children sit **in the index's own folder**, so every relative link in a moved
line still resolves. New files get frontmatter (`name`, `description`, `metadata.type: index`,
`metadata.index_tighten: archive|full-hooks|child`). Archives and sidecars are never measured as indexes;
children are, and can nest again.

**Verify:** before anything is written, every non-blank line of the original index must appear
verbatim in the new index, its archive, its sidecar or a child (headings compare by text). If one is
missing, nothing is written and the exit is `3`. All files of one index are written together.

**Deterministic:** no clocks, no randomness, sorted globs. Same files and config in, same files out.
A second `apply` right after the first changes nothing.

## Refresh outdated iteration links

`refresh` finds each entry whose **first** link is a stale iteration, points it at the newest file, bumps the number in
the label, takes the hook from the new file's `description` (an entry without a hook stays without one) and moves the old
line to the archive. A stale link elsewhere in a line prints as `manual`: the words around it need a person. Dry run
unless `--apply`; exit is always `0`.

## Config

One JSON file at the root of the repo whose indexes it governs. Every path and glob in it is
relative to that file's folder, so the same config works in any clone, for anyone.
Start from [profiles/example.json](profiles/example.json).

| key | default | meaning |
|---|---|---|
| `root` | `.` | folder the globs are relative to |
| `tracked_only` | `false` | only files `git ls-files` lists (skips scratch and untracked notes) |
| `bytes_per_token` | `4` | for the token column |
| `link_roots` | `[]` | extra folders to resolve links against for the `dead_links` report |
| `defaults` | see below | merged under every rule |
| `indexes` | required | rules, first match wins: `glob`, optional `exclude` globs, any default key overridden |

Per-rule keys and defaults: `max_bytes` 12000, `max_entries` 80, `max_hook_chars` 240,
`target_ratio` 0.8, `ops` `dedupe supersede trim nest group` (add `overflow` to opt in), `hook_sep` `" -- "`, `supersede_pattern` none,
`superseded_marker` none, `keep_last_link` true, `archive_file` `{stem}-archive.md`,
`full_hooks_file` `{stem}-full-hooks.md`, `child_file` `{stem}-{slug}.md`, `nest_level` 2,
`min_section_entries` 5, `pinned_sections` `[]` (regexes on heading text), `group_key` a leading
`Label:`, `group_max_share` 0.6, `overflow_keep` 40,
`carry_lines` `[]` (regexes; matching lines of the index's preamble are copied into new companion files).

File name templates take `{stem}` (index file name without `.md`), `{slug}` (section heading) and
`{dir}` (the index's folder relative to the root, slugged). Use `{dir}` when many indexes share a
file name (`README.md`), so companions never collide.

**Shape the rules to how each index is read:**

- An index loaded into every session (an agent memory index): `ops: ["dedupe", "trim"]` -- never
  move a standing rule out of the file that is always loaded.
- A flat newest-first list (iterations, changelog): `["dedupe", "supersede", "trim", "overflow"]`.
- A sectioned topic index: the defaults; pin the sections a reader needs at a glance (`"in flight"`).
- A flat topic list: add a `group_key` that reads a real grouping off each line (an owner label, the
  first word of the linked file name after its type prefix).
- Exclude any index another script regenerates, or the two will fight.

## Running it as a routine

`check` is the trigger: exit `1` means something is over. Run `plan`, read it, then `apply`, then
`check` again, then commit the exact paths `apply` reported.

```bash
python3 <skill>/scripts/index_tighten.py check >/dev/null || {
  python3 <skill>/scripts/index_tighten.py plan
  python3 <skill>/scripts/index_tighten.py apply
}
```

Good homes for it: a pre-commit warning (`check` only, never `apply` inside a hook), a weekly
scheduled agent, or the end of any session that wrote memory. In a repo several people or sessions
write to, pull first and commit only the paths it wrote.

## Traps

- **Trim is lossy in the index by design.** The full line is in the sidecar; the ` ...` marks it.
  Open the sidecar when a trimmed line leaves a doubt -- say so in the index's preamble.
- **A trimmed line that is later edited** is trimmed again on the next over-budget run and its
  sidecar copy replaced; the sidecar always holds the latest full text.
- **Entries are top-level `- ` or `* ` bullets** plus their indented continuation lines. Tables,
  code fences and `<details>` blocks are opaque: kept, never moved alone, never counted as entries.
- **Only multi-line entries are never trimmed**; they are reported as is.
- **`--force` does not stop at the target**, so it nests further than a plain `apply` would. Use it
  to preview the fully tightened shape, not as the routine.
- **`tracked_only` measures committed files only**: a child index is not measured itself until it is committed.
- **`supersede` reads the first link only**, so a line whose first link is a review doc and whose last
  link is a handoff is not superseded by a newer handoff.
