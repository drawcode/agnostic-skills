#!/usr/bin/env python3
"""Work toward one goal across several agent threads: capture, hand off, start the next thread, repeat.

Part of the auto-thread skill (SKILL.md beside this folder). `start` launches a detached runner.
The runner starts one headless agent thread at a time. Each thread works until its context limit,
writes a handoff, and records an outcome with `report`; the runner then starts the next thread from
that handoff, until the goal is done, the thread cap is reached, or something needs the owner.

Commands:
  start --goal TEXT [options]     start a run (prints its id); --dry-run prints the first prompt instead
  status [RUN] [--json]           one run (default: the newest) and its threads
  list [--json]                   every run
  wait [RUN]                      block until the run ends, then print its status (run it in the background)
  set [RUN] --max-threads N       change the cap (or --ctx-k, --budget-usd) while it runs
  stop [RUN] [--now]              capture and stop after the current thread; --now ends the thread at once
  resume [RUN] [--note TEXT]      continue a run that ended; --note carries the owner's answer
  report --status S ...           called BY a thread as its last step (S: continue | done | blocked)
  hook                            Claude Code PostToolUse / Stop hook, wired only into the run's own threads

Start options:
  --done-when TEXT      what must be true for the goal to count as done
  --check CMD           command that proves it (exit 0); run when a thread reports done. Not a shell line.
  --handoff PATH        doc the first thread reads first; its iter number sets the thread names
  --name TEXT           thread name base ("My App" -> "My App iter 12"); default from the handoff or goal
  --max-threads N       new threads at most (3; hard limit 50)
  --ctx-k K             live context, in K tokens, at which a thread captures (160)
  --budget-usd USD      no new thread once the run's estimated cost reaches this (off)
  --thread-hours H      end a thread that runs longer than this (6)
  --permission-mode M   auto | acceptEdits | dontAsk (auto). Nobody answers prompts, so anything that
                        would ask is denied. Bypass modes are refused.
  --model M, --effort E passed to the agent; default: its own settings
  --cwd DIR             where the threads work (this folder)
  --agent-cmd CMD       another harness: a command that reads the prompt on stdin, or takes {prompt_file},
                        {prompt}, {name}. Such a thread has no context hook; it is told to stay small.
  --keep-awake          macOS: hold off idle sleep while the run is active

Config: env var, then KEY=value in ~/.config/auto-thread/config.env (%APPDATA%\\auto-thread on Windows;
AUTO_THREAD_CONFIG overrides), then the default. Keys: auto_thread_max_threads, auto_thread_ctx_k,
auto_thread_budget_usd, auto_thread_thread_hours, auto_thread_permission_mode, auto_thread_agent_cmd,
auto_thread_claude_bin, auto_thread_state_dir, auto_thread_capture_step(_file). The env var is the key in
capitals. With no capture step set, the thread-cost skill's one is used when it exists.

State: <state dir>/<run id>/ holds run.json, control.json, each thread's prompt, log and report.
Costs are the harness's own list-price estimates.
Exit codes: 0 ok (wait: the goal is done), 1 the run ended any other way or an operation failed, 2 bad input.
"""
import argparse
import glob
import json
import os
import re
import shlex
import shutil
import subprocess
import sys
import time
import uuid

SCRIPT = os.path.abspath(__file__)
HARD_CAP = 50
MAX_THREADS = 3
CTX_K = 160            # fewest tokens sit at 130 to 170; below 140 a heavy warm-up eats the saving
ROOM_K = 80            # least growth a thread gets, whatever it loads at the start
HEADS_UP_K = 40        # this long before the limit, a thread is told to open nothing big
ACTIVE = ("starting", "running", "waiting")
STATUSES = ("continue", "done", "blocked")
MODES = ("auto", "acceptEdits", "dontAsk")
POLL = float(os.environ.get("AUTO_THREAD_POLL_SECONDS") or 5)
STALE_S = 120          # no heartbeat for this long: the runner is gone
LINGER_S = 120         # a thread that reported and answered may stay open this long
LIMIT_WAIT_S = 1800    # usage limit with no reset time given
CHECK_S = 900          # longest a --check may run
MAX_STOP_BLOCKS = 3
# Set by the session that ran `start`; a new top-level thread must not inherit them.
SESSION_ENV = re.compile(
    r"^(CLAUDECODE|CLAUDE_PID|CLAUDE_EFFORT|CLAUDE_PROJECT_DIR|CLAUDE_AGENT_SDK_VERSION|CLAUDE_CODE_("
    r"ENTRYPOINT|SESSION_\w+|CHILD_\w+|MESSAGING_\w+|EXECPATH|SSE_PORT|HOST_\w+|STARTER_\w+|EMIT_\w+|"
    r"STARTUP_\w+|ENABLE_TASKS|ENABLE_SDK_\w+|QUESTION_PREVIEW_FORMAT))$")


# ---------- files and config ----------

def die(text, code=2):
    print(f"auto_thread: {text}", file=sys.stderr)
    sys.exit(code)


def load(path, default=None):
    try:
        with open(path, encoding="utf-8") as f:
            return json.load(f)
    except (OSError, ValueError):
        return {} if default is None else default


def save(path, data):
    tmp = f"{path}.{os.getpid()}.tmp"
    with open(tmp, "w", encoding="utf-8", newline="\n") as f:
        json.dump(data, f, indent=1)
    os.replace(tmp, path)


def config_file(skill, env):
    if os.environ.get(env):
        return os.path.expanduser(os.environ[env])
    if os.name == "nt" and os.environ.get("APPDATA"):
        return os.path.join(os.environ["APPDATA"], skill, "config.env")
    base = os.environ.get("XDG_CONFIG_HOME") or os.path.join(os.path.expanduser("~"), ".config")
    return os.path.join(base, skill, "config.env")


