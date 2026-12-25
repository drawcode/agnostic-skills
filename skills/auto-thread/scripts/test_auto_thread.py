#!/usr/bin/env python3
"""Self-test of auto_thread.py: real runner, fake agents, temp state. No network, no tokens, about 10 s.

Usage: python3 test_auto_thread.py [--json]
Output: one line per check, or with --json {"ok", "checks": [{"name", "ok", "detail"}]}.
Exit codes: 0 every check passed, 1 a check failed, 2 bad arguments.
"""
import argparse
import json
import os
import subprocess
import sys
import tempfile
import time
from concurrent.futures import ThreadPoolExecutor

HERE = os.path.dirname(os.path.abspath(__file__))
SCRIPT = os.path.join(HERE, "auto_thread.py")
sys.path.insert(0, HERE)
import auto_thread as at  # noqa: E402

# argv: plan (comma list, one step per thread), folder for handoffs. The prompt arrives on stdin.
FAKE = r'''
import os, subprocess, sys, time
script, plan, out = sys.argv[1], sys.argv[2].split(","), sys.argv[3]
n = int(os.environ["AUTO_THREAD_N"])
open(os.path.join(out, "prompt-%d.txt" % n), "w").write(sys.stdin.read())
step = plan[min(n, len(plan)) - 1]
doc = os.path.join(out, "handoff-demo-iter%d.md" % (n + 5))
open(doc, "w").write("next")
def report(*a): sys.exit(subprocess.call([sys.executable, script, "report"] + list(a)))
if step == "go": report("--status", "continue", "--handoff", doc, "--note", "more")
if step == "done":
    open(os.path.join(out, "built-%d" % n), "w").close()
    report("--status", "done", "--handoff", doc, "--evidence", "checked")
if step == "ask": report("--status", "blocked", "--handoff", doc, "--note", "which key?")
if step == "hang": time.sleep(60)
if step == "slow": time.sleep(2); report("--status", "continue", "--handoff", doc, "--note", "more")
'''
CHECKS = []


def check(name, ok, detail=""):
    CHECKS.append({"name": name, "ok": bool(ok), "detail": "" if ok else str(detail)[-900:]})


class Box:
    def __init__(self, root):
        self.root, self.count = root, 0
        self.fake = os.path.join(root, "fake.py")
        with open(self.fake, "w", encoding="utf-8") as f:
            f.write(FAKE)
        self.env = {k: v for k, v in os.environ.items() if not k.startswith(("AUTO_THREAD", "THREAD_"))}
        self.env.update(AUTO_THREAD_STATE_DIR=os.path.join(root, "state"), AUTO_THREAD_POLL_SECONDS="0.1",
                        AUTO_THREAD_CONFIG=os.path.join(root, "none"), THREAD_COST_CONFIG=os.path.join(root, "none"))

    def cli(self, *args, **env):
        return subprocess.run([sys.executable, SCRIPT] + list(args), capture_output=True, text=True,
                              env=dict(self.env, **env), timeout=60)

    def start(self, plan, *args):
        self.count += 1
        self.out = os.path.join(self.root, f"out{self.count}")
        os.makedirs(self.out)
        agent = at.quote([sys.executable, self.fake, SCRIPT, plan, self.out])
        p = self.cli("start", "--goal", "build it", "--name", f"demo {self.count}", "--cwd", self.root,
                     "--agent-cmd", agent, "--json", *args)
        self.id = json.loads(p.stdout)["id"] if p.returncode == 0 else None
        return p

    def wait(self):
        p = self.cli("wait", self.id, "--json")
        return p.returncode, json.loads(p.stdout)

    def prompt(self, n):
        with open(os.path.join(self.out, f"prompt-{n}.txt"), encoding="utf-8") as f:
            return f.read()

    def until(self, test, seconds=15):
        end = time.time() + seconds
        while time.time() < end:
            run = json.loads(self.cli("status", self.id, "--json").stdout)
            if test(run):
                return run
            time.sleep(0.1)
        return run


