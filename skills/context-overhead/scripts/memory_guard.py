#!/usr/bin/env python3
"""Just-in-time memory and skill rules: match an action or a prompt, print only the rules that apply.

Replaces always-loaded rule prose. A rule fires when its matcher hits an event (a tool call or a user
prompt), not at thread start. Rules live in <root>/guard/rules.json; each one carries examples that
`test` replays, so a rule whose matcher does not fire fails the build.

Usage:
  memory_guard.py check [--format plain|json|claude] [--mode advise|enforce] [--no-state] < event.json
  memory_guard.py check --tool bash --command 'git push' --cwd /path
  memory_guard.py check --prompt 'review my branch'
  memory_guard.py lint              # rules.json is valid: ids, regexes and their speed, sources, examples, sizes
  memory_guard.py test              # every example fires (violate) or stays quiet (clean)
  memory_guard.py reset < event.json  # SessionStart hook after a compact: "once" rules may fire again
  memory_guard.py list              # one line per rule
  memory_guard.py render [--into FILE --apply]   # pinned rules block between the guard markers

Event JSON (neutral, any harness):
  {"kind":"tool","tool":"bash","args":{"command":"git push"},"cwd":"/x","session":"s1"}
  {"kind":"prompt","text":"review my ...","cwd":"/x","session":"s1"}
A Claude Code hook payload (hook_event_name, tool_name, tool_input, prompt, session_id) is detected
and accepted as is. Tool names and argument keys are normalized (Bash/shell -> bash, file_path/filePath
-> path, content/newString -> text). Prompt rules see what the user typed or pasted: blocks the harness adds
(ATTACHED: open file, selection, browser notes, task and agent messages) are cut before matching.

Standing grants (kind "standing"): a scoped pre-approval (branch, cwd, expiry) that suppresses the rule ids in
`grants` while its `when` matches, e.g. a standing push OK on one MR branch. Branch is read lazily
from git for rules that match on it. Rules may carry `pin`, a <=130 char line for the generated MEMORY.md; kind "pin" is a pin with no matcher
(style rules no action can trigger).

Top-level "scope": {"cwd": regex} keeps the guard silent outside those folders. A rule with "driver_only" is
skipped inside a subagent. {root} in a rule text prints as the root's path ({contexts}, its older name, still works).

Effects: inject (advice), ask, block. Default mode is advise: ask/block rules are printed as advice
("WOULD ASK") and never stop anything. --mode enforce (or MEMORY_GUARD_MODE=enforce) lets drivers act
on ask/block. Rules with "once" fire once per session (state under MEMORY_GUARD_STATE, default
~/.cache/memory-guard); --no-state disables that.

Output: plain prints one line per matching rule and nothing when none match (zero tokens). claude prints
the hook JSON for the event. json prints {"matches":[...],"block":bool,"ask":bool}.
Exit codes: 0 ok (a hook call never fails: exit 2 from a hook would block the prompt, so a broken rules file only
shows a warning), 1 lint/test failure, 2 usage or bad input.
Config: overhead_paths.py (MEMORY_GUARD_RULES overrides the rules file path).
"""

import argparse
import datetime
import json
import os
import re
import subprocess
import sys
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import overhead_paths as paths  # noqa: E402

ROOT = paths.ROOT
RULES_FILE = paths.rules_file()
STATE_DIR = paths.state_dir()
EFFECTS = ("inject", "ask", "block")
MAX_RULE_CHARS = 260
MAX_PIN_CHARS = 130
SLOW_TEXT = "x = a.b /c -d 'e'\n" * 1200  # about 20K characters, a long but normal script
SLOW_SECONDS = 0.2  # CPU time; a hook that runs past its timeout delivers no rule at all

TOOL_ALIASES = {
    "bash": "bash", "shell": "bash", "run_shell_command": "bash", "execute_bash": "bash",
    "write": "write", "write_file": "write", "create_file": "write",
    "edit": "edit", "multiedit": "edit", "str_replace": "edit", "str_replace_editor": "edit",
    "replace": "edit", "apply_patch": "edit",
    "agent": "task", "task": "task", "subagent": "task",
}

# Blocks a harness puts into the prompt text; the user did not write them. Pasted text stays: the user chose it.
ATTACHED = re.compile(r"<(system-reminder|browser_instruction|ide_opened_file|ide_selection|task-notification|agent-message|"
                      r"cross-session-message)(?:\s[^>]*)?>.*?</\1>", re.S)


def die(msg, code=2):
    print(f"memory_guard: {msg}", file=sys.stderr)
    sys.exit(code)