def read_config(path):
    out = {}
    try:
        with open(path, encoding="utf-8") as f:
            for line in f:
                line = line.strip()
                if line and not line.startswith("#") and "=" in line:
                    key, val = line.split("=", 1)
                    out[key.replace("export ", "").strip()] = val.strip().strip("'\"")
    except (OSError, UnicodeDecodeError):
        pass
    return out


def cfg(key, default=None):
    val = os.environ.get(key.upper()) or read_config(config_file("auto-thread", "AUTO_THREAD_CONFIG")).get(key)
    return val if val not in (None, "") else default


def cfg_num(key, default):
    val = cfg(key)
    try:
        return default if val is None else float(val)
    except ValueError:
        die(f"{key} is not a number: {val}")


def state_root():
    base = cfg("auto_thread_state_dir")
    if base:
        return os.path.expanduser(base)
    if os.name == "nt" and os.environ.get("LOCALAPPDATA"):
        return os.path.join(os.environ["LOCALAPPDATA"], "auto-thread")
    xdg = os.environ.get("XDG_STATE_HOME") or os.path.join(os.path.expanduser("~"), ".local", "state")
    return os.path.join(xdg, "auto-thread")


CAPTURE_DEFAULT = (
    "update the project's own notes for every area this thread touched (feature list, plan, how-to docs), then "
    "write a handoff beside them (what is done, the current state, decisions, open questions, next steps), so a "
    "fresh thread can continue from it alone, and commit them if they live in a repo")


def capture_step():
    own = (cfg("auto_thread_capture_step"), cfg("auto_thread_capture_step_file"))
    shared = read_config(config_file("thread-cost", "THREAD_COST_CONFIG"))
    for text, path in (own, (shared.get("thread_capture_step"), shared.get("thread_capture_step_file"))):
        if text:
            return text.strip().rstrip(".")
        if path:
            try:
                with open(os.path.expanduser(path), encoding="utf-8") as f:
                    return " ".join(f.read().split()).rstrip(".")
            except OSError:
                print(f"auto_thread: capture step file not readable: {path}", file=sys.stderr)
    return CAPTURE_DEFAULT


# ---------- runs ----------

def runs():
    found = [load(p) for p in glob.glob(os.path.join(state_root(), "*", "run.json"))]
    return sorted((r for r in found if r.get("id")), key=lambda r: r["created"])


def run_dir(run_id):
    return os.path.join(state_root(), run_id)


def effective(run):
    """Status as seen from outside: an active run with no heartbeat has lost its runner."""
    if run["status"] in ACTIVE and time.time() - run.get("heartbeat", 0) > STALE_S:
        return "dead"
    return run["status"]


def pick(run_id):
    every = runs()
    if run_id:
        hits = [r for r in every if r["id"] == run_id] or [r for r in every if r["id"].startswith(run_id)]
        if len(hits) != 1:
            die(f"{'no' if not hits else 'more than one'} run matches {run_id}")
        return hits[0]
    if not every:
        die("no runs yet")
    active = [r for r in every if effective(r) in ACTIVE]
    if len(active) > 1:
        die("several runs are active, name one: " + ", ".join(r["id"] for r in active))
    return (active or every)[-1]


def iter_of(path):
    m = re.search(r"iter[-_ ]?(\d+)", os.path.basename(path or ""))
    return int(m.group(1)) if m else None


def thread_name(run, n):
    it = iter_of(run.get("handoff"))
    return f"{run['name']} iter {it}" if it is not None else f"{run['name']} thread {n}"


def default_name(handoff, goal):
    m = re.match(r"(?:context-)?(?:handoff-)?(.+?)[-_ ]?iter[-_ ]?\d+", os.path.basename(handoff or ""))
    return m.group(1).replace("-", " ").strip() if m else " ".join(goal.split()[:6])


def slug(text):
    return re.sub(r"[^a-z0-9]+", "-", text.lower()).strip("-")[:32] or "run"


def total_cost(run):
    return sum(t.get("cost") or 0 for t in run["threads"])


# ---------- the thread's prompt ----------

