#!/usr/bin/env python3
"""Install, check or remove the context-overhead hooks for Claude Code and Antigravity, and add the starter files.

The hooks call the scripts beside this file by absolute path, so put the skill folder where it will stay first.
Read-only unless --write. Each settings file is backed up beside the original (timestamped) before it changes.

  Claude Code   <claude home>/settings.json (default $CLAUDE_CONFIG_DIR, else ~/.claude); your other hooks are kept:
                UserPromptSubmit, PreToolUse   memory_guard.py check
                SessionStart (clear|compact)   memory_guard.py reset
                SessionStart                   skills_on_demand.py --quiet, only with --skills
  Antigravity   <gemini home>/config/hooks.json (default ~/.gemini), one named hook "context-overhead":
                SessionStart, PreInvocation    guard_hook_antigravity.py
                Checked only when the gemini home exists, unless named with --harness.
  Starter files guard/rules.json and guard/always-loaded.json in the root (overhead_paths.py prints it), copied from
                examples/ when missing. An existing file is never changed, and --uninstall leaves both.

Usage:
  overhead_hooks_install.py                       # report
  overhead_hooks_install.py --write               # add or fix what is missing
  overhead_hooks_install.py --uninstall [--write] # report, or remove, the context-overhead hooks only
Options:
  --harness NAME     claude-code | antigravity; repeatable (default: Claude Code, plus Antigravity when its home exists)
  --claude-home DIR, --gemini-home DIR
  --python CMD       interpreter in the hook commands (default: python3 when on PATH, else this one's full path)
  --skills           also check at session start that hidden skills stay hidden (run skills_on_demand.py --init first)
  --json             {"ok": bool, "items": [{"item", "state", "detail"}]}
Output: one line per item: OK | MISSING | WRONG | FIXED | PRESENT | REMOVED | BLOCKED.
Exit codes: 0 all wired (or removed), 1 something missing or blocked, 2 bad input.
"""
import argparse
import json
import os
import shlex
import shutil
import sys
import time
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
import overhead_paths as paths  # noqa: E402

NAME = "context-overhead"
TOOLS = "Bash|Write|Edit|MultiEdit|NotebookEdit|Agent|Task|mcp__.*"
CHECK = ("memory_guard.py", "check --format claude")
# (event, matcher, script, args, timeout)
CLAUDE = [("UserPromptSubmit", "", *CHECK, 5), ("PreToolUse", TOOLS, *CHECK, 5),
          ("SessionStart", "clear|compact", "memory_guard.py", "reset", 5)]
SKILLS = ("SessionStart", "", "skills_on_demand.py", "--quiet", 10)
ANTIGRAVITY = {"SessionStart": ("guard_hook_antigravity.py", "start", 15),
               "PreInvocation": ("guard_hook_antigravity.py", "prompt", 15)}
OURS = {"memory_guard.py", "skills_on_demand.py"}


def quote(path):
    return '"%s"' % path if any(c in str(path) for c in " \t'&()") else str(path)


def hook(py, script, args, timeout):
    return {"type": "command", "command": "%s %s %s" % (py, quote(HERE / script), args), "timeout": timeout}


def runs(command):
    """(script name, its arguments) when a hook command runs one of ours, else None."""
    try:
        words = shlex.split(command or "", posix=os.name != "nt")
    except ValueError:
        words = (command or "").split()
    for i, w in enumerate(words):
        name = w.strip('"').replace("\\", "/").rsplit("/", 1)[-1]
        if name in OURS:
            return name, " ".join(words[i + 1:])
    return None


def read(path):
    text = path.read_text(encoding="utf-8") if path.exists() else ""
    data = json.loads(text) if text.strip() else {}
    if not isinstance(data, dict):
        raise ValueError("not a JSON object")
    return data


def save(path, data):
    if path.exists():
        shutil.copy2(path, "%s.bak-%s-%s" % (path, NAME, time.strftime("%Y%m%d-%H%M%S")))
    path.parent.mkdir(parents=True, exist_ok=True)
    with open(path, "w", encoding="utf-8", newline="\n") as f:
        f.write(json.dumps(data, indent=2, ensure_ascii=False) + "\n")


