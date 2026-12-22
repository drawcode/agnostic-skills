---
name: api-call-optimizer
description: Use when a script or agent step calls an HTTP API, a CLI that wraps one (gh api, glab api, curl, store or ticket APIs) or an MCP tool, and especially when it calls one in a loop, runs slowly, hits a rate limit, or returns a payload far bigger than the field it uses. Finds the waste (per-item fetches that could be one filtered or bulk call, repeated round-trips, missing fields filters, sequential independent fetches) with an audit script that proves it can fail, applies the standard fixes, and adds a cross-run cache that stores only terminal facts. Measure calls before and after; never quote an estimate as a result.
allowed-tools:
  - Bash
  - Read
---

# API call optimizer

**A deterministic script can still be expensive.** Every redundant round-trip is paid on every
run, and when an agent makes the calls, large responses are paid again as context tokens.
Cost here means wall time, rate-limit budget and agent context.

Three parts: **audit** (find the waste), **patterns** (the fixes), **cache** (cross-run, terminal
facts only). Paths below are relative to this skill folder.

## When to load

- An API call (or an API CLI) runs inside a `for` loop or a comprehension.
- A `list` or sync command feels slow or hits a rate limit.
- The same data is fetched more than once in one run, or on every run when it cannot change.
- An agent reads a response far larger than the field it needs.
- Reviewing or writing any script that talks to an API. Write the filtered or bulk version first;
  do not ship the per-item version and optimize later.

## 1. Audit

```
python3 scripts/api_audit.py <file.py|file.sh|transcript> [...] [--api-name REGEX] [--json]
python3 scripts/api_audit.py --selftest
```

Python is parsed (AST); shell scripts and transcripts are read line by line. Findings:

| pattern | severity | meaning |
|---|---|---|
| `per-item-loop` | high | an API call whose arguments use a loop variable |
| `sequential-fanout` | high (>3) / low | the same API call several times within a few lines |
| `repeated-call` | medium | the identical call expression more than once |
| `missing-fields` | medium | a Jira/Confluence-shaped payload with no `fields` filter |

What counts as an API call: names with `api` in them, `urlopen`, `requests`/`httpx`/client
`.get/.post/...`, `get_*`/`fetch_*`/`list_*`/`search_*` calls, `subprocess` calls that mention
`api`, `curl`, `wget`, `gh` or `http`, any `--api-name REGEX`, and any function in the same file
that wraps one of the strong signals (so a local `fetch(url)` around `urlopen` is seen).

Exit 1 on any high finding. **Run `--selftest` first** after changing the audit: it feeds a sample
with known waste and known non-waste and fails on a miss or a false positive. A clean run means
nothing until the guard has been seen to fail.

A finding is a question, not a verdict. Justified repeats are common: readiness polls and state
checks repeat on purpose, a fallback strategy loop stops at its first hit, two distinct documents
need two downloads, a localhost call per item is cheap. Note why and move on.

## 2. Patterns

### A. Per-item loop -> server-side filter, then bulk list, then per-item

Order of preference:

1. A server-side filter (`search=`, `author=`, `state=`, `updated_after=`, a JQL clause).
2. One bulk list (paginated) plus a local dict lookup.
3. Per-item GETs.

**Count the list before choosing a bulk list.** A bulk list only wins when the candidates are a
large share of it: listing about 5,600 branches (57 pages) to check 40 cost as many calls as 40
single GETs. A `search=` filter on the same check halved the calls.

```python
# before: one GET per candidate
for b in candidates:
    info = branch_info(repo, b)
# after: one filtered list, then a local lookup
by_name = {x["name"]: x for x in list_branches(repo, search=prefix)}
for b in candidates:
    info = by_name.get(b)
```

### B. Cross-run cache: terminal facts only

A fact is terminal when it can never flip back: a merged PR stays merged, a finished build keeps
its result, an uploaded build keeps its number, an issue keeps its created date.

- Read mutable state live on every run, with one bulk or filtered call each.
- Cache only expensive per-item lookups whose answer is terminal.
- **Never cache a decision** derived from mutable state (exists, open, in review, older than N).
- **Never skip a live read because a list "looks the same".** A count + latest-timestamp
  fingerprint misses state changes on items already in the list and replays rows for items that
  are gone. Fingerprints are for append-only data only.
- Write paths (`--apply`, delete, post, upload) re-check live and never read the cache.
- Ship `--invalidate-cache` (or `--no-cache`).

### C. Fields filter

Ticket and wiki APIs return the whole object by default. Ask for the fields used:

```json
{"issueIdOrKey": "KEY-123", "fields": ["status", "summary"]}
```

For agent calls, also keep the body out of context: write the response to a file and read only
the path, size and the fields needed.

### D. Independent fan-out -> a small thread pool

N fetches with no data dependency between them, N above about 10:

```python
from concurrent.futures import ThreadPoolExecutor
with ThreadPoolExecutor(max_workers=4) as ex:
    results = list(ex.map(fetch_one, ids))
```

Cap at 4-8 workers. Not for writes, and not where the API rate-limits per second.

### E. Same call twice in one run -> an in-process dict

```python
_seen = {}
def get_pr_cached(repo, n):
    if (repo, n) not in _seen:
        _seen[(repo, n)] = get_pr(repo, n)
    return _seen[(repo, n)]
```

## 3. Cache library: `scripts/call_cache.py`

Stdlib-only file-backed key/value store. Import it from this folder or copy it next to a script.

```python
from call_cache import CallCache
cache = CallCache(path)                   # JSON file, written temp-then-rename
cache.get(key)                            # None on miss or expiry
cache.set(key, value)                     # no expiry: terminal facts
cache.set(key, value, ttl_seconds=900)    # read-mostly data
cache.invalidate(key); cache.clear()
```

`python3 scripts/call_cache.py check --cache PATH` prints stats and exits 1 when the file is
unreadable; `--selftest` checks round-trip, expiry, fingerprints and the corrupt-file path. A
corrupt or partly malformed cache costs a miss, never a crash.

## Rules learned the hard way

- **Measure before and after with the same counter**, and diff the decisions (the script's output)
  between the two runs. Add an `api_calls` count to the script's `--json` summary so every later
  change is measurable. A first "about 110 -> 15 -> 3" estimate was wrong; the measured result was
  177 calls / 194 s -> 82 / 57 s cold -> 41 / 31.5 s warm, same decisions.
- **A bulk list is not automatically cheaper** (pattern A). Count first.
- **Cache terminal facts only** (pattern B).
- **Retry GETs on network timeouts, never writes.** One timeout otherwise zeroes a whole run.
- Note the before/after call count in the commit message or the work log.

## Review checklist

1. Any API call in a loop? Filter server-side or bulk-fetch first (A).
2. The same endpoint twice in a run? In-process dict (E).
3. Full objects where one or two fields are used? Fields filter (C).
4. Independent sequential fetches, more than about 10? Thread pool (D).
5. Runs often on data that cannot change? Terminal-fact cache (B).
6. Does the script report its call count?

## Add-ons

A project add-on supplies its wrapper names (`--api-name`), the APIs it talks to and its measured
results; it never restates this file.
