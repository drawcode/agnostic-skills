#!/usr/bin/env python3
"""Measure the always-loaded instruction overhead and compare it with a budget. Silent when fine.

Sums the size of every file in guard/always-loaded.json (user and workspace instruction files, what they
@-import, and the memory index of the workspace) at ~4 characters per token. No model call, no network, milliseconds. The files are
only the part you control; --measured reads the real first-request prompt size per harness.

Usage:
  overhead_check.py                 # silent and exit 0 when under budget and not grown; else one line
  overhead_check.py --report        # always print the per-file table
  overhead_check.py --json          # machine-readable
  overhead_check.py --snapshot      # record the current total as the baseline for the grown check
  overhead_check.py --cwd DIR       # the workspace to check (default: CONTEXT_OVERHEAD_WORKSPACES, else the current folder)
  overhead_check.py --extra NAME=TOKENS ...   # a driver adds what only it knows (e.g. skills=2300)
  overhead_check.py --measured [--last N] [--all] [--json]
      # real first-request prompt (system + tools + instructions + first prompt) of the last N sessions
      # per harness started in this workspace: claude-code (transcripts; headless `claude -p` and haiku
      # runs skipped unless --all, since test runs started inside VS Code carry its entrypoint), opencode (opencode.db, plus a per-section breakdown of what opencode
      # injects: codemode catalog, skill list, instructions, MCP guidance) and codex (rollouts).
      # Exit 1 when a harness's newest session is over its measured_budget_tokens entry.
Exit codes: 0 ok, 1 over budget or grew past the baseline, 2 bad config.
Config: <root>/guard/always-loaded.json, found by overhead_paths.py (files, fixed, budget_tokens, grow_tolerance_tokens,
measured_budget_tokens). State file: OVERHEAD_STATE (default ~/.cache/memory-guard/overhead.json).
"""

import argparse
import datetime
import glob
import json
import os
import re
import sqlite3
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import overhead_paths as paths  # noqa: E402

CONFIG = paths.budget_file()
STATE = Path(os.environ.get("OVERHEAD_STATE") or paths.state_dir() / "overhead.json")
CHARS_PER_TOKEN = 4


def project_dir(root):
    """Claude Code's folder name for a workspace: every character but letters and digits becomes a dash."""
    return re.sub(r"[^A-Za-z0-9]", "-", str(root))


def expand(p, root):
    p = p.replace("{memory}", str(paths.claude_home() / "projects" / project_dir(root) / "memory"))
    return Path(os.path.expanduser(p)) if p.startswith(("~", "/")) else root / p


def with_imports(path, seen):
    """The file and everything it @-imports on a line of its own, each once."""
    path = path.resolve()
    if path in seen or not path.is_file():
        return
    seen.append(path)
    for m in re.finditer(r"^@(\S+)\s*$", path.read_text(encoding="utf-8", errors="replace"), flags=re.M):
        target = Path(os.path.expanduser(m.group(1)))
        with_imports(target if target.is_absolute() else path.parent / target, seen)