def build_prompt(run, n, cap, hooks=True):
    lines = [f"Auto-thread run {run['id']}: thread {n} of at most {cap}. You run unattended; nobody reads this "
             "chat or answers questions while you work.", "", "Goal, from the owner:", run["goal"]]
    if run.get("done_when"):
        lines += ["", f"Done when: {run['done_when']}"]
    if run.get("check"):
        lines += ["", f"After you report done, this command must exit 0: `{run['check']}`"]
    if run.get("handoff"):
        lines += ["", f"Read this handoff first and resume its next steps: {run['handoff']}",
                  "Then read only what the next step needs. Everything you load is paid for again on every request."]
    last = run["threads"][-1] if run["threads"] else None
    if last:
        lines += ["", f"The previous thread ended as \"{last['status']}\": {last.get('note') or 'no note'}"]
        if last["status"] == "no report":
            lines.append("It left no report, so its work may be uncaptured. Check git status and recent commits "
                         f"before continuing. Its log: {last['log']}")
        if last.get("check_output"):
            lines += ["It reported done, but the check failed:", last["check_output"]]
    if run.get("owner_note"):
        lines += ["", f"New from the owner: {run['owner_note']}"]
    size = ("A hook tells you when your context reaches its limit. Until then keep going: do not stop at a "
            "milestone while work remains." if hooks else
            "Nothing measures your context for you. Do one iteration of work (about 40 tool calls at most), then "
            "capture.")
    lines += ["", "How to work:",
              f"- {size}",
              "- Land finished work as you go: commit it, and merge it where the goal allows. Do not save that for a "
              "later thread; the run can end at its cap.",
              "- Where a choice is reversible, take the sensible one and record it in the handoff. If only the owner "
              "can decide, finish everything else first, then report blocked with the question.",
              "- The goal is your whole authority. Do not publish or release to the public, pay, message people, "
              "delete data or rewrite history unless the goal says so; report blocked instead. A denied tool call "
              "is a no, not a problem to route around.",
              "- If the last two iterations were stuck on the same obstacle, do not try a third time: report blocked.",
              "- Waiting on something outside (a build, a review): capture and report continue with --wait-min, "
              "rather than polling for long. Leave no background work running when you finish.",
              "- Do not start another auto-thread run, and do not tell the owner to clear the chat.",
              "", "When the goal is done, you are blocked, or your context limit is reached:",
              f"1. Capture, in every thread, the last one included: {capture_step()}. In the handoff, name the few files (and line ranges) the next step needs, "
              "and what need not be read again.",
              "2. As your very last step, report. Notes are one or two plain sentences:",
              f"   {report_command()} --status continue --handoff <absolute path> --note \"<what is next>\" [--wait-min N]",
              f"   {report_command()} --status done --handoff <absolute path> --evidence \"<what you checked, and the result>\"",
              f"   {report_command()} --status blocked --handoff <absolute path> --note \"<the question, or what is needed>\"",
              "Report done only for what you verified yourself. The next thread starts from the handoff alone."]
    if n >= cap:
        lines += ["", "This is the last thread the cap allows. Land what is already finished before you start anything new. "
                  "If work will remain, leave the handoff ready for the owner."]
    return "\n".join(lines) + "\n"


def quote(parts):
    return subprocess.list2cmdline(parts) if os.name == "nt" else " ".join(shlex.quote(p) for p in parts)


def report_command():
    return quote([sys.executable or "python3", SCRIPT, "report"])


# ---------- launching a thread ----------

def find_claude():
    given = cfg("auto_thread_claude_bin")
    if given:
        return os.path.expanduser(given)
    home = os.path.expanduser("~")
    exe = "claude.exe" if os.name == "nt" else "claude"
    found = shutil.which("claude") or next(
        (p for p in (os.path.join(home, ".local", "bin", exe),) if os.path.isfile(p)), None)
    if found:
        return found
    # The VS Code extension carries its own binary; its folder changes with every update.
    bundled = [p for root in (".vscode", ".vscode-insiders", ".cursor", ".windsurf") for p in glob.glob(os.path.join(
        home, root, "extensions", "anthropic.claude-code-*", "resources", "native-binary", exe))]
    return max(bundled, key=os.path.getmtime) if bundled else None


def child_env(d, n):
    env = {k: v for k, v in os.environ.items() if not SESSION_ENV.match(k)}
    env.update(AUTO_THREAD_DIR=d, AUTO_THREAD_N=str(n),
               # The run's own hook does the capture, and an idle waiter would hold the process open.
               THREAD_COST_CAPTURE_AT="1000000", THREAD_CTX_CAPTURE_K="1000000", THREAD_CTX_GROWTH_K="0",
               THREAD_IDLE_CAPTURE_MIN="0", THREAD_IDLE_CAPTURE_MIN_COST="1000000")
    return env


def hook_settings():
    cmd = {"type": "command", "command": quote([sys.executable or "python3", SCRIPT, "hook"]), "timeout": 20}
    return {"hooks": {"PostToolUse": [{"hooks": [cmd]}], "Stop": [{"hooks": [cmd]}]}}


def claude_command(run, d, name, session, resume):
    binary = find_claude()
    if not binary:
        raise RuntimeError("no claude binary found; install the CLI or set auto_thread_claude_bin")
    settings = os.path.join(d, "settings.json")
    save(settings, hook_settings())
    cmd = [binary, "-p", "--output-format", "stream-json", "--verbose", "--settings", settings,
           "--permission-mode", run["permission_mode"], "--permission-prompts", "none"]
    cmd += ["--resume", session] if resume else ["--session-id", session, "--name", name]
    for flag in ("model", "effort"):
        if run.get(flag):
            cmd += [f"--{flag}", run[flag]]
    return cmd


def custom_command(run, prompt_file, prompt, name):
    fill = {"{prompt_file}": prompt_file, "{prompt}": prompt, "{name}": name}
    out = []
    for part in shlex.split(run["agent_cmd"], posix=os.name != "nt"):
        out.append(re.sub(r"\{(prompt_file|prompt|name)\}", lambda m: fill[m.group(0)], part))
    return out


