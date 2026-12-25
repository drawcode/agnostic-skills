#!/usr/bin/env python3
"""Replay the memory guard rules over past Claude Code sessions: which rules fire, how often, on what.

Examples in guard/rules.json prove a matcher works; this shows how noisy it is on real prompts and tool
calls. Run it after adding or changing a rule. Read-only, no model call. A rule that fires many times per
session is too wide; one that never fires over many sessions may be too narrow.

Usage:
  memory_guard_replay.py [--sessions 60] [--project TEXT] [--rule ID] [--samples 3] [--jobs 4] [--json]
      --project  only project folders whose name contains TEXT (default: those under CONTEXT_OVERHEAD_WORKSPACES, else all)
      --rule     one rule only, with every sample printed
Exit codes: 0 ok, 2 no sessions or unknown rule.
Config: CLAUDE_CONFIG_DIR (default ~/.claude), MEMORY_GUARD_RULES and the rest as in overhead_paths.py.
"""

import argparse
import collections
import concurrent.futures
import json
import os
import re
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import memory_guard as guard  # noqa: E402
import overhead_paths as paths  # noqa: E402

# Text that reaches the transcript as a user message without being typed by the user.
NOT_TYPED = ("<", "This session is being continued", "Stop hook")


def events(path):
    """Prompts and tool calls of the main thread, as guard payloads."""
    with open(path, encoding="utf-8", errors="replace") as fh:
        for raw in fh:
            if '"type":"user"' not in raw and '"tool_use"' not in raw:
                continue
            try:
                entry = json.loads(raw)
            except ValueError:
                continue
            if entry.get("isSidechain") or entry.get("isMeta"):
                continue
            content = (entry.get("message") or {}).get("content") or []
            if entry.get("type") == "user":
                text = content if isinstance(content, str) else "\n".join(
                    b.get("text", "") for b in content if b.get("type") == "text")
                text = guard.typed(text)
                if text and not text.startswith(NOT_TYPED):
                    yield {"kind": "prompt", "text": text, "cwd": "/"}
            elif entry.get("type") == "assistant" and isinstance(content, list):
                for b in content:
                    if b.get("type") == "tool_use":
                        yield {"tool_name": b["name"], "tool_input": b.get("input") or {}, "cwd": "/", "branch": ""}


def sample(rule, raw):
    text = raw.get("text") or json.dumps(raw.get("tool_input"), ensure_ascii=False)
    for pat in (rule.get("when") or {}).values():
        m = re.search(pat, text)
        if m:
            return text[max(0, m.start() - 40):m.end() + 40].replace("\n", " ")[:160]
    return text[:120].replace("\n", " ")


def replay(path, rules, keep):
    """One session: events seen, characters injected, {rule id: [hits, samples]}."""
    fired, found, chars, seen = set(), {}, 0, 0
    for raw in events(path):
        seen += 1
        for r in guard.evaluate(rules, guard.normalize(raw), fired):
            if r.get("once"):
                fired.add(r["id"])
            got = found.setdefault(r["id"], [0, []])
            got[0] += 1
            chars += len(guard.line(r, "advise"))
            if len(got[1]) < keep:
                got[1].append(sample(r, raw))
    return seen, chars, found


def main():
    p = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    p.add_argument("--sessions", type=int, default=60, help="newest N transcripts")
    p.add_argument("--project", help="text in the project folder name")
    p.add_argument("--rule", help="only this rule id")
    p.add_argument("--samples", type=int, default=3)
    p.add_argument("--jobs", type=int, default=min(4, os.cpu_count() or 1), help="sessions read at the same time (default up to 4)")
    p.add_argument("--json", action="store_true")
    a = p.parse_args()
    rules = guard.load_rules()["rules"]
    if a.rule:
        rules = [r for r in rules if r["id"] == a.rule]
        if not rules:
            guard.die(f"no rule {a.rule}")
    root = paths.claude_home() / "projects"
    text = a.project
    if text is None:
        text = re.sub(r"[^A-Za-z0-9]", "-", str(paths.workspaces() or ""))
    files = sorted((f for f in root.glob("*/*.jsonl") if text in f.parent.name), key=lambda f: f.stat().st_mtime)[-a.sessions:]
    if not files:
        guard.die(f"no transcripts under {root}" + (f" for {text}" if text else ""))
    hits, samples, per = collections.Counter(), collections.defaultdict(list), []
    keep = 10 ** 6 if a.rule else a.samples
    jobs = max(1, min(a.jobs, len(files)))
    with concurrent.futures.ProcessPoolExecutor(jobs) as pool:
        for seen, chars, found in pool.map(replay, files, [rules] * len(files), [keep] * len(files)):
            for rid, (n, texts) in found.items():
                hits[rid] += n
                samples[rid].extend(texts[:max(0, keep - len(samples[rid]))])
            if seen:
                per.append((sum(n for n, _ in found.values()), chars // 4))
    counts, tokens = sorted(x[0] for x in per) or [0], sorted(x[1] for x in per) or [0]
    out = {"sessions": len(per), "hits_median": counts[len(counts) // 2], "hits_max": counts[-1],
           "tokens_median": tokens[len(tokens) // 2], "tokens_max": tokens[-1],
           "rules": {k: {"hits": v, "samples": samples[k]} for k, v in hits.most_common()},
           "never": [r["id"] for r in rules if not hits[r["id"]]]}
    if a.json:
        print(json.dumps(out, ensure_ascii=False))
        return 0
    print(f"{out['sessions']} sessions; hits per session median {out['hits_median']}, max {out['hits_max']}; "
          f"tokens median {out['tokens_median']}, max {out['tokens_max']}")
    for k, v in out["rules"].items():
        print(f"{v['hits']:5}  {k}")
        for s in v["samples"]:
            print(f"         {s}")
    print("never fired: " + (", ".join(out["never"]) or "none"))
    return 0


if __name__ == "__main__":
    sys.exit(main())
