<p align="center"><img src="assets/banner.svg" alt="api-call-optimizer" width="100%"></p>

**Find the API calls your scripts waste, fix them, and prove it with a count.**

- A script can be correct and still make 177 calls where 82 would do. That costs time and rate limit, and tokens when an agent reads the replies.
- The audit reads your code and points at the line. It never runs your script or calls an API.
- The fixes are a few short patterns, and a cache that keeps only facts that can no longer change.

## Quick start

1. Copy the folder into your harness: [install a skill](../../README.md#install-a-skill).
2. Audit a script:

   ```sh
   python3 <skill>/scripts/api_audit.py my_sync.py
   ```

3. Count the calls, fix the high findings, and count again.

Or ask your agent: "use the api-call-optimizer skill on this script".

## What's inside

| Script / file | What it does |
|---|---|
| `scripts/api_audit.py` | Finds wasteful calls in Python, shell scripts and transcripts |
| `scripts/call_cache.py` | Small file cache to import or copy beside your script |

## What it finds

| Finding | Meaning | Usual fix |
|---|---|---|
| `per-item-loop` | One call for each item in a loop | A filter on the server, or one bulk list |
| `sequential-fanout` | The same call several times in a row | A bulk endpoint, or a small thread pool |
| `repeated-call` | The identical call more than once | Keep the first answer in a dict |
| `missing-fields` | A Jira or Confluence request for the whole object | Ask for the fields you use |

A finding is a question, not a verdict. A readiness check repeats on purpose.

<details>
<summary><b>A measured example</b></summary>

One sync script, with the same decisions in every run:

| | Calls | Time |
|---|---|---|
| Before | 177 | 194 s |
| After, empty cache | 82 | 57 s |
| After, warm cache | 41 | 31.5 s |

The first estimate for it was "about 110 to 15 to 3", which was wrong. Measure; do not quote an estimate.

</details>

<details>
<summary><b>What is safe to cache</b></summary>

- **Yes:** facts that cannot flip back, such as a merged pull request or a finished build.
- **No:** anything that can change, such as "is it open" or "is it in review".
- Anything that writes (post, delete, upload) checks live first and never trusts the cache.

</details>

<details>
<summary><b>Your own API wrappers</b></summary>

The audit knows common names (`requests`, `httpx`, `urlopen`, `curl`, `gh api`, `get_*`, `fetch_*`). Add yours:

```sh
python3 <skill>/scripts/api_audit.py my_sync.py --api-name '^store_'
```

</details>

<details>
<summary><b>Requirements</b></summary>

- `python3` 3.9+, standard library only.
- No network access.

</details>

<details>
<summary><b>Limits and traps</b></summary>

- It reads names, not behavior, so it can miss an unusual wrapper or flag a local function called `get_something`.
- Python is parsed; shell scripts and transcripts are read line by line, which is less exact.
- A bulk list is not always cheaper. Count the list first.

</details>

## Files

- [`SKILL.md`](SKILL.md): what the agent reads, with every pattern and the review checklist
- [`INSTALL.md`](INSTALL.md): full install and uninstall

<sub>Part of <a href="../../README.md">agnostic-skills</a> · MIT</sub>