def read_log(path):
    """The facts the runner needs from a stream-json log; harmless on plain text."""
    out = {"cost": None, "result": None, "is_error": False, "reset": None, "limited": False, "tokens": None,
           "subagents": None, "models": None}
    seen, peak, usage, models = set(), 0, {}, {}
    try:
        with open(path, encoding="utf-8", errors="replace") as f:
            for line in f:
                now = usage_context(line)
                if now:
                    peak = max(peak, now)
                    seen.add(line_id(line))
                    continue
                if '"rate_limit_event"' not in line and '"result"' not in line:
                    continue
                try:
                    o = json.loads(line)
                except ValueError:
                    continue
                if not isinstance(o, dict):
                    continue
                if o.get("type") == "rate_limit_event":
                    info = o.get("rate_limit_info") or {}
                    out["reset"] = info.get("resetsAt") or out["reset"]
                    out["limited"] = info.get("status") == "rejected"
                elif o.get("type") == "result":
                    out.update(result=str(o.get("result") or ""), is_error=bool(o.get("is_error")),
                               cost=o.get("total_cost_usd"))
                    usage, models = o.get("usage") or {}, o.get("modelUsage") or {}
    except OSError:
        pass
    if seen:
        out["tokens"] = {"requests": len(seen), "peak": peak, "read": usage.get("cache_read_input_tokens") or 0,
                         "written": (usage.get("cache_creation_input_tokens") or 0) + (usage.get("input_tokens") or 0),
                         "out": usage.get("output_tokens") or 0}
        # `usage` is the main thread alone; `modelUsage` is everything the cost covers.
        def rest(*keys):
            return sum(m.get(k) or 0 for m in models.values() for k in keys)
        sub = {"read": rest("cacheReadInputTokens") - out["tokens"]["read"],
               "written": rest("cacheCreationInputTokens", "inputTokens") - out["tokens"]["written"],
               "out": rest("outputTokens") - out["tokens"]["out"]}
        if sub["out"] > 0:
            out["subagents"] = {k: max(0, v) for k, v in sub.items()}
    if models:
        out["models"] = {name: round(m.get("costUSD") or 0, 4) for name, m in models.items()}
    text = out["result"] or ""
    # Only a failed turn counts: a warning, or extra usage taking over, is not a stop.
    # A spend cap or an empty balance does not come back by itself in hours: let the run stall with that text.
    out["limited"] = out["is_error"] and not re.search(r"spend limit|credit", text, re.I) and (out["limited"] or bool(
        re.search(r"(hit|reached) your .{0,30}limit|usage limit|limit reached", text, re.I)))
    return out


def add_tokens(a, b):
    """Two parts of one thread, before and after a usage limit."""
    if not a or not b:
        return a or b
    return {k: max(a[k], b[k]) if k == "peak" else a.get(k, 0) + b.get(k, 0) for k in {**a, **b}}


def end_process(proc):
    if proc.poll() is not None:
        return
    proc.terminate()
    try:
        proc.wait(20)
    except subprocess.TimeoutExpired:
        proc.kill()
        proc.wait()


class Superseded(Exception):
    """`resume` started another runner for this run (this one had been asleep); leave quietly."""