def done_checks(b):
    b.start("go,go,done")
    code, run = b.wait()
    check("runs until done", code == 0 and run["status"] == "done" and len(run["threads"]) == 3, run)
    check("names follow the iter", [t["name"] for t in run["threads"]][1:] == ["demo 1 iter 6", "demo 1 iter 7"], run)
    check("next thread gets the handoff", "handoff-demo-iter6.md" in b.prompt(2), b.prompt(2))


def cap_checks(b):
    b.start("go", "--max-threads", "2")
    code, run = b.wait()
    check("cap stops it", code == 1 and run["status"] == "capped" and len(run["threads"]) == 2, run)
    check("last thread is told", "last thread the cap allows" in b.prompt(2) and
          "last thread the cap allows" not in b.prompt(1), b.prompt(2))
    check("resume needs a higher cap", b.cli("resume", b.id).returncode == 2)
    b.cli("resume", b.id, "--max-threads", "3")
    code, run = b.wait()
    check("resume with a higher cap", run["status"] == "capped" and len(run["threads"]) == 3, run)


def live_cap_checks(b):
    b.start("slow", "--max-threads", "2")
    b.until(lambda r: r["threads"])
    b.cli("set", b.id, "--max-threads", "3")
    check("cap changes while it runs", len(b.wait()[1]["threads"]) == 3)


def blocked_checks(b):
    b.start("ask,done")
    code, run = b.wait()
    check("blocked stops it with the question", run["status"] == "blocked" and run["reason"] == "which key?", run)
    b.cli("resume", b.id, "--note", "use key B")
    code, run = b.wait()
    check("the answer reaches the next thread", run["status"] == "done" and "use key B" in b.prompt(2), run)


def verify_checks(b):
    b.start("done", "--check", at.quote([sys.executable, "-c", "import os,sys;sys.exit(not os.path.exists('out1/built-2'))"]))
    code, run = b.wait()
    check("a failed check sends it back", run["status"] == "done" and len(run["threads"]) == 2 and
          "the check failed" in b.prompt(2), run)


def stall_checks(b):
    b.start("none")
    code, run = b.wait()
    check("two threads with no report stall it", run["status"] == "stalled" and len(run["threads"]) == 2, run)


def stop_checks(b):
    b.start("hang")
    b.until(lambda r: r["threads"])
    check("same name twice is refused", b.cli("start", "--goal", "x", "--name", f"demo {b.count}", "--agent-cmd", "x",
                                              "--cwd", b.root).returncode == 1)
    b.cli("stop", b.id, "--now")
    began = time.time()
    code, run = b.wait()
    check("stop --now ends the thread", run["status"] == "stopped" and time.time() - began < 20, run)


def guard_checks(b):
    bad = [("start", "--goal", "x", "--max-threads", "51"), ("start", "--goal", "x", "--max-threads", "0"),
           ("start", "--goal", "x", "--permission-mode", "bypassPermissions"), ("start", "--goal", "x", "--handoff", "nope.md"),
           ("report", "--status", "done"), ("status", "nope")]
    for args in bad:
        p = b.cli(*args)
        check("refused: " + " ".join(args), p.returncode == 2, p.stdout + p.stderr)
    p = b.cli("start", "--goal", "x", "--agent-cmd", "x", "--dry-run")
    check("settings are shown, 3 threads by default", "threads:         up to 3 " in p.stdout and "budget:" in p.stdout, p.stdout)
    p = b.cli("start", "--goal", "x", AUTO_THREAD_DIR=b.root)
    check("a thread cannot start a run", p.returncode == 2, p.stderr)
    p = b.cli("report", "--status", "done", AUTO_THREAD_DIR=b.root, AUTO_THREAD_N="1")
    check("done needs evidence", p.returncode == 2 and "evidence" in p.stderr, p.stderr)


