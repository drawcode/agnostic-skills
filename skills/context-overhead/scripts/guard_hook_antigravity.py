#!/usr/bin/env python3
"""Antigravity hooks for the memory guard: rules for risky actions at the start, prompt rules on each message.

Antigravity (hooks.json in ~/.gemini/config/) sends camelCase JSON on stdin and takes `injectSteps` on stdout. It has no
documented way to show advice on an allowed tool call, so the tool rules that matter come up front.

  start    SessionStart: the rules named in `start_rules` of the rules file, once per conversation
  prompt   PreInvocation: once per user message, the prompt rules that match it. Also gives the start notes to a
           conversation that never got them (opened before the hooks, or a build that skipped SessionStart)

Silent outside the rules file's folder scope and in subagents (they work from their brief). State: the guard's state
folder (overhead_paths.py), file agy-<conversation>-start.json, plus the guard's own once-per-session file.

Usage:
  guard_hook_antigravity.py start|prompt [--dry-run]    # hook JSON on stdin; --dry-run writes no state
Output: hook JSON on stdout (--json is accepted and is the only format), `{}` when there is nothing to say or anything
fails: a hook must never break the turn.
Exit codes: 0 always, 2 for a bad mode.
"""
import hashlib
import json
import re
import subprocess
import sys
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
import memory_guard as guard  # noqa: E402


def workspace(payload):
    return payload.get("cwd") or (payload.get("workspacePaths") or [""])[0]


def in_scope(cwd, data):
    scope = (data.get("scope") or {}).get("cwd")
    return bool(cwd) and (not scope or bool(re.search(scope, cwd)))


def start_rules(data):
    by_id = {r["id"]: r for r in data["rules"]}
    rules = [by_id[i] for i in data.get("start_rules", []) if i in by_id and not guard.expired(by_id[i])]
    return "Rules for risky actions:\n" + "\n".join("- " + guard.line(r, "advise") for r in rules) if rules else ""


def state_file(cid):
    return guard.state_path(f"agy-{cid}-start")


def load_state(cid):
    try:
        return json.loads(state_file(cid).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}


def save_state(cid, state):
    guard.STATE_DIR.mkdir(parents=True, exist_ok=True)
    state_file(cid).write_text(json.dumps(state), encoding="utf-8")


def prompt_rules(cwd, cid, text, dry):
    cmd = [sys.executable, str(HERE / "memory_guard.py"), "check"] + (["--no-state"] if dry else [])
    event = {"kind": "prompt", "text": text, "cwd": cwd, "session": f"agy-{cid}"}
    out = subprocess.run(cmd, input=json.dumps(event), capture_output=True, text=True, timeout=10)
    return "Memory guard:\n" + out.stdout.strip() if out.stdout.strip() else ""


def inject(texts):
    texts = [t for t in texts if t]
    if not texts:
        return {}
    return {"injectSteps": [{"systemMessage": {"systemMessage": "\n\n".join(texts)}}]}


def convert(mode, payload, dry=False, notes=lambda cwd, data: start_rules(data), on_start=None):
    """The hook reply. notes(cwd, data) = the start text; on_start(cwd) runs before it on a real SessionStart."""
    cid, cwd = payload.get("conversationId"), workspace(payload)
    if not cid or payload.get("rootConversationId", cid) != cid:
        return {}
    data = guard.load_rules()
    if not in_scope(cwd, data):
        return {}
    state, texts = load_state(cid), []
    if mode == "start" and on_start and not dry:
        on_start(cwd)
    if not state.get("started"):
        texts.append(notes(cwd, data))
        state["started"] = True
    text = payload.get("lastUserInput") or ""
    key = hashlib.sha1(text.encode("utf-8")).hexdigest()
    if mode == "prompt" and text and state.get("last_prompt") != key:
        texts.append(prompt_rules(cwd, cid, text, dry))
        state["last_prompt"] = key
    if not dry:
        save_state(cid, state)
    return inject(texts)


def main(doc=__doc__, name="guard_hook_antigravity", **hooks):
    args = sys.argv[1:]
    if "-h" in args or "--help" in args:
        print(doc)
        return 0
    if not args or args[0] not in ("start", "prompt"):
        print(f"{name}: the mode is start or prompt (--help)", file=sys.stderr)
        return 2
    try:
        out = convert(args[0], json.load(sys.stdin), "--dry-run" in args, **hooks)
    except (Exception, SystemExit):  # guard.load_rules exits on a bad rules file
        out = {}
    print(json.dumps(out))
    return 0


if __name__ == "__main__":
    sys.exit(main())