def load_rules(path=RULES_FILE):
    try:
        data = json.loads(Path(path).read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        die(f"cannot read rules {path}: {exc}")
    return data


def first(d, keys):
    for k in keys:
        v = d.get(k)
        if isinstance(v, str) and v:
            return v
    return ""


def tool_name(name):
    """Harness tool name -> the one rules use. Claude's mcp__atlassian__getJiraIssue reads atlassian_getjiraissue."""
    name = name.lower()
    if name.startswith("mcp__"):
        name = re.sub(r"^claude_ai_", "", name[5:]).replace("__", "_")
    return TOOL_ALIASES.get(name, name)


def typed(text):
    """The prompt without the blocks the harness attached."""
    return ATTACHED.sub("", text).strip()


def normalize(raw):
    """Neutral or Claude-style payload -> flat event dict."""
    ev = {"kind": "tool", "tool": "", "command": "", "path": "", "text": "", "prompt": "",
          "cwd": raw.get("cwd") or os.getcwd(), "session": raw.get("session") or raw.get("session_id") or "", "agent": raw.get("agent_id") or ""}
    if raw.get("branch") is not None:
        ev["branch"] = raw["branch"]
    hook = raw.get("hook_event_name")
    if hook == "UserPromptSubmit" or raw.get("kind") == "prompt":
        ev["kind"] = "prompt"
        ev["prompt"] = typed(first(raw, ["prompt", "text"]))
    else:
        name = raw.get("tool") or raw.get("tool_name") or ""
        args = raw.get("args") or raw.get("tool_input") or {}
        ev["tool"] = tool_name(name)
        ev["command"] = first(args, ["command", "cmd"])
        ev["path"] = first(args, ["filePath", "file_path", "path", "file"])
        text = first(args, ["content", "newString", "new_string", "text", "patch", "input", "code", "jql", "query", "url"])
        if not text and isinstance(args.get("edits"), list):
            text = "\n".join(str(e.get("new_string") or e.get("newString") or "") for e in args["edits"]
                             if isinstance(e, dict))
        if ev["tool"] == "task":
            text = "\n".join(filter(None, [first(args, ["prompt"]), first(args, ["description"])]))
        ev["text"] = text
    ev["body"] = "\n".join(x for x in (ev["tool"], ev["command"], ev["text"], ev["prompt"]) if x)
    return ev


def resolve_branch(ev):
    """Current git branch for the event's working dir (a leading cd or git -C wins). Lazy: only
    rules that match on `branch` pay for the one git call."""
    d = ev.get("cwd") or os.getcwd()
    m = re.search(r"\bgit\s+-C\s+(\S+)", ev.get("command", "")) or re.match(r"\s*cd\s+(\S+)", ev.get("command", ""))
    if m:
        d = os.path.expanduser(m.group(1).strip("'\""))
    try:
        out = subprocess.run(["git", "-C", d, "rev-parse", "--abbrev-ref", "HEAD"], capture_output=True,
                             text=True, timeout=2)
        return out.stdout.strip() if out.returncode == 0 else ""
    except (OSError, subprocess.SubprocessError):
        return ""


def field(ev, name):
    if name == "branch" and "branch" not in ev:
        ev["branch"] = resolve_branch(ev)
    return ev.get(name, "") or ""


def matches_all(conds, ev):
    return all(re.search(pat, field(ev, f)) for f, pat in (conds or {}).items())


def matches_any(conds, ev):
    return any(re.search(pat, field(ev, f)) for f, pat in (conds or {}).items())


def expired(rule):
    exp = rule.get("expires")
    return bool(exp) and datetime.date.fromisoformat(exp) < datetime.date.today()


def rule_hits(rule, ev):
    if rule.get("kind", "tool") != ev["kind"] or expired(rule):
        return False
    if ev["kind"] == "tool" and not re.fullmatch(rule.get("tool", ".*"), ev["tool"]):
        return False
    if not matches_all(rule.get("when"), ev):
        return False
    return not matches_any(rule.get("unless"), ev)


def granted_by(rules, ev, rule_id):
    """True when a live standing grant covers rule_id for this event (branch read from git lazily)."""
    for g in rules:
        if g.get("kind") != "standing" or expired(g) or rule_id not in g.get("grants", []):
            continue
        if matches_all(g.get("when"), ev) and not matches_any(g.get("unless"), ev):
            return True
    return False


def active_grants(rules, ev):
    """Rule ids suppressed right now by standing grants (used by tests)."""
    ids = {i for g in rules if g.get("kind") == "standing" for i in g.get("grants", [])}
    return {i for i in ids if granted_by(rules, ev, i)}


def evaluate(rules, ev, fired=None):
    """Matching rules for one event; rules with once skip ids already in `fired`."""
    out = []
    for r in rules:
        if r.get("kind") in ("standing", "pin"):
            continue
        if r.get("driver_only") and ev.get("agent"):
            continue
        if not rule_hits(r, ev):
            continue
        if ev["kind"] == "tool" and granted_by(rules, ev, r["id"]):
            continue
        if r.get("once") and fired is not None and r["id"] in fired:
            continue
        out.append(r)
    return out


def state_path(session):
    return STATE_DIR / (re.sub(r"[^A-Za-z0-9_.-]", "_", session or "nosession") + ".json")


def load_fired(session):
    try:
        return set(json.loads(state_path(session).read_text(encoding="utf-8")))
    except (OSError, ValueError):
        return set()


def save_fired(session, fired):
    try:
        STATE_DIR.mkdir(parents=True, exist_ok=True)
        state_path(session).write_text(json.dumps(sorted(fired)), encoding="utf-8")
    except OSError:
        pass


def effective(rule, mode):
    """`always` keeps a rule's own effect in every mode: a hard stop, not a reminder."""
    eff = rule.get("effect", "inject")
    return eff if mode == "enforce" or rule.get("always") else "inject"


def line(rule, mode):
    eff = rule.get("effect", "inject")
    tag = "" if eff == "inject" or mode == "enforce" or rule.get("always") else f"WOULD {eff.upper()}: "
    src = f" [{rule['source']}]" if rule.get("source") else ""
    text = f"{rule['id']}: {tag}{rule['rule']}{src}"
    return re.sub(r"\{(root|contexts)\}", lambda m: paths.tilde(ROOT), text)


def render(matches, ev, fmt, mode, hook_event):
    if not matches:
        return None
    lines = [line(r, mode) for r in matches]
    effs = [effective(r, mode) for r in matches]
    block, ask = "block" in effs, "ask" in effs
    if fmt == "plain":
        return "\n".join(lines)
    if fmt == "json":
        return json.dumps({"matches": [{"id": r["id"], "effect": effective(r, mode), "rule": r["rule"],
                                        "source": r.get("source", "")} for r in matches],
                           "block": block, "ask": ask})
    text = "Memory guard:\n" + "\n".join(lines)
    event_name = hook_event or ("UserPromptSubmit" if ev["kind"] == "prompt" else "PreToolUse")
    out = {"hookEventName": event_name}
    if event_name == "PreToolUse" and (block or ask):
        out["permissionDecision"] = "deny" if block else "ask"
        out["permissionDecisionReason"] = text
    else:
        out["additionalContext"] = text
    return json.dumps({"hookSpecificOutput": out})


def read_event(args):
    if args.prompt is not None:
        return {"kind": "prompt", "text": args.prompt, "cwd": args.cwd, "session": args.session}
    if args.tool:
        a = {"command": args.command or "", "path": args.path or "", "text": args.text or ""}
        return {"kind": "tool", "tool": args.tool, "args": a, "cwd": args.cwd, "session": args.session}
    if sys.stdin.isatty():
        die("no event: pipe JSON on stdin or pass --tool/--prompt")
    try:
        return json.loads(sys.stdin.read() or "{}")
    except ValueError as exc:
        die(f"stdin is not JSON: {exc}")


def cmd_check(args):
    data = load_rules()
    raw = read_event(args)
    hook_event = raw.get("hook_event_name")
    ev = normalize(raw)
    scope = (data.get("scope") or {}).get("cwd")
    if scope and not re.search(scope, ev["cwd"]):
        return 0  # another project on this machine: stay silent
    use_state = not args.no_state and ev["session"]
    skey = ev["session"] + ("-" + ev["agent"] if ev["agent"] else "")  # a subagent has its own context
    fired = load_fired(skey) if use_state else None
    matches = evaluate(data["rules"], ev, fired)
    if use_state and matches:
        save_fired(skey, (fired or set()) | {r["id"] for r in matches if r.get("once")})
    out = render(matches, ev, args.format, args.mode, hook_event)
    if out:
        print(out)
    return 0


def cmd_reset(args):
    """Forget what fired in this session: a compact drops the injected rules from the context."""
    if args.session:
        session = args.session
    else:
        raw = {} if sys.stdin.isatty() else json.loads(sys.stdin.read() or "{}")
        session = raw.get("session_id") or raw.get("session") or ""
    if session:
        try:
            state_path(session).unlink()
        except OSError:
            pass
    return 0


def check_regexes(rule, errs):
    for key in ("when", "unless"):
        for field, pat in (rule.get(key) or {}).items():
            try:
                rx = re.compile(pat)
            except re.error as exc:
                errs.append(f"{rule['id']}: bad regex in {key}.{field}: {exc}")
                continue
            t0 = time.process_time()
            rx.search(SLOW_TEXT)
            spent = time.process_time() - t0
            if spent > SLOW_SECONDS:
                errs.append(f"{rule['id']}: slow regex in {key}.{field}: {spent:.1f} s on {len(SLOW_TEXT)} characters "
                            "(start a pattern that opens with .* or (?=.*) with ^)")
    if rule.get("tool"):
        try:
            re.compile(rule["tool"])
        except re.error as exc:
            errs.append(f"{rule['id']}: bad tool regex: {exc}")


def source_exists(src):
    rel = src.split("#")[0]
    return any((base / rel).exists() for base in (ROOT, Path.home()))


def cmd_lint(args):
    data = load_rules()
    errs, warns, seen = [], [], set()
    for r in data["rules"]:
        rid = r.get("id")
        if not rid or rid in seen:
            errs.append(f"duplicate or missing id: {rid}")
            continue
        seen.add(rid)
        if r.get("pin") and len(r["pin"]) > MAX_PIN_CHARS:
            errs.append(f"{rid}: pin text {len(r['pin'])} chars, max {MAX_PIN_CHARS}")
        if r.get("expires"):
            try:
                days = (datetime.date.fromisoformat(r["expires"]) - datetime.date.today()).days
                if days < 0:
                    warns.append(f"{rid}: expired {r['expires']}")
                elif days < 14:
                    warns.append(f"{rid}: expires in {days} days")
            except ValueError:
                errs.append(f"{rid}: expires must be YYYY-MM-DD")
        if r.get("kind") == "pin":
            if not r.get("pin") or not r.get("source"):
                errs.append(f"{rid}: pin item needs pin and source")
            elif not source_exists(r["source"]):
                errs.append(f"{rid}: source not found: {r['source']}")
            continue
        if r.get("kind") == "standing":
            if not r.get("grants") or not r.get("when") or not r.get("source"):
                errs.append(f"{rid}: standing grant needs grants, when and source")
            for gid in r.get("grants", []):
                if gid not in {x.get("id") for x in data["rules"]}:
                    errs.append(f"{rid}: grants unknown rule {gid}")
            if not (r.get("examples") or {}).get("grant"):
                errs.append(f"{rid}: needs a grant example")
            check_regexes(r, errs)
            if r.get("source") and not source_exists(r["source"]):
                errs.append(f"{rid}: source not found: {r['source']}")
            continue
        if r.get("effect", "inject") not in EFFECTS:
            errs.append(f"{rid}: effect must be one of {EFFECTS}")
        if not r.get("rule"):
            errs.append(f"{rid}: empty rule text")
        elif len(r["rule"]) > MAX_RULE_CHARS:
            errs.append(f"{rid}: rule text {len(r['rule'])} chars, max {MAX_RULE_CHARS}")
        if not r.get("when") and r.get("kind", "tool") == "prompt":
            errs.append(f"{rid}: prompt rule needs a when matcher")
        check_regexes(r, errs)
        if r.get("source") and not source_exists(r["source"]):
            errs.append(f"{rid}: source not found: {r['source']}")
        ex = r.get("examples") or {}
        if not ex.get("violate") or not ex.get("clean"):
            errs.append(f"{rid}: needs at least one violate and one clean example")
    total = sum(len(r.get("rule", "")) for r in data["rules"])
    pins = [r for r in data["rules"] if r.get("pin")]
    print(json.dumps({"rules": len(data["rules"]), "pinned": len(pins), "pin_chars": sum(len(r["pin"]) for r in pins),
                      "rule_text_chars": total, "errors": errs, "warnings": warns}))
    return 1 if errs else 0


def cmd_test(args):
    data = load_rules()
    fails, n = [], 0
    for g in data["rules"]:
        if g.get("kind") != "standing":
            continue
        for raw in (g.get("examples") or {}).get("grant", []):
            n += 1
            ev = normalize(raw)
            if not set(g["grants"]) <= active_grants(data["rules"], ev):
                fails.append(f"{g['id']}: grant example not granted: {json.dumps(raw)[:160]}")
        for raw in (g.get("examples") or {}).get("deny", []):
            n += 1
            ev = normalize(raw)
            if g["id"] and set(g["grants"]) & active_grants([g], ev):
                fails.append(f"{g['id']}: deny example was granted: {json.dumps(raw)[:160]}")
    for r in data["rules"]:
        if r.get("kind") in ("standing", "pin"):
            continue
        for label, want in (("violate", True), ("clean", False)):
            for raw in (r.get("examples") or {}).get(label, []):
                n += 1
                ev = normalize(raw)
                got = rule_hits(r, ev)
                if got != want:
                    fails.append(f"{r['id']}: {label} example {'did not fire' if want else 'fired'}: "
                                 f"{json.dumps(raw)[:160]}")
    print(json.dumps({"examples": n, "failures": fails}))
    return 1 if fails else 0


BEGIN, END = "<!-- guard:begin -->", "<!-- guard:end -->"


def pinned_block(data):
    pins = [r for r in data["rules"] if r.get("pin")]
    lines = [f"- {r['pin']} ([{Path(r['source']).stem}]({r['source']}))" if r.get("source") else f"- {r['pin']}"
             for r in pins]
    return "\n".join([BEGIN, "Pinned rules (generated from guard/rules.json by `memory_guard.py render`):", *lines, END])


def cmd_render(args):
    """Rewrite the block between the guard markers in --into FILE with the pinned rules."""
    data = load_rules()
    block = pinned_block(data)
    if not args.into:
        print(block)
        return 0
    path = Path(args.into)
    text = path.read_text(encoding="utf-8")
    if BEGIN not in text or END not in text:
        die(f"{path} has no {BEGIN} ... {END} markers")
    new = re.sub(re.escape(BEGIN) + r".*?" + re.escape(END), lambda m: block, text, flags=re.S)
    if new == text:
        print("render: up to date")
        return 0
    if args.apply:
        path.write_text(new, encoding="utf-8")
        print(f"render: wrote {path}")
        return 0
    print(f"render: {path} is stale (run with --apply)")
    return 1


def cmd_list(args):
    for r in load_rules()["rules"]:
        print(f"{r['id']}\t{r.get('kind', 'tool')}\t{r.get('effect', 'inject')}\t"
              f"{'once' if r.get('once') else '-'}\t{'pin' if r.get('pin') else '-'}\t{len(r.get('rule', ''))}")
    return 0


def main():
    p = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    sub = p.add_subparsers(dest="cmd", required=True)
    c = sub.add_parser("check")
    c.add_argument("--format", choices=["plain", "json", "claude"], default="plain")
    c.add_argument("--mode", choices=["advise", "enforce"], default=paths.setting("MEMORY_GUARD_MODE", "advise")[0])
    c.add_argument("--json", dest="format", action="store_const", const="json", help="same as --format json")
    c.add_argument("--no-state", action="store_true")
    c.add_argument("--tool")
    c.add_argument("--command")
    c.add_argument("--path")
    c.add_argument("--text")
    c.add_argument("--prompt")
    c.add_argument("--cwd", default=os.getcwd())
    c.add_argument("--session", default=os.environ.get("MEMORY_GUARD_SESSION", ""))
    r = sub.add_parser("render")
    r.add_argument("--into")
    r.add_argument("--apply", action="store_true")
    z = sub.add_parser("reset")
    z.add_argument("--session", default="")
    sub.add_parser("lint")
    sub.add_parser("test")
    sub.add_parser("list")
    args = p.parse_args()
    t0 = time.time()
    hook = args.cmd == "reset" or (args.cmd == "check" and args.format == "claude")
    try:
        code = {"check": cmd_check, "lint": cmd_lint, "test": cmd_test, "list": cmd_list, "reset": cmd_reset,
                "render": cmd_render}[args.cmd](args)
    except BrokenPipeError:
        code = 0
    except SystemExit as exc:  # die(): bad rules file or bad input
        code = 0 if hook else exc.code
        if hook and args.cmd == "check":
            print(json.dumps({"systemMessage": f"memory_guard: rules not applied, cannot read {RULES_FILE} (run: memory_guard.py lint)"}))
    except Exception as exc:  # a hook must never crash the session
        if args.cmd in ("check", "reset"):
            print(f"memory_guard: {exc}", file=sys.stderr)
            code = 0
        else:
            raise
    if os.environ.get("MEMORY_GUARD_TIMING"):
        print(f"{(time.time() - t0) * 1000:.1f} ms", file=sys.stderr)
    sys.exit(code)


if __name__ == "__main__":
    main()