class Runner:
    def __init__(self, d, lease):
        self.d, self.lease = d, lease
        self.path = os.path.join(d, "run.json")
        self.run = load(self.path)
        self.beat = 0

    def control(self):
        ctl = load(os.path.join(self.d, "control.json"))
        if ctl.get("runner") != self.lease:
            raise Superseded()
        return ctl

    def cap(self):
        return int(self.control().get("max_threads") or self.run["max_threads"])

    def write(self, **fields):
        self.run.update(fields)
        self.run["heartbeat"] = self.beat = time.time()
        save(self.path, self.run)

    def tick(self):
        time.sleep(POLL)
        self.control()
        if time.time() - self.beat > 30:
            self.write()

    def pause(self, seconds, why):
        """Wait, staying responsive to stop. False when a stop was asked for."""
        until = time.time() + seconds
        self.write(status="waiting", waiting_for=why, waiting_until=until)
        while time.time() < until:
            if self.control().get("stop"):
                return False
            self.tick()
        self.write(status="running", waiting_for=None, waiting_until=None)
        return True

    def finish(self, status, reason):
        self.write(status=status, reason=reason, ended=time.time(), waiting_for=None, waiting_until=None)

    def process(self, n, attempt, name, session, prompt):
        """Run one agent process to its end; returns its log facts."""
        stem = os.path.join(self.d, f"thread-{n}" + (f"-{attempt}" if attempt else ""))
        prompt_file, log = stem + ".prompt.md", stem + ".log"
        with open(prompt_file, "w", encoding="utf-8", newline="\n") as f:
            f.write(prompt)
        if self.run.get("agent_cmd"):
            cmd = custom_command(self.run, prompt_file, prompt, name)
        else:
            cmd = claude_command(self.run, self.d, name, session, resume=attempt > 0)
        self.run["threads"][-1]["log"] = log
        self.write()
        report = os.path.join(self.d, f"report-{n}.json")
        started, answered = time.time(), None
        with open(prompt_file, encoding="utf-8") as fin, open(log, "wb") as fout:
            proc = subprocess.Popen(cmd, stdin=fin, stdout=fout, stderr=subprocess.STDOUT,
                                    cwd=self.run["cwd"], env=child_env(self.d, n))
            ended_by = None
            try:
                while proc.poll() is None and not ended_by:
                    self.tick()
                    if self.control().get("stop") == "now":
                        ended_by = "stopped by the owner"
                    elif time.time() - started > self.run["thread_hours"] * 3600:
                        ended_by = f"ran past {self.run['thread_hours']:g} h"
                    elif os.path.exists(report):
                        # Reported and answered, but something (a hook, a stray task) keeps it open.
                        if answered is None and (self.run.get("agent_cmd") or read_log(log)["result"] is not None):
                            answered = time.time()
                        if answered and time.time() - answered > LINGER_S:
                            ended_by = "finished"
            finally:
                end_process(proc)
        facts = read_log(log)
        facts.update(ended_by=ended_by, exit=proc.returncode)
        return facts

    def thread(self):
        """One thread, resumed in place after a usage limit. Returns its record."""
        n = len(self.run["threads"]) + 1
        name, session = thread_name(self.run, n), str(uuid.uuid4())
        prompt = build_prompt(self.run, n, self.cap(), hooks=not self.run.get("agent_cmd"))
        rec = {"n": n, "name": name, "session": None if self.run.get("agent_cmd") else session,
               "status": "running", "started": time.time(), "cost": 0}
        self.run["threads"].append(rec)
        self.write(status="running", owner_note=None)
        attempt = 0
        while True:
            facts = self.process(n, attempt, name, session, prompt)
            rec["cost"] = round((rec["cost"] or 0) + (facts["cost"] or 0), 4)
            for k in ("tokens", "subagents", "models"):
                rec[k] = add_tokens(rec.get(k), facts[k])
            rep = load(os.path.join(self.d, f"report-{n}.json"))
            if rep or not facts["limited"] or facts["ended_by"] or attempt >= 20:
                break
            wait = max(60, float(facts["reset"]) - time.time() + 60) if facts["reset"] else LIMIT_WAIT_S
            if not self.pause(wait, "the usage limit to reset"):
                break
            attempt += 1
            prompt = "The usage limit has reset. Continue where you stopped; the run's rules still apply.\n"
        rec["ended"] = time.time()
        if rep:
            rec.update({k: rep.get(k) for k in ("status", "handoff", "note", "evidence", "wait_min") if rep.get(k)})
            self.run["handoff"] = rep.get("handoff") or self.run.get("handoff")
        else:
            tail = (facts["result"] or "").strip()[-300:]
            rec.update(status="no report", note=facts["ended_by"] or tail or f"agent exited with {facts['exit']}")
        self.write()
        return rec

    def check(self, rec):
        """Run the owner's check. True when it passes or there is none."""
        if not self.run.get("check"):
            return True
        log, started = os.path.join(self.d, f"check-{rec['n']}.log"), time.time()
        try:
            with open(log, "wb") as out:
                proc = subprocess.Popen(shlex.split(self.run["check"], posix=os.name != "nt"), cwd=self.run["cwd"],
                                        stdin=subprocess.DEVNULL, stdout=out, stderr=subprocess.STDOUT)
                try:
                    while proc.poll() is None and time.time() - started < CHECK_S:
                        self.tick()
                    timed_out = proc.poll() is None
                finally:
                    end_process(proc)
            with open(log, encoding="utf-8", errors="replace") as f:
                text = f"{'timed out' if timed_out else f'exit {proc.returncode}'}\n{f.read()[-1500:]}"
            ok = proc.returncode == 0 and not timed_out
        except (OSError, ValueError) as e:
            ok, text = False, str(e)
        rec["check_ok"] = ok
        if not ok:
            rec["check_output"] = text
        self.write()
        return ok

    def loop(self):
        while True:
            ctl, used = self.control(), len(self.run["threads"])
            budget = ctl.get("budget_usd") or self.run.get("budget_usd")
            if ctl.get("stop"):
                return self.finish("stopped", "the owner stopped it")
            if used >= self.cap():
                return self.finish("capped", f"used all {used} threads; raise the cap and resume to continue")
            if budget and total_cost(self.run) >= budget:
                return self.finish("budget", f"~${total_cost(self.run):.2f} (est.) reached the ${budget:g} budget")
            rec = self.thread()
            if rec["status"] == "blocked":
                return self.finish("blocked", rec.get("note") or "blocked")
            if rec["status"] == "done":
                if self.check(rec):
                    return self.finish("done", rec.get("evidence") or "done")
            elif rec["status"] == "no report" and not self.control().get("stop"):
                if used and self.run["threads"][-2]["status"] == "no report":
                    return self.finish("stalled", f"two threads in a row left no report: {rec['note']}")
            elif rec.get("wait_min"):
                self.pause(rec["wait_min"] * 60, rec.get("note") or "a wait the thread asked for")


def cmd_run(args):
    runner = Runner(args.dir, args.lease)
    try:
        runner.loop()
    except Superseded:
        return 0
    except Exception as e:  # leave a readable end state, whatever went wrong
        runner.finish("failed", f"{type(e).__name__}: {e}")
        raise
    return 0


def launch(d, keep_awake):
    lease = uuid.uuid4().hex
    control = os.path.join(d, "control.json")
    save(control, dict(load(control), runner=lease))
    cmd = [sys.executable or "python3", SCRIPT, "_run", d, lease]
    if keep_awake and shutil.which("caffeinate"):
        cmd = ["caffeinate", "-i"] + cmd
    extra = {"creationflags": 0x00000008 | 0x00000200} if os.name == "nt" else {"start_new_session": True}
    with open(os.path.join(d, "runner.log"), "ab") as log:
        subprocess.Popen(cmd, stdin=subprocess.DEVNULL, stdout=log, stderr=log, close_fds=True, **extra)


# ---------- commands ----------

def refuse_nested():
    if os.environ.get("AUTO_THREAD_DIR"):
        die("a thread of a run cannot start, change or resume runs")


def positive(value, name):
    if value is not None and value <= 0:
        die(f"{name} must be above 0")


def cap_value(n):
    if not 1 <= n <= HARD_CAP:
        die(f"--max-threads must be 1 to {HARD_CAP}")
    return int(n)


def settings(run):
    """What a run will use, one setting a line, with the way to change it."""
    rows = [("goal", run["goal"], ""),
            ("done when", run["done_when"] or "the thread judges the goal is met", ""),
            ("check", run["check"] or "none", "" if run["check"] else "--check CMD proves it"),
            ("threads", f"up to {run['max_threads']}", "set --max-threads N, also while it runs"),
            ("handoff at", "after one step of work" if run["agent_cmd"] else f"{run['ctx_k']:g}K context",
             "" if run["agent_cmd"] else "set --ctx-k K, also while it runs"),
            ("budget", f"${run['budget_usd']:g}" if run["budget_usd"] else "no limit", "set --budget-usd N, also while it runs"),
            ("time per thread", f"up to {run['thread_hours']:g} hours", "--thread-hours H"),
            ("permissions", run["permission_mode"], "anything that would ask is denied"),
            ("model", run["model"] or "your default", "--model NAME"),
            ("folder", run["cwd"], "--cwd DIR"),
            ("handoff in", run["handoff"] or "none, starts from the goal", "")]
    if run["effort"]:
        rows.insert(9, ("effort", run["effort"], "--effort LEVEL"))
    if run["agent_cmd"]:
        rows = [r for r in rows if r[0] not in ("permissions", "model")] + [("agent", run["agent_cmd"], "")]
    return "\n".join(f"  {k + ':':17}{v}" + (f"   ({how})" if how else "") for k, v, how in rows)


