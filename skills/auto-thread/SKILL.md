---
name: auto-thread
description: Use when the owner wants work to carry on across several agent threads without them -- "auto thread", "auto thread iterate until <goal>", "keep going across threads", "continue on this for up to 5 threads". Starts a runner that opens one headless thread at a time; each works until its context limit, captures a handoff, and the next thread starts from it, until the goal is done, the thread cap (default 3, adjustable while it runs) is reached, or something needs the owner. Also covers status, stop, changing the cap, resuming a run, and answering a blocked one.
---

# Auto-thread: one goal, as many threads as it needs

A goal can outlast one thread, a usage limit or the owner's evening, and an agent cannot clear its own chat. So a
small runner outside the chat does it: start a thread, wait for its handoff, start the next one.

`<skill>` is the folder holding this file. The runner is `<skill>/scripts/auto_thread.py`, stdlib
`python3` (3.9+). `--help` lists every option.

## Start a run

"auto thread iterate until we have TestFlight and Play builds, up to 5 threads" becomes:

1. **Settle the goal.** Restate it as something a thread can check: `--done-when`. If a command can
   prove it, add `--check "<command>"`; the runner runs it before it accepts "done". Ask the owner
   only when two readings of the goal would lead to different work.
2. **Capture this chat first** when it holds anything the work needs, with the setup's usual capture
   step. Pass the handoff it writes as `--handoff`. Its iter number sets the thread names. With
   nothing to capture, use the newest existing handoff of that track, or none.
3. **Say what a thread may do.** Threads treat the goal as their whole authority: public releases,
   payments, messages to people, deletions and history rewrites are off unless the goal names them.
   Put in it what the owner allowed, and nothing they did not.
4. **Start it**, from the folder the work belongs to:

   ```sh
   python3 <skill>/scripts/auto_thread.py start \
     --goal "Signed TestFlight and Play internal builds of the app are uploaded" \
     --done-when "both stores list the new build as ready to test" \
     --handoff <absolute path> --max-threads 5
   ```

   The cap: "up to 5 threads" is 5, "3-5 threads" is 5, no number is the default of 3. This chat is
   not counted. A goal with many parts will hit the cap: put the parts in order, and say each one is merged or
   saved before the next begins, so a capped run still leaves finished work.
5. **Watch it for free.** Run `auto_thread.py wait <run>` as a background command: it costs no
   tokens and returns when the run ends. Then check that the last thread's capture reached every area the run
   touched, add what is missing, and tell the owner how it ended.
6. **Leave the work to the run.** Do not edit the same files from this chat while it is active.

**Show the settings, every time a run starts.** `start` prints them (goal, check, thread cap, handoff limit, budget, time per
thread, permissions, model, folder), each with how to change it. Give the owner that list as printed, plus the run id and
"say stop to end it". Do not wait for an answer: the defaults are fine, and the cap, limit and budget can change mid-run.

## While it runs

| The owner says | Run |
|---|---|
| "how is it going" | `status [RUN]` (threads, tokens, subagents, peak context, cost, handoff, a link to open each thread) |
| "give it 5 more", "cap it at 4" | `set [RUN] --max-threads N` (the new total) |
| "stop" | `stop [RUN]`: the thread captures at its next step, then the run ends |
| "stop right now" | `stop [RUN] --now`: ends the thread without a capture |
| "carry on" after it ended | `resume [RUN] [--max-threads N]` |
| the answer to a blocked run | `resume [RUN] --note "<the answer>"` |

`RUN` may be left out when only one run is active.

## How a run ends

| Status | Meaning | Next |
|---|---|---|
| `done` | A thread verified the goal, and `--check` passed if there is one | Check the evidence, tell the owner |
| `blocked` | Only the owner can move it on; the question is in `status` | Ask them, then `resume --note` |
| `capped` | Used every thread it was allowed | Say what is left; raise the cap if they want |
| `budget` | Reached `--budget-usd` (checked between threads, so it can overshoot by one) | The same |
| `stalled` | Two threads in a row ended with no report | Read the last log before resuming |
| `stopped`, `failed`, `dead` | Stopped, the runner hit an error, or the machine restarted | `resume` continues from the last handoff |

A usage limit does not end a run: the runner waits for the reset and resumes the same thread. A monthly spend cap or
an empty balance does: the run ends `stalled` with that message.

## What each thread is told

The runner writes the prompt (`start --dry-run` prints it): the goal, the handoff to read, how the
last thread ended, and the rules. In short: keep going until the hook says the context limit is
reached, take reversible decisions and record them, report blocked instead of guessing on the
owner's behalf, capture (the notes of every area it touched, then the handoff; the last thread too), then
`auto_thread.py report` as the last step. A thread that tries to finish
without a report is sent back up to three times.

The hook speaks twice: 40K before the limit it says to open nothing that needs much new reading, and at the limit it
says to capture. Finishing the step and capturing then take about 25K more, so a 160K thread ends near 185K.

**You are in such a thread** when `AUTO_THREAD_DIR` is set. Follow the run's prompt. Never start
another run from inside one.

## Limits worth knowing

- **Threads run on this machine.** Sleep pauses them; `--keep-awake` holds off idle sleep on macOS. A
  restart ends the runner, and `resume` picks it up.
- **Nobody answers permission prompts.** The default mode is `auto`: allowed by the setup's own rules,
  or denied. A run that needs something denied ends `blocked`. Bypass modes are refused.
- **Cost adds up unseen.** Each thread pays for its own context, and its subagents can cost as much again. Offer `--budget-usd` for a long goal.
- **It saves tokens when the other choice is one thread that keeps growing.** Every request there re-reads the whole chat.
  Auto-compaction limits that too, but it can be off, it fires late, and its summary of the whole chat can drop a detail the next step needs and keep what no longer matters. A handoff holds exactly what the next step needs, and can be checked. Against
  a thread that auto-compacts, expect far fewer cached reads and about the same cost. Work that fits in one thread is cheaper in one.
- **The handoff sets the cost.** Name the few files and line ranges the next step needs, and what not to read again.
- **Context limit:** `--ctx-k`, 160 by default, well before auto-compaction. Much lower is not cheaper: under about 140K a
  thread that reads a lot first spends its room warming up. `scripts/ctx_replay.py` prices limits on your own past threads.
- **Threads are not in the VS Code session list**, which hides headless sessions. `status` prints a link for each one.

## Harnesses

| Harness | Works | Note |
|---|---|---|
| Claude Code | yes | Finds the CLI, or the binary inside the VS Code extension. Context limit enforced by a hook that only the run's threads get. |
| Any agent with a one-shot command | with `--agent-cmd` | Reads the prompt on stdin, or takes `{prompt_file}` / `{prompt}`. No context hook: each thread is told to do one iteration. Usage limits and cost are not detected. |

Config keys, state files and per-harness notes: [`INSTALL.md`](./INSTALL.md).

## Add-ons

A setup may keep `addons/<name>.addon.md` beside this file with only its own delta. Read this file
first, then the add-on; the add-on wins on conflict.