def claude_add(data, py, specs):
    items = []
    for event, matcher, script, args, timeout in specs:
        want = hook(py, script, args, timeout)
        groups = data.setdefault("hooks", {}).setdefault(event, [])
        same = [g for g in groups if (g.get("matcher") or "") == matcher]
        found = [h for g in same for h in g.get("hooks", []) if runs(h.get("command")) == (script, args)]
        label = "claude %s %s" % (event, script)
        if not found:
            if not same:
                same = [dict({"matcher": matcher} if matcher else {}, hooks=[])]
                groups.append(same[0])
            same[0].setdefault("hooks", []).append(want)
            items.append((label, "MISSING", want["command"]))
        elif found[0] != want:
            found[0].clear()
            found[0].update(want)
            items.append((label, "WRONG", "want " + want["command"]))
        else:
            items.append((label, "OK", want["command"]))
    return items


def claude_remove(data):
    items, hooks = [], data.get("hooks", {})
    for event in list(hooks):
        for g in hooks[event]:
            mine = [h for h in g.get("hooks", []) if runs(h.get("command"))]
            items += [("claude " + event, "PRESENT", h["command"]) for h in mine]
            if mine:
                g["hooks"] = [h for h in g["hooks"] if h not in mine]
        hooks[event] = [g for g in hooks[event] if g.get("hooks")]
        if not hooks[event]:
            del hooks[event]
    if items and not hooks:
        del data["hooks"]
    return items


def antigravity(data, py, uninstall):
    want = {event: [hook(py, *spec)] for event, spec in ANTIGRAVITY.items()}
    have = data.get(NAME)
    if uninstall:
        return [("antigravity hooks", "PRESENT", NAME)] if data.pop(NAME, None) else []
    data[NAME] = want
    state = "OK" if have == want else "WRONG" if have else "MISSING"
    return [("antigravity hooks", state, ", ".join(want))]


def edit(path, change, write):
    try:
        data = read(path)
    except (OSError, ValueError) as exc:
        return [(str(path), "BLOCKED", "cannot read it: %s" % exc)]
    items = change(data)
    if write and any(s != "OK" for _, s, _ in items):
        save(path, data)
        done = {"MISSING": "FIXED", "WRONG": "FIXED", "PRESENT": "REMOVED"}
        items = [(i, done.get(s, s), d) for i, s, d in items]
    return items


def starters(write):
    items = []
    for target, example in ((paths.rules_file(), "rules.json"), (paths.budget_file(), "always-loaded.json")):
        state = "OK" if target.is_file() else "MISSING"
        if state == "MISSING" and write:
            target.parent.mkdir(parents=True, exist_ok=True)
            shutil.copyfile(HERE.parent / "examples" / example, target)
            state = "FIXED"
        items.append(("starter " + example, state, paths.tilde(target)))
    return items


def main(argv=None):
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--harness", action="append", choices=["claude-code", "antigravity"])
    ap.add_argument("--claude-home", default=str(paths.claude_home()))
    ap.add_argument("--gemini-home", default="~/.gemini")
    ap.add_argument("--python")
    for flag in ("--skills", "--write", "--uninstall", "--json"):
        ap.add_argument(flag, action="store_true")
    a = ap.parse_args(argv)
    needed = [HERE / s for s in sorted(OURS | {"guard_hook_antigravity.py"})] + [HERE.parent / "examples" / "rules.json"]
    missing = [p.name for p in needed if not p.is_file()]
    if missing:
        print("overhead_hooks_install: run it from the installed skill folder; not found: %s" % ", ".join(missing), file=sys.stderr)
        return 2
    gemini = Path(a.gemini_home).expanduser()
    py = a.python or ("python3" if shutil.which("python3") else quote(sys.executable))
    harnesses = a.harness or ["claude-code"] + (["antigravity"] if gemini.is_dir() else [])
    items = [] if a.uninstall else starters(a.write)
    if "claude-code" in harnesses:
        specs = CLAUDE + ([SKILLS] if a.skills else [])
        items += edit(Path(a.claude_home).expanduser() / "settings.json",
                      claude_remove if a.uninstall else lambda d: claude_add(d, py, specs), a.write)
    if "antigravity" in harnesses:
        items += edit(gemini / "config" / "hooks.json", lambda d: antigravity(d, py, a.uninstall), a.write)
    ok = all(s in ("OK", "FIXED", "REMOVED") for _, s, _ in items)
    if a.json:
        print(json.dumps({"ok": ok, "items": [dict(item=i, state=s, detail=d) for i, s, d in items]}))
        return 0 if ok else 1
    for i, s, d in items:
        print("%-8s %-40s %s" % (s, i, d))
    verb = "removed" if a.uninstall else "wired"
    print(verb if ok else "NOT %s: run it again with --write" % verb)
    return 0 if ok else 1


if __name__ == "__main__":
    sys.exit(main())
