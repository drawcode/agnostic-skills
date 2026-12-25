<p align="center"><img src="assets/banner.svg" alt="auto-thread" width="100%"></p>

**Give your agent a goal, and let it work through as many threads as it takes.**

- Long goals outlast one thread, and an agent cannot clear its own chat.
- A small runner does it instead: each thread works, writes a handoff, and a fresh one picks it up.
- It stops when the goal is done, when it needs you, or at the thread cap you set.

## Quick start

1. Copy the folder into your harness: [install a skill](../../README.md#install-a-skill).
2. Ask your agent:

   > auto thread iterate until the test suite passes on both platforms, up to 5 threads

3. Ask "how is it going" whenever you like, or say "stop".

Or start it yourself:

```sh
python3 <skill>/scripts/auto_thread.py start --goal "The test suite passes" --check "make test" --max-threads 5
```

## What's inside

| Script / file | What it does |
|---|---|
| `scripts/auto_thread.py` | The runner, its commands, and the hook its threads use |
| `scripts/ctx_replay.py` | Prices context limits on your own past threads: reads local files, uses no tokens |
| `scripts/test_auto_thread.py` | Self-test with fake agents: no tokens, about 10 seconds |

## How a run goes

1. The first thread reads your goal, and a handoff if you have one.
2. It works until its context limit, with a heads-up on the way, then captures what the next thread needs.
3. The runner starts the next thread from that handoff.
4. A thread says it is done, and your `--check` command confirms it.

## What it saves

Every request in a chat sends the whole conversation again. A new thread starts small, so a long goal re-reads far less.

The same 80-step job, run live (Sonnet 5.6, list prices, all 80 answers right every time):

| | Threads | Largest context | Total tokens | Cost |
|---|---|---|---|---|
| One thread, keeps growing | 1 | 587K | 26.5M | $5.13 |
| One thread, auto-compacts | 1 | 372K | 15.0M | $4.13 |
| **New thread at 160K (default)** | 4 | 176K | **10.7M** | **$3.80** |

That is 59% fewer tokens and 26% less cost than one growing thread.

It also helps the work stay on target. Auto-compaction summarizes the whole chat, so it can drop a detail the next step needs and keep others that no longer matter.
A handoff holds exactly what the next step needs, and you can read and correct it.

<details>
<summary><b>When it saves less</b></summary>

- That job needed almost no re-reading. In real work a new thread reads files before its first edit: a median of 45K tokens in our own threads.
- Replaying those threads as goals of about 800K tokens, a 160K limit cost 71% of one growing thread, and 60% with a 20K warm-up.
- Against a thread that auto-compacts at 370K it came to 120%, and 102% with a 20K warm-up.
- So keep handoffs exact: the few files and lines the next step needs, and what not to read again. The runner asks each thread for that.
- Try it on your own threads:

  ```sh
  python3 <skill>/scripts/ctx_replay.py
  python3 <skill>/scripts/ctx_replay.py --warmup-k 20
  ```

  It is a model. It assumes the same steps either way, and it gives compacting no re-reading at all.

</details>

<details>
<summary><b>Change it while it runs</b></summary>

```sh
python3 <skill>/scripts/auto_thread.py status
python3 <skill>/scripts/auto_thread.py set --max-threads 8
python3 <skill>/scripts/auto_thread.py stop            # capture first, then stop
python3 <skill>/scripts/auto_thread.py resume --note "use the staging key"
```

</details>

<details>
<summary><b>What a thread may do</b></summary>

- It follows your harness's permission rules. Nobody is there to answer a prompt, so anything that would ask is denied.
- It will not publish, pay, message people or delete data unless your goal says so. It stops and asks you.
- Modes that skip permission checks are refused.

</details>

<details>
<summary><b>Harnesses</b></summary>

- **Claude Code:** full support, with the CLI or the VS Code extension alone.
- **Others:** any agent with a one-shot command, through `--agent-cmd`. There is no context hook there, so each thread does one iteration and hands off.

</details>

<details>
<summary><b>Limits and traps</b></summary>

- Threads run on your machine. Sleep pauses them, and a restart needs a `resume`.
- Every thread pays for its own context. Set `--budget-usd` on a long goal.
- Do not edit the same files in another chat while a run is active.

</details>

## Files

- [`SKILL.md`](SKILL.md): what the agent reads
- [`INSTALL.md`](INSTALL.md): install, config and uninstall

<sub>Part of <a href="../../README.md">agnostic-skills</a> · MIT</sub>