def hook_checks(b):
    d = os.path.join(b.root, "hook")
    os.makedirs(d)
    at.save(os.path.join(d, "run.json"), {"ctx_k": 150})
    log = os.path.join(d, "t.jsonl")

    def context(*sizes):
        with open(log, "w", encoding="utf-8") as f:
            for k in sizes:
                f.write(json.dumps({"type": "assistant", "message": {"usage": {"cache_read_input_tokens": k * 1000}}}) + "\n")
            f.write(json.dumps({"type": "assistant", "isSidechain": True, "message": {"usage": {"input_tokens": 9}}}) + "\n")

    def fire(event="PostToolUse", **extra):
        p = subprocess.run([sys.executable, SCRIPT, "hook"], capture_output=True, text=True, timeout=30,
                           input=json.dumps(dict({"hook_event_name": event, "transcript_path": log}, **extra)),
                           env=dict(b.env, AUTO_THREAD_DIR=d, AUTO_THREAD_N="1"))
        return p.stdout

    context(60, 109)
    check("quiet under the limit", fire() == "")
    context(60, 112)
    early = fire()
    check("a heads-up before the limit, without a capture", "112K of 150K" in early and "limit reached:" not in early, early)
    context(60, 149)
    check("one heads-up only", fire() == "")
    context(60, 151)
    check("quiet for subagents", fire(agent_id="a") == "")
    check("tells the thread at the limit", "Context limit reached" in fire())
    check("tells it once", fire() == "")
    context(60, 175)
    check("tells it again 20K later", "Context limit reached" in fire())
    at.save(os.path.join(d, "hook-1.json"), {})
    check("a jump past the limit gets no late heads-up", "limit reached:" in fire() and fire() == "")
    context(140, 175)
    at.save(os.path.join(d, "hook-1.json"), {})
    check("leaves room over a heavy start", fire() == "")
    at.save(os.path.join(d, "control.json"), {"stop": "capture"})
    check("passes on a stop", "asked this run to stop" in fire())
    blocks = [bool(fire("Stop")) for _ in range(4)]
    check("no report: turn end refused three times", blocks == [True, True, True, False], blocks)
    at.save(os.path.join(d, "hook-1.json"), {})
    at.save(os.path.join(d, "report-1.json"), {"status": "done"})
    check("reported: turn may end", fire("Stop") == "")


def replay_checks(b):
    """ctx_replay.py on made-up transcripts: 12 threads that each grow by 100K tokens."""
    script, folder = os.path.join(os.path.dirname(SCRIPT), "ctx_replay.py"), os.path.join(b.root, "projects", "p")
    os.makedirs(folder)
    for t in range(12):
        with open(os.path.join(folder, f"{t}.jsonl"), "w", encoding="utf-8") as f:
            for i in range(51):
                edit = [{"type": "tool_use", "name": "Bash", "input": {"command": "sed -i s/a/b/ x"}} if t % 2 else
                        {"type": "tool_use", "name": "Edit"}] if i == 10 else [
                            {"type": "tool_use", "name": "Bash", "input": {"command": "cat x 2> /dev/null"}}]
                f.write(json.dumps({"type": "assistant", "message": {"id": f"m{t}-{i}", "model": "m", "content": edit, "usage": {
                    "cache_read_input_tokens": 20000 + 2000 * i, "output_tokens": 100}}}) + "\n")

    def run(*args):
        return subprocess.run([sys.executable, script, "--dir", os.path.dirname(folder)] + list(args),
                              capture_output=True, text=True, timeout=60)
    p = run("--goal-k", "400", "--limits", "50,200,300", "--json")
    got = json.loads(p.stdout or "{}")
    check("replay finds goals, warm-up and compacts", p.returncode == 0 and got["goals"] == 3 and got["warmup_k"] == 20
          and got["goal_growth_k"] == 400 and got["compacts_per_goal"] == 1, p.stdout + p.stderr)
    check("replay prices only limits with room to work", [bool(r["cost"]) for r in got["limits"]] == [False, True, True], got)
    lean = json.loads(run("--goal-k", "400", "--limits", "200", "--warmup-k", "2", "--json").stdout)
    check("a split reads less than one growing thread", got["limits"][1]["tokens"] < 1
          and got["limits"][1]["cost"] < got["limits"][1]["cost_vs_compacting"], got)
    check("a smaller warm-up is cheaper", lean["limits"][0]["cost"] < got["limits"][1]["cost"], (lean, got))
    check("replay says when there is too little to go on", run("--goal-k", "9000").returncode == 1)


