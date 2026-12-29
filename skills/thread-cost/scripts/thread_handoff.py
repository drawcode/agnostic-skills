#!/usr/bin/env python3
"""Record a next-iter handoff and resume from it after /clear or /compact.

  set <path>   store {path, cwd, time, session, pid, consumed:false} for this cwd and session (the
               capture step runs this; `--cwd` may sit anywhere)
  hook         SessionStart hook: stdin JSON has `source` (startup|resume|clear|compact). Only for
               clear or compact, when the same cwd has a pointer under --max-age-hours (default 6)
               old and not consumed. This session's own pointer comes first, then the newest one
               whose writer has ended: it prints additionalContext telling the new session to read
               the handoff first, and marks it consumed. When the only pointer is from a session
               that is still open, it names that session and leaves the pointer for it.
  show         print the stored pointers
  clear        delete this session's pointer for this cwd (--all for every cwd and session)
  --selftest   run the built-in checks

Several sessions share a cwd, so a pointer belongs to the session that wrote it
(CLAUDE_CODE_SESSION_ID and CLAUDE_PID; /clear changes the first and keeps the second). A harness
that sets neither gets one pointer per cwd. Open sessions are read from <claude config>/sessions.
Pointers live under thread_hooks_common.state_dir("handoff") (THREAD_HOOKS_STATE_DIR overrides
the state root). Part of the thread-cost skill.
hook and set swallow every error and exit 0 so a hook can never break a session.
Output: set prints the pointer file path; show prints one JSON object per line (--json is
accepted and is the only format); hook prints a hook JSON object or nothing.
Exit codes: 0 always (hook and set swallow errors), 1 for a failed --selftest, 2 never.
"""
import argparse
import glob
import hashlib
import json
import os
import sys
import tempfile
import time

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import thread_hooks_common as common  # noqa: E402

def state_dir():
    return common.state_dir("handoff")

MAX_AGE_HOURS = 6.0


def cwd_key(cwd):
    return hashlib.sha1(os.path.realpath(cwd).encode()).hexdigest()[:16]


def pointer_path(cwd, base=None, session=None):
    tail = "-" + hashlib.sha1(session.encode()).hexdigest()[:12] if session else ""
    return os.path.join(base or state_dir(), f"{cwd_key(cwd)}{tail}.json")


def this_session():
    """(session id, pid of the claude process), None for what the harness does not say."""
    pid = os.environ.get("CLAUDE_PID") or ""
    return os.environ.get("CLAUDE_CODE_SESSION_ID") or None, int(pid) if pid.isdigit() else None


def open_sessions(home=None):
    """{session id: pid} of the Claude Code sessions whose process is running."""
    home = home or os.environ.get("CLAUDE_CONFIG_DIR") or os.path.expanduser("~/.claude")
    out = {}
    if os.name == "nt":
        return out  # os.kill is no liveness check there; every writer counts as ended
    for f in glob.glob(os.path.join(home, "sessions", "*.json")):
        try:
            entry = read(f) or {}
            os.kill(int(entry["pid"]), 0)
            out[entry["sessionId"]] = int(entry["pid"])
        except (OSError, ValueError, KeyError, TypeError):
            continue
    return out


def write(path, data):
    os.makedirs(os.path.dirname(path), exist_ok=True)
    tmp = path + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(data, f)
    os.replace(tmp, path)


def read(path):
    try:
        with open(path, encoding="utf-8") as f:
            return json.load(f)
    except (OSError, ValueError):
        return None


def set_pointer(doc, cwd, base=None, now=None, session=None, pid=None):
    path = pointer_path(cwd, base, session)
    write(path, {"path": os.path.abspath(doc), "cwd": os.path.realpath(cwd),
                 "time": now if now is not None else time.time(), "consumed": False,
                 "session": session, "pid": pid})
    return path


def clear_pointer(cwd, base=None, session=None):
    path = pointer_path(cwd, base, session)
    if os.path.exists(path):
        os.remove(path)


def hook_output(payload, cwd, base=None, now=None, max_age_hours=MAX_AGE_HOURS, pid=None, live=None):
    if payload.get("source") not in ("clear", "compact"):
        return None
    now = now if now is not None else time.time()
    live = live or {}
    ready = []
    for path in glob.glob(os.path.join(base or state_dir(), cwd_key(payload.get("cwd") or cwd) + "*.json")):
        ptr = read(path)
        if ptr and not ptr.get("consumed") and now - float(ptr.get("time", 0)) <= max_age_hours * 3600:
            writer = ptr.get("session")
            mine = bool(writer and writer == payload.get("session_id")) or bool(pid and ptr.get("pid") == pid)
            ready.append((mine, mine or writer not in live, float(ptr["time"]), path, ptr))
    if not ready:
        return None
    mine, free, when, path, ptr = max(ready, key=lambda r: r[:3])
    age = f"{max(0, round((now - when) / 60))} min ago"
    if free:
        ptr["consumed"] = True
        write(path, ptr)
        text = (f"Continue from the handoff {ptr['path']}: read it first, then resume its Next steps. "
                "Do not re-derive what it records.")
        if not mine:
            text += (f" It was written {age} by {'session ' + ptr['session'] if ptr.get('session') else 'an unnamed session'}"
                     ", not known to be this one: if the user asks for other work, leave it.")
    else:
        text = (f"The handoff {ptr['path']} was written {age} by session {ptr['session']}, which is still "
                "open and may have agents running. Do not start its Next steps unless the user asks for "
                "that work; then check with that session first.")
    return {"hookSpecificOutput": {"hookEventName": "SessionStart", "additionalContext": text}}


