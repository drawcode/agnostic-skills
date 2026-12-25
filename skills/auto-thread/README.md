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
2. It works until its context limit, then captures what the next thread needs.
3. The runner starts the next thread from that handoff.
4. A thread says it is done, and your `--check` command confirms it.

## What it costs

About the same as one long thread, if handoffs are lean. You get work that carries on without you, not a smaller bill.

The same 80-step job, run once each way (Sonnet 5.6, list prices, all 80 answers right every time):

| | Threads | Cache read | New tokens | Cost | Time |
|---|---|---|---|---|---|
| One thread, auto-compacted once | 1 | 14.4M | 589K | $4.13 | 5.8 min |
| 200K limit (default) | 4 | 11.3M | 618K | $3.90 | 6.6 min |
| 100K limit | 7 | 9.0M | 663K | $3.89 | 8.2 min |

<details>
<summary><b>When it costs more</b></summary>

- That job needed almost no re-reading. In real work a new thread reads files before its first edit: a median of 57K tokens in our own threads.
- Replaying those threads as goals of about 800K tokens, a 200K limit came to 117% of one auto-compacting thread. With a 20K warm-up it came to 98%.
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