def log_checks(b):
    log = os.path.join(b.root, "x.log")

    def facts(*rows):
        with open(log, "w", encoding="utf-8") as f:
            f.write("plain text\n" + "".join(json.dumps(r) + "\n" for r in rows))
        return at.read_log(log)
    limit = {"type": "rate_limit_event", "rate_limit_info": {"status": "rejected", "resetsAt": 1234}}
    got = facts(limit, {"type": "result", "is_error": True, "result": "You've hit your session limit", "total_cost_usd": 1.5})
    check("usage limit is seen", got["limited"] and got["reset"] == 1234 and got["cost"] == 1.5, got)
    got = facts(limit, {"type": "result", "is_error": False, "result": "ok"})
    check("a turn that finished is not limited", not got["limited"], got)
    got = facts(limit, {"type": "result", "is_error": True, "result": "You've hit your monthly spend limit"})
    check("a spend cap is not waited for", not got["limited"], got)

    def turn(i, size, **extra):
        return dict({"type": "assistant", "message": {"id": f"msg_{i}", "usage": {"cache_read_input_tokens": size}}}, **extra)
    got = facts(turn(1, 50), turn(1, 50), turn(2, 90), turn(3, 999, parent_tool_use_id="t"), {
        "type": "result", "result": "ok", "usage": {"cache_read_input_tokens": 140, "cache_creation_input_tokens": 7,
                                                    "input_tokens": 1, "output_tokens": 5}})["tokens"]
    check("tokens are counted once, subagents left out of the peak",
          got == {"requests": 2, "peak": 90, "read": 140, "written": 8, "out": 5}, got)
    use = {"cacheReadInputTokens": 140, "cacheCreationInputTokens": 7, "inputTokens": 1, "outputTokens": 5, "costUSD": 2}
    row = {"type": "result", "result": "ok", "total_cost_usd": 3, "modelUsage": {"big": use}, "usage": {
        "cache_read_input_tokens": 140, "cache_creation_input_tokens": 7, "input_tokens": 1, "output_tokens": 5}}
    alone = facts(turn(1, 50), row)
    row["modelUsage"]["small"] = dict(use, outputTokens=9, costUSD=1)
    more = facts(turn(1, 50), row)
    check("subagent tokens and cost by model are told apart", alone["subagents"] is None and more["models"] == {"big": 2, "small": 1}
          and more["subagents"] == {"read": 140, "written": 8, "out": 9}, (alone, more))
    check("model costs add up over a limit wait", at.add_tokens(more["models"], {"big": 1, "new": 4}) == {"big": 3, "small": 1, "new": 4})
    both = at.add_tokens(got, dict(got, peak=60))
    check("tokens add up over a limit wait", both["requests"] == 4 and both["peak"] == 90 and at.add_tokens(None, got) == got, both)
    env = at.child_env("d", 1)
    check("session env does not leak into threads", not [k for k in env if at.SESSION_ENV.match(k)])


def main():
    p = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    p.add_argument("--json", action="store_true")
    args = p.parse_args()
    parts = (done_checks, cap_checks, live_cap_checks, blocked_checks, verify_checks, stall_checks, stop_checks,
             guard_checks, hook_checks, log_checks, replay_checks)

    def run(part):
        """Each part has its own folder and state, so they can run side by side."""
        with tempfile.TemporaryDirectory() as root:
            try:
                part(Box(root))
            except Exception as e:
                check(part.__name__, False, f"{type(e).__name__}: {e}")
    with ThreadPoolExecutor(4) as pool:
        list(pool.map(run, parts))
    ok = all(c["ok"] for c in CHECKS)
    if args.json:
        print(json.dumps({"ok": ok, "checks": CHECKS}, indent=1))
    else:
        for c in CHECKS:
            print(("ok   " if c["ok"] else "FAIL ") + c["name"] + (f": {c['detail']}" if c["detail"] else ""))
        print(f"{sum(c['ok'] for c in CHECKS)} of {len(CHECKS)} passed")
    return 0 if ok else 1


if __name__ == "__main__":
    sys.exit(main())