def cmd_start(args):
    refuse_nested()
    cwd = os.path.abspath(os.path.expanduser(args.cwd))
    handoff = os.path.abspath(os.path.expanduser(args.handoff)) if args.handoff else None
    if not args.goal.strip():
        die("--goal is empty")
    if not os.path.isdir(cwd):
        die(f"no such folder: {cwd}")
    if handoff and not os.path.isfile(handoff):
        die(f"no such handoff: {handoff}")
    if args.permission_mode not in MODES:
        die(f"permission mode must be one of {', '.join(MODES)}")
    for name in ("ctx_k", "budget_usd", "thread_hours"):
        positive(getattr(args, name), name)
    if not args.agent_cmd and not find_claude():
        die("no claude binary found; install the CLI, set auto_thread_claude_bin, or pass --agent-cmd")
    name = args.name or default_name(handoff, args.goal)
    now = time.time()
    run = {"id": f"{slug(name)}-{time.strftime('%m%d-%H%M%S')}", "name": name, "goal": args.goal.strip(),
           "done_when": args.done_when, "check": args.check, "handoff": handoff, "cwd": cwd,
           "max_threads": cap_value(args.max_threads), "ctx_k": args.ctx_k, "budget_usd": args.budget_usd,
           "thread_hours": args.thread_hours, "permission_mode": args.permission_mode, "model": args.model,
           "effort": args.effort, "agent_cmd": args.agent_cmd, "keep_awake": args.keep_awake,
           "status": "starting", "created": now, "heartbeat": now, "threads": []}
    if args.dry_run:
        print(settings(run) + "\n")
        print(build_prompt(run, 1, run["max_threads"], hooks=not args.agent_cmd))
        return 0
    clash = [r["id"] for r in runs() if r["name"] == name and effective(r) in ACTIVE]
    if clash:
        die(f"a run with this name is active: {clash[0]}", 1)
    d = run_dir(run["id"])
    os.makedirs(d)
    save(os.path.join(d, "run.json"), run)
    launch(d, args.keep_awake)
    print(json.dumps(run, indent=1) if args.json else
          f"started {run['id']}\n{settings(run)}\nstate: {d}")
    return 0


def clock(ts):
    return time.strftime("%m-%d %H:%M", time.localtime(ts)) if ts else "?"


def short(n):
    return f"{n / 1e6:.1f}M" if n >= 999_500 else f"{n / 1000:.0f}K"


def describe(run):
    ctl = load(os.path.join(run_dir(run["id"]), "control.json"))
    cap = ctl.get("max_threads") or run["max_threads"]
    status = effective(run)
    lines = [f"{run['id']}: {status}, thread {len(run['threads'])} of {cap}, ~${total_cost(run):.2f} (est.)",
             f"goal: {run['goal']}"]
    if status == "dead":
        lines.append("the runner is gone (restart, sleep or crash); `resume` continues from the last handoff")
    elif status == "waiting":
        lines.append(f"waiting until {clock(run.get('waiting_until'))} for {run.get('waiting_for')}")
    elif run.get("reason"):
        lines.append(f"why: {run['reason']}")
    if ctl.get("stop") and status in ACTIVE:
        lines.append("stopping after this capture")
    for t in run["threads"]:
        lines.append(f"  {t['n']}. {t['name']}: {t['status']}, {clock(t['started'])} to "
                     f"{clock(t.get('ended')) if t.get('ended') else 'now'}, ~${t.get('cost') or 0:.2f}"
                     + (f". {t['note']}" if t.get("note") else ""))
        k = t.get("tokens")
        if k:
            lines.append(f"     {k['requests']} requests, peak context {short(k['peak'])}; tokens: {short(k['read'])} "
                         f"cache read, {short(k['written'])} new, {short(k['out'])} out")
        k, models = t.get("subagents"), t.get("models") or {}
        if k:
            lines.append(f"     subagents, on top: {short(k['read'])} cache read, {short(k['written'])} new, "
                         f"{short(k['out'])} out" + (". Cost by model: " + ", ".join(
                             f"{m} ~${usd:.2f}" for m, usd in sorted(models.items(), key=lambda x: -x[1]))
                             if len(models) > 1 else ""))
        if t.get("session"):
            lines.append(f"     open: vscode://anthropic.claude-code/open?session={t['session']}"
                         f"  or  claude --resume {t['session']}")
    if run.get("handoff"):
        lines.append(f"handoff: {run['handoff']}")
    return "\n".join(lines)


def show(run, as_json):
    print(json.dumps(dict(run, status=effective(run)), indent=1) if as_json else describe(run))


def cmd_status(args):
    show(pick(args.run), args.json)
    return 0


def cmd_list(args):
    rows = [{"id": r["id"], "status": effective(r), "threads": len(r["threads"]), "cost_usd": round(total_cost(r), 2),
             "goal": r["goal"]} for r in runs()]
    if args.json:
        print(json.dumps(rows, indent=1))
    else:
        print("\n".join(f"{r['id']}  {r['status']}  {r['threads']} threads  ~${r['cost_usd']:.2f}  {r['goal'][:70]}"
                        for r in rows) or "no runs")
    return 0


