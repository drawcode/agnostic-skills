#!/usr/bin/env python3
"""Keep skills out of the always-loaded skill list, and prove each one can still be reached.

Your own skills carry `disable-model-invocation: true` (still typed as /name). Skills you do not own (synced, bundled) are
set by `skillOverrides` in each workspace's .claude/settings.local.json. A hidden skill is reached by path: a rule in
guard/rules.json names it when a prompt or tool call needs it, and skills/skill-routes.md lists every one.

  skills_on_demand.py                 # check; exit 1 on drift: a skill still on, overrides missing, a synced skill with no
                                      # state, or a skill with no rule or route
  skills_on_demand.py --apply         # write the flags and the overrides (routes and rules are written by hand)
  skills_on_demand.py --init          # write a starting config and route table from the skills found; keeps existing files
  skills_on_demand.py --path NAME ... # print the SKILL.md path of a hidden skill (ours, user or synced)
  skills_on_demand.py --quiet | --json

Config: <root>/skills/skill-overrides.json, found by overhead_paths.py: `own` = globs of your SKILL.md files relative to the
root, `targets` = workspaces to write, and one list per state. --root / SKILLS_ROOT: folder the targets are relative to
(default: CONTEXT_OVERHEAD_WORKSPACES, else the current folder). SKILLS_HOME: default ~/.claude/skills.
Exit codes: 0 in sync, 1 drift or name not found, 2 bad config.
"""
import argparse
import json
import os
import re
import sys
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path[:0] = [str(HERE), str(HERE.parent / "sessions")]
import overhead_paths as paths  # noqa: E402

CONFIG, ROUTES, RULES = paths.skills_file(), paths.routes_file(), paths.rules_file()
HOME = Path(os.environ.get("SKILLS_HOME") or Path.home() / ".claude" / "skills")
STATES = ("name-only", "user-invocable-only", "off")
FLAG = "disable-model-invocation: true"


def read(p):
    return p.read_text(encoding="utf-8")


def write(p, text):
    p.parent.mkdir(parents=True, exist_ok=True)
    with open(p, "w", encoding="utf-8", newline="\n") as f:
        f.write(text)


def skill_name(path):
    m = re.search(r"(?m)^name:\s*[\"']?([\w:.-]+)", read(path)[:3000])
    return m.group(1) if m else path.parent.name


def own(cfg):
    files = sorted({p for g in cfg["own"] for p in paths.ROOT.glob(g)})
    return {skill_name(p): p for p in files}


def synced():
    return {p.parent.name: p for p in sorted(HOME.glob("synced/*/*/SKILL.md"))}


def user_skills():
    """Real folders in the user skills dir (not links into contexts)."""
    return {p.parent.name: p for p in sorted(HOME.glob("*/SKILL.md")) if not p.parent.is_symlink()}


def flagged(text):
    end = text.find("\n---", 4)
    return text.startswith("---\n") and end != -1 and re.search(r"(?m)^%s\s*$" % FLAG, text[:end]) is not None


def init():
    """Starter config (every skill found is hidden but typed as /name) and the route table that names each one."""
    found = dict({"anthropic-skills:" + n: p for n, p in synced().items()}, **user_skills())
    rows = []
    for name, p in sorted(found.items()):
        m = re.search(r"(?m)^description:\s*(.+)$", read(p)[:3000])
        about = m.group(1).strip("\"'").replace("|", "/") if m else ""
        rows.append("| %s | `%s` |" % (about[:117] + "..." if len(about) > 120 else about, name))
    cfg = {"own": [], "targets": ["."], "name-only": [], "user-invocable-only": sorted(found), "off": []}
    table = ("# Skill routes\n\nThese skills are not in the always-loaded list. When a task fits a row, get the file with\n"
             "`skills_on_demand.py --path NAME` and read it.\n\n| When the task is | Skill |\n| --- | --- |\n" + "\n".join(rows) + "\n")
    for path, text in ((CONFIG, json.dumps(cfg, indent=2, ensure_ascii=False) + "\n"), (ROUTES, table)):
        if path.exists():
            print("kept   %s" % path)
        else:
            write(path, text)
            print("wrote  %s" % path)
    return 0


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--apply", action="store_true")
    ap.add_argument("--init", action="store_true")
    ap.add_argument("--path", nargs="+", metavar="NAME")
    ap.add_argument("--quiet", action="store_true", help="print only when something drifted")
    ap.add_argument("--json", action="store_true")
    ap.add_argument("--root", default=os.environ.get("SKILLS_ROOT") or str(paths.workspaces() or Path.cwd()))
    a = ap.parse_args()
    if a.init:
        return init()
    try:
        cfg = json.loads(read(CONFIG))
        mine, theirs = own(cfg), dict(synced(), **user_skills())
        wanted = {n: s for s in STATES for n in cfg.get(s, [])}
        routed = "\n".join(read(p) for p in (ROUTES, RULES) if p.is_file())
    except (OSError, ValueError, KeyError) as exc:
        print("skills_on_demand: %s" % exc, file=sys.stderr)
        return 2
    if a.path:
        missing = 0
        for n in a.path:
            p = mine.get(n) or theirs.get(n.split(":")[-1])
            missing += p is None
            print(p if p else "%s: not found" % n, file=sys.stdout if p else sys.stderr)
        return 1 if missing else 0

    problems = []
    for name, p in mine.items():
        text = read(p)
        if not flagged(text):
            if a.apply:
                end = text.index("\n---", 4)
                head = re.sub(r"(?m)^disable-model-invocation:.*\n?", "", text[:end]).rstrip("\n")
                write(p, head + "\n" + FLAG + text[end:])
            else:
                problems.append("still listed: %s" % name)
    for n in list(synced()):
        if "anthropic-skills:" + n not in wanted:
            problems.append("synced skill with no state in skill-overrides.json: anthropic-skills:%s" % n)
    for n in user_skills():
        if n not in wanted:
            problems.append("user skill with no state in skill-overrides.json: %s" % n)
    for n in list(mine) + [w.split(":")[-1] for w, s in wanted.items() if s == "user-invocable-only"]:
        if not re.search(r"(?<![\w-])%s(?![\w-])" % re.escape(n), routed):
            problems.append("no rule or route names: %s" % n)
    for rel in cfg["targets"]:
        ws = Path(a.root).expanduser() / rel
        if not ws.is_dir():
            continue
        f = ws / ".claude" / "settings.local.json"
        data = json.loads(read(f)) if f.is_file() else {}
        have = data.get("skillOverrides", {})
        drift = [n for n, s in wanted.items() if have.get(n) != s]
        if drift and a.apply:
            data["skillOverrides"] = dict(sorted(dict(have, **wanted).items()))
            write(f, json.dumps(data, indent=2, ensure_ascii=False) + "\n")
        elif drift:
            problems.append("%s: %d overrides missing" % (rel, len(drift)))
    if a.json:
        print(json.dumps({"ok": not problems, "own": sorted(mine), "problems": problems}, indent=1))
    elif problems:
        print("skills_on_demand: %d problem(s); fix flags and overrides with --apply" % len(problems))
        print("\n".join("  - " + p for p in problems))
    elif not a.quiet:
        print("%d own skills and %d others on demand" % (len(mine), len(wanted)))
    return 1 if problems else 0


if __name__ == "__main__":
    sys.exit(main())