def measure(cfg, extras, root):
    rows, files = [], []
    for entry in cfg["files"]:
        with_imports(expand(entry, root), files)
    for path in files:
        size = path.stat().st_size
        rows.append({"name": paths.tilde(path), "tokens": size // CHARS_PER_TOKEN, "bytes": size})
    for name, tok in {**cfg.get("fixed", {}), **extras}.items():
        rows.append({"name": f"[{name}]", "tokens": int(tok), "bytes": 0})
    return rows


def load_state():
    try:
        return json.loads(STATE.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}


# --- measured mode: real first-request size per harness ----------

def read_jsonl(path):
    with open(path, encoding="utf-8", errors="replace") as f:
        for raw in f:
            try:
                yield json.loads(raw)
            except ValueError:
                continue


def epoch(stamp, path):
    """Seconds from an ISO timestamp, else the file's own time."""
    try:
        return datetime.datetime.fromisoformat(stamp.replace("Z", "+00:00")).timestamp()
    except (AttributeError, ValueError):
        return os.path.getmtime(path)


def has_table(con, name):
    return con.execute("select 1 from sqlite_master where type = 'table' and name = ?", (name,)).fetchone() is not None


def _stamp(ts):
    return datetime.datetime.fromtimestamp(ts).strftime("%m-%d %H:%M")


def measured_claude(root, last, include_headless):
    enc = project_dir(root)
    rows = []
    for f in glob.glob(os.path.join(str(paths.claude_home()), "projects", enc, "*.jsonl")):
        entry, first, model = None, None, "?"
        for e in read_jsonl(f):
            entry = entry or e.get("entrypoint")
            u = (e.get("message") or {}).get("usage") if e.get("type") == "assistant" else None
            if u:
                model = (e.get("message") or {}).get("model") or "?"
                first = (sum(u.get(k) or 0 for k in ("input_tokens", "cache_read_input_tokens", "cache_creation_input_tokens")),
                         epoch(e.get("timestamp"), f))
                break
        if not first or not first[0] or (not include_headless and (entry == "sdk-cli" or "haiku" in model)):
            continue
        rows.append({"harness": "claude-code", "when": first[1], "tokens": first[0],
                     "label": f"{os.path.basename(f)[:8]} {entry or '?'} {model}"})
    return sorted(rows, key=lambda r: r["when"])[-last:]


def measured_opencode(root, last):
    db = os.environ.get("OPENCODE_DB") or os.path.expanduser("~/.local/share/opencode/opencode.db")
    if not os.path.exists(db):
        return [], {}
    con = sqlite3.connect(f"file:{db}?mode=ro", uri=True)
    if not has_table(con, "session_v2"):
        return [], {}
    rows = []
    q = ("select id, title, time_created from session_v2 where parent_id is null and directory = ? "
         "order by time_created desc limit ?")
    for sid, title, tc in con.execute(q, (str(root), last * 3)):
        r = con.execute("select data from session_message where session_id = ? and type = 'assistant' "
                        "order by seq limit 1", (sid,)).fetchone()
        if not r:
            continue
        t = json.loads(r[0]).get("tokens") or {}
        c = t.get("cache") or {}
        rows.append({"harness": "opencode", "when": tc / 1000, "sid": sid, "label": (title or "")[:40],
                     "tokens": (t.get("input") or 0) + (c.get("read") or 0) + (c.get("write") or 0)})
        if len(rows) == last:
            break
    rows.sort(key=lambda r: r["when"])
    sections = {}
    if rows and has_table(con, "instruction_state"):
        st = con.execute("select initial_values from instruction_state where session_id = ? "
                         "order by epoch_start limit 1", (rows[-1]["sid"],)).fetchone()
        for key, h in (json.loads(st[0]).items() if st else []):
            b = con.execute("select value from instruction_blob where hash = ?", (h,)).fetchone()
            v = b[0] if b else ""
            sections[key] = len(v if isinstance(v, str) else bytes(v)) // CHARS_PER_TOKEN
    return rows, sections


def measured_codex(root, last):
    rows = []
    home = os.environ.get("CODEX_HOME") or os.path.expanduser("~/.codex")
    files = sorted(glob.glob(os.path.join(home, "sessions", "**", "rollout-*.jsonl"),
                             recursive=True), key=os.path.getmtime)[-200:]
    for f in files:
        cwd = None
        for e in read_jsonl(f):
            p = e.get("payload") or {}
            if e.get("type") == "session_meta":
                cwd = p.get("cwd")
            u = (p.get("info") or {}).get("last_token_usage") if p.get("type") == "token_count" else None
            if u and u.get("input_tokens"):
                if not cwd or cwd.startswith(str(root)):
                    rows.append({"harness": "codex", "when": os.path.getmtime(f),
                                 "tokens": u["input_tokens"], "label": os.path.basename(f)[-14:-6]})
                break
    return rows[-last:]


def run_measured(cfg, a):
    root = Path(a.cwd).resolve()
    budgets = cfg.get("measured_budget_tokens", {})
    out, sections = [], {}
    for name, fn in (("claude-code", lambda: measured_claude(root, a.last, a.all)),
                     ("opencode", lambda: measured_opencode(root, a.last)),
                     ("codex", lambda: measured_codex(root, a.last))):
        try:
            got = fn()
        except Exception as exc:  # a reader must never break the check
            print(f"overhead_check: {name} unreadable: {exc}", file=sys.stderr)
            continue
        if name == "opencode":
            got, sections = got
        out.extend(got)
    over = []
    for h in ("claude-code", "opencode", "codex"):
        mine = [r for r in out if r["harness"] == h]
        if mine and budgets.get(h) and mine[-1]["tokens"] > budgets[h]:
            over.append(f"{h} {mine[-1]['tokens'] / 1000:.1f}K > {budgets[h] / 1000:.1f}K")
    if a.json:
        print(json.dumps({"sessions": [{k: v for k, v in r.items() if k != "sid"} for r in out],
                          "opencode_sections": sections, "budgets": budgets, "over": over}))
        return 1 if over else 0
    for h in ("claude-code", "opencode", "codex"):
        mine = [r for r in out if r["harness"] == h]
        if not mine:
            print(f"{h}: no first-request usage recorded for this workspace")
            continue
        print(f"{h} (first request, budget {budgets.get(h, 'none')})")
        for r in mine:
            print(f"  {_stamp(r['when'])} {r['tokens']:8,}  {r['label']}")
    if sections:
        print("opencode sections, newest session (~chars/4; tool schemas and the first prompt are the rest)")
        for k, v in sorted(sections.items(), key=lambda kv: -kv[1]):
            print(f"  {v:8,}  {k}")
    if over:
        print("over: " + "; ".join(over))
    return 1 if over else 0


def main():
    p = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    p.add_argument("--report", action="store_true")
    p.add_argument("--json", action="store_true")
    p.add_argument("--snapshot", action="store_true")
    p.add_argument("--cwd", default=str(paths.workspaces() or Path.cwd()), help="workspace to check")
    p.add_argument("--extra", nargs="*", default=[])
    p.add_argument("--measured", action="store_true", help="real first-request size per harness")
    p.add_argument("--last", type=int, default=5, help="sessions per harness for --measured")
    p.add_argument("--all", action="store_true", help="--measured: include headless claude -p runs")
    a = p.parse_args()
    try:
        cfg = json.loads(CONFIG.read_text(encoding="utf-8"))
        extras = dict(x.split("=", 1) for x in a.extra)
    except (OSError, ValueError) as exc:
        print(f"overhead_check: bad config or --extra: {exc}", file=sys.stderr)
        return 2
    if a.measured:
        return run_measured(cfg, a)
    rows = measure(cfg, extras, Path(a.cwd).resolve())
    total = sum(r["tokens"] for r in rows)
    budget = int(cfg.get("budget_tokens", 0))
    tol = int(cfg.get("grow_tolerance_tokens", 200))
    base = load_state().get("total")
    over = bool(budget) and total > budget
    grew = base is not None and total > base + tol
    if a.snapshot:
        try:
            STATE.parent.mkdir(parents=True, exist_ok=True)
            STATE.write_text(json.dumps({"total": total}), encoding="utf-8")
        except OSError as exc:
            print(f"overhead_check: cannot write state: {exc}", file=sys.stderr)
    top = sorted(rows, key=lambda r: -r["tokens"])
    if a.json:
        print(json.dumps({"total": total, "budget": budget, "baseline": base, "over": over, "grew": grew, "rows": top}))
    elif a.report:
        for r in top:
            print(f"{r['tokens']:7d}  {r['name']}")
        print(f"{total:7d}  TOTAL (budget {budget or 'none'}, baseline {base})")
    elif over or grew:
        worst = ", ".join(f"{r['name']} {r['tokens'] / 1000:.1f}K" for r in top[:3])
        why = f"over budget {budget / 1000:.1f}K" if over else f"grew from {base / 1000:.1f}K"
        print(f"overhead {total / 1000:.1f}K ({why}): {worst}")
    return 1 if (over or grew) else 0


if __name__ == "__main__":
    sys.exit(main())