def cmd_wait(args):
    run_id = pick(args.run)["id"]
    path, dead = os.path.join(run_dir(run_id), "run.json"), 0
    while True:
        run = load(path)
        status = effective(run) if run else "dead"
        if status not in ACTIVE:
            # After the machine wakes from sleep the runner needs a moment to beat again.
            dead += 1
            if status != "dead" or dead > 60 / POLL:
                break
        else:
            dead = 0
        time.sleep(POLL)
    show(run, args.json)
    return 0 if status == "done" else 1


def change(run, **fields):
    path = os.path.join(run_dir(run["id"]), "control.json")
    ctl = load(path)
    ctl.update(fields)
    save(path, {k: v for k, v in ctl.items() if v is not None})


def cmd_set(args):
    refuse_nested()
    run = pick(args.run)
    fields = {k: v for k, v in (("max_threads", args.max_threads), ("ctx_k", args.ctx_k),
                                ("budget_usd", args.budget_usd)) if v is not None}
    if not fields:
        die("nothing to set: give --max-threads, --ctx-k or --budget-usd")
    if "max_threads" in fields:
        cap_value(fields["max_threads"])
    for k, v in fields.items():
        positive(v, k)
    change(run, **fields)
    print(f"{run['id']}: " + ", ".join(f"{k} = {v:g}" for k, v in fields.items())
          + ("" if effective(run) in ACTIVE else f" (the run is {effective(run)}; `resume` continues it)"))
    return 0


def cmd_stop(args):
    refuse_nested()
    run = pick(args.run)
    if effective(run) not in ACTIVE:
        die(f"{run['id']} is not active ({effective(run)})", 1)
    change(run, stop="now" if args.now else "capture")
    print(f"{run['id']}: " + ("ending the thread now" if args.now else "the thread captures at its next step, then the run stops"))
    return 0


def cmd_resume(args):
    refuse_nested()
    run = pick(args.run)
    status = effective(run)
    if status in ACTIVE:
        die(f"{run['id']} is still active", 1)
    if status == "done" and not args.note:
        die(f"{run['id']} is done; give --note with what is left to do")
    d = run_dir(run["id"])
    if args.max_threads is not None:
        cap_value(args.max_threads)
    handoff = os.path.abspath(os.path.expanduser(args.handoff)) if args.handoff else run.get("handoff")
    if args.handoff and not os.path.isfile(handoff):
        die(f"no such handoff: {handoff}")
    cap = args.max_threads or load(os.path.join(d, "control.json")).get("max_threads") or run["max_threads"]
    if len(run["threads"]) >= cap:
        die(f"{run['id']} used {len(run['threads'])} of {cap} threads; pass a higher --max-threads")
    for t in run["threads"]:
        if t["status"] == "running":
            t.update(status="no report", note="the runner died during this thread", ended=run["heartbeat"])
    run.update(status="starting", reason=None, ended=None, handoff=handoff, owner_note=args.note, heartbeat=time.time())
    save(os.path.join(d, "run.json"), run)
    change(run, stop=None, max_threads=args.max_threads or cap)
    launch(d, run.get("keep_awake"))
    print(f"resumed {run['id']} at thread {len(run['threads']) + 1} of {cap}")
    return 0


def cmd_report(args):
    d, n = os.environ.get("AUTO_THREAD_DIR"), os.environ.get("AUTO_THREAD_N")
    if not d or not n:
        die("report only works inside a thread of a run")
    handoff = os.path.abspath(os.path.expanduser(args.handoff)) if args.handoff else None
    if handoff and not os.path.isfile(handoff):
        die(f"no such handoff: {handoff}")
    if args.status == "continue" and not handoff:
        die("continue needs --handoff: the next thread starts from it")
    if args.status == "done" and not args.evidence:
        die("done needs --evidence: what you checked and the result")
    if args.status == "blocked" and not args.note:
        die("blocked needs --note: the question, or what is needed")
    if args.wait_min is not None and not 0 <= args.wait_min <= 1440:
        die("--wait-min must be 0 to 1440")
    save(os.path.join(d, f"report-{n}.json"), {"status": args.status, "handoff": handoff, "note": args.note,
                                              "evidence": args.evidence, "wait_min": args.wait_min, "time": time.time()})
    print(f"recorded: {args.status}. End your turn now with one line saying what happened.")
    return 0


# ---------- the threads' hook ----------

def usage_context(line):
    """Live context of a main-thread assistant line, or None."""
    if '"assistant"' not in line or '"usage"' not in line:
        return None
    try:
        o = json.loads(line)
    except ValueError:
        return None
    if o.get("type") != "assistant" or o.get("isSidechain") or o.get("parent_tool_use_id"):
        return None
    msg = o.get("message") or {}
    u = msg.get("usage") or {}
    total = sum(u.get(k) or 0 for k in ("input_tokens", "cache_read_input_tokens", "cache_creation_input_tokens"))
    return total or None


def line_id(line):
    m = re.search(r'"id":\s*"(msg_[^"]+)"', line)
    return m.group(1) if m else line


def contexts(path, tail=2_000_000):
    """(first, latest) context sizes, reading only the ends of a long transcript."""
    first = latest = None
    with open(path, encoding="utf-8", errors="replace") as f:
        for line in f:
            first = usage_context(line)
            if first:
                break
    with open(path, "rb") as f:
        f.seek(max(0, os.path.getsize(path) - tail))
        for line in reversed(f.read().decode("utf-8", "replace").splitlines()):
            latest = usage_context(line)
            if latest:
                break
    return first or 0, latest or first or 0