def selftest():
    with tempfile.TemporaryDirectory() as d:
        cwd = os.path.join(d, "proj")
        os.makedirs(cwd)
        t0 = 1_000_000.0
        set_pointer("/x/iter-3.md", cwd, d, t0)
        checks = []
        checks.append(("startup ignored", hook_output({"source": "startup"}, cwd, d, t0 + 5) is None))
        checks.append(("other cwd ignored", hook_output({"source": "clear", "cwd": d}, cwd, d, t0 + 5) is None))
        checks.append(("stale ignored", hook_output({"source": "clear"}, cwd, d, t0 + 7 * 3600) is None))
        out = hook_output({"source": "clear"}, cwd, d, t0 + 60)
        ctx = (out or {}).get("hookSpecificOutput", {}).get("additionalContext", "")
        checks.append(("clear fires", "/x/iter-3.md" in ctx))
        checks.append(("consumed once", hook_output({"source": "compact"}, cwd, d, t0 + 61) is None))
        set_pointer("/x/iter-4.md", cwd, d, t0 + 100)
        checks.append(("compact fires after reset", hook_output({"source": "compact"}, cwd, d, t0 + 101) is not None))

        def said(session, pid, live, when):
            out = hook_output({"source": "clear", "session_id": session}, cwd, d, when, pid=pid, live=live)
            return (out or {}).get("hookSpecificOutput", {}).get("additionalContext", "")

        set_pointer("/x/a.md", cwd, d, t0 + 200, "sess-a", 11)
        set_pointer("/x/b.md", cwd, d, t0 + 210, "sess-b", 22)
        live = {"sess-b": 22, "sess-a2": 11, "sess-c": 33}
        text = said("sess-a2", 11, live, t0 + 220)
        checks.append(("own pointer beats a newer one", "Continue from the handoff /x/a.md" in text and "not known" not in text))
        text = said("sess-c", 33, live, t0 + 230)
        checks.append(("open writer is named, not resumed", "/x/b.md" in text and "still open" in text and "sess-b" in text))
        checks.append(("its pointer is left for it", "Continue from the handoff /x/b.md" in said("sess-b2", 22, {"sess-b2": 22}, t0 + 240)))
        set_pointer("/x/c.md", cwd, d, t0 + 300, "sess-c", 33)
        set_pointer("/x/e.md", cwd, d, t0 + 310, "sess-e", 55)
        clear_pointer(cwd, d, "sess-e")
        checks.append(("clear keeps other sessions' pointers", os.path.exists(pointer_path(cwd, d, "sess-c"))
                       and not os.path.exists(pointer_path(cwd, d, "sess-e"))))
        text = said("sess-f", 66, {"sess-f": 66}, t0 + 320)
        checks.append(("ended writer resumes, with a note", "Continue from the handoff /x/c.md" in text and "not known" in text))
        os.makedirs(os.path.join(d, "home", "sessions"))
        write(os.path.join(d, "home", "sessions", "1.json"), {"pid": os.getpid(), "sessionId": "alive"})
        write(os.path.join(d, "home", "sessions", "2.json"), {"sessionId": "no-pid"})
        checks.append(("open sessions read", open_sessions(os.path.join(d, "home")) == ({} if os.name == "nt" else {"alive": os.getpid()})))
    bad = [n for n, ok in checks if not ok]
    for n, ok in checks:
        print(("ok   " if ok else "FAIL ") + n)
    return 0 if not bad else 1


def main():
    parser = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    parser.add_argument("mode", nargs="?", choices=["set", "hook", "show", "clear"], default="hook")
    parser.add_argument("path", nargs="?")
    parser.add_argument("--json", action="store_true", help="show output is always JSON")
    parser.add_argument("--all", action="store_true")
    parser.add_argument("--cwd", default=os.environ.get("CLAUDE_PROJECT_DIR") or os.getcwd())
    parser.add_argument("--max-age-hours", type=float, default=MAX_AGE_HOURS)
    parser.add_argument("--selftest", action="store_true")
    try:
        args = parser.parse_intermixed_args()
    except SystemExit as e:
        return e.code if "--help" in sys.argv or "-h" in sys.argv else 0
    try:
        if args.selftest:
            return selftest()
        if args.mode == "set":
            if not args.path:
                print("set needs the handoff path")
                return 0
            session, pid = this_session()
            print(set_pointer(args.path, args.cwd, session=session, pid=pid))
        elif args.mode == "hook":
            try:
                payload = json.load(sys.stdin)
            except ValueError:
                return 0
            if os.environ.get("CLAUDE_PROJECT_DIR"):
                payload["cwd"] = os.environ["CLAUDE_PROJECT_DIR"]
            out = hook_output(payload, args.cwd, max_age_hours=args.max_age_hours,
                              pid=this_session()[1] or os.getppid(), live=open_sessions())
            if out:
                print(json.dumps(out))
        elif args.mode == "show":
            base = state_dir()
            for name in sorted(os.listdir(base)) if os.path.isdir(base) else []:
                if name.endswith(".json"):
                    print(json.dumps(read(os.path.join(base, name))))
        elif args.mode == "clear":
            if args.all:
                for t in glob.glob(os.path.join(state_dir(), "*.json")):
                    os.remove(t)
            else:
                clear_pointer(args.cwd, session=this_session()[0])
    except Exception:
        pass
    return 0


if __name__ == "__main__":
    sys.exit(main())