CAPTURE_NOW = ("{why} Start nothing new. Finish or safely park the step you are in, then capture and report as the "
               "run's instructions say: `{cmd} --status continue --handoff <absolute path> --note \"<what is next>\"` "
               "(or done / blocked if that is true).")


HEADS_UP = ("For planning only, not the limit: context is ~{now:.0f}K of {limit:.0f}K. Keep working toward the goal at the "
            "same pace; there is room for about {left:.0f}K more. If you can choose what comes next, finish and land what "
            "you have already read up on before opening a new area. Do not capture, report or wind down until a later "
            "message says \"Context limit reached\".")


def context_note(text):
    return {"hookSpecificOutput": {"hookEventName": "PostToolUse", "additionalContext": text}}


def hook_output(payload, d, n):
    if payload.get("agent_id") or "/subagents/" in str(payload.get("transcript_path") or "").replace("\\", "/"):
        return None
    if os.path.exists(os.path.join(d, f"report-{n}.json")):
        return None
    path = os.path.join(d, f"hook-{n}.json")
    state, ctl = load(path), load(os.path.join(d, "control.json"))
    if payload.get("hook_event_name") == "Stop":
        blocks = state.get("blocks", 0)
        if blocks >= MAX_STOP_BLOCKS or ctl.get("stop") == "now":
            return None
        save(path, dict(state, blocks=blocks + 1))
        return {"decision": "block", "reason": (
            "This auto-thread run has no report from you yet, and nobody will reply here. If work toward the goal "
            "remains and your context is not at its limit, keep working. Otherwise capture, then run "
            f"`{report_command()}` with --status continue, done or blocked, as the run's instructions say.")}
    why = None
    if ctl.get("stop") and not state.get("stop_told"):
        state["stop_told"], why = True, "The owner asked this run to stop."
    else:
        limit = float(ctl.get("ctx_k") or load(os.path.join(d, "run.json")).get("ctx_k") or CTX_K)
        first, now = contexts(payload["transcript_path"])
        limit = max(limit, first / 1000 + ROOM_K)
        # Again every 20K, in case the first one got lost in a long step.
        if now / 1000 >= max(limit, state.get("told_k", 0) + 20):
            state["told_k"], state["heads_up"] = now / 1000, True
            why = f"Context limit reached: ~{now / 1000:.0f}K tokens (limit {limit:.0f}K)."
        elif now / 1000 >= limit - HEADS_UP_K and not state.get("heads_up"):
            save(path, dict(state, heads_up=True))
            return context_note(HEADS_UP.format(now=now / 1000, limit=limit, left=limit - now / 1000))
    if not why:
        return None
    save(path, state)
    return context_note(CAPTURE_NOW.format(why=why, cmd=report_command()))


def cmd_hook(_args):
    d, n = os.environ.get("AUTO_THREAD_DIR"), os.environ.get("AUTO_THREAD_N")
    try:
        out = hook_output(json.load(sys.stdin), d, n) if d and n else None
        if out:
            print(json.dumps(out))
    except Exception:  # a hook must never break the turn
        pass
    return 0


def main():
    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = p.add_subparsers(dest="cmd", metavar="COMMAND")
    sub.required = True

    def command(name, fn, run=True, as_json=False):
        s = sub.add_parser(name)
        s.set_defaults(fn=fn)
        if run:
            s.add_argument("run", nargs="?")
        if as_json:
            s.add_argument("--json", action="store_true")
        return s

    s = command("start", cmd_start, run=False, as_json=True)
    s.add_argument("--goal", required=True)
    for flag in ("--done-when", "--check", "--handoff", "--name", "--model", "--effort"):
        s.add_argument(flag)
    s.add_argument("--cwd", default=os.getcwd())
    s.add_argument("--max-threads", type=int, default=int(cfg_num("auto_thread_max_threads", MAX_THREADS)))
    s.add_argument("--ctx-k", type=float, default=cfg_num("auto_thread_ctx_k", CTX_K))
    s.add_argument("--budget-usd", type=float, default=cfg_num("auto_thread_budget_usd", None))
    s.add_argument("--thread-hours", type=float, default=cfg_num("auto_thread_thread_hours", 6))
    s.add_argument("--permission-mode", default=cfg("auto_thread_permission_mode", "auto"))
    s.add_argument("--agent-cmd", default=cfg("auto_thread_agent_cmd"))
    s.add_argument("--keep-awake", action="store_true")
    s.add_argument("--dry-run", action="store_true")
    command("status", cmd_status, as_json=True)
    command("list", cmd_list, run=False, as_json=True)
    command("wait", cmd_wait, as_json=True)
    s = command("set", cmd_set)
    s.add_argument("--max-threads", type=int)
    s.add_argument("--ctx-k", type=float)
    s.add_argument("--budget-usd", type=float)
    command("stop", cmd_stop).add_argument("--now", action="store_true")
    s = command("resume", cmd_resume)
    s.add_argument("--note")
    s.add_argument("--handoff")
    s.add_argument("--max-threads", type=int)
    s = command("report", cmd_report, run=False)
    s.add_argument("--status", required=True, choices=STATUSES)
    s.add_argument("--handoff")
    s.add_argument("--note")
    s.add_argument("--evidence")
    s.add_argument("--wait-min", type=float)
    command("hook", cmd_hook, run=False)
    s = command("_run", cmd_run, run=False)
    s.add_argument("dir")
    s.add_argument("lease")
    args = p.parse_args()
    return args.fn(args)


if __name__ == "__main__":
    sys.exit(main())
