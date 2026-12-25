#!/usr/bin/env python3
"""Which context limit is cheapest for you: replay your own Claude Code threads at several limits.

Part of the auto-thread skill. Reads local transcripts only, calls nothing, and prints totals, never text.
It takes the real growth and output of every request, joins your threads into long goals, and prices each
goal split at each limit, against one long thread: one that keeps growing (auto-compact off, or not reached
yet), and one that auto-compacts. "Tokens" counts all of them, cached or not. A split adds a capture (8 requests) at the end of each thread, and a start plus a warm-up at the
beginning of the next. A compact adds one summary, and no warm-up, which flatters it if you see re-reading.

It is a model, not a bill: it assumes the work takes the same steps either way, and a warm cache. The first
line compares it with what the same threads cost at these prices, so you can see how far off it is.

Usage: ctx_replay.py [--limits 100,150,200,...] [--days 45] [--files 250] [--json]
  --limits K,K,...   context limits to try, in thousands of tokens (100,130,160,200,250,300)
  --goal-k K         join threads until a goal has grown this much (700)
  --start-k K        context a fresh headless thread starts with (25); a chat starts higher
  --warmup-k K       what a thread reads before its first edit; default: the median of your own threads
  --compact-k K      context at which the long thread auto-compacts (370)
  --prices I,W,R,O   USD per million tokens: input, cache write, cache read, output (4,8,0.2,20)
  --days N, --files N   only transcripts this recent, and at most this many, largest first
  --dir PATH         transcripts folder (~/.claude/projects, or $CLAUDE_CONFIG_DIR/projects)

Exit codes: 0 ok, 1 not enough transcripts, 2 bad input.
"""
import argparse
import glob
import json
import os
import re
import sys
import time
from concurrent.futures import ProcessPoolExecutor

CAPTURE = (8, 3200, 1100)   # requests, growth and output of each: median of eight captures in real runs
WARMUP_OUT = 300
COMPACT = (14000, 5000)    # what a compact keeps on top of the start, and the summary's output
EDITS = ("Edit", "Write", "NotebookEdit")
# Many threads edit through the shell and never call an edit tool.
SHELL_EDIT = re.compile(r"\bsed -i|\bgit (commit|apply|merge)\b|\.write(_text)?\(|\bcat >+ ?(?!/dev/)[^|;&]*<<")


def edits(block):
    if not isinstance(block, dict) or block.get("type") != "tool_use":
        return False
    return block.get("name") in EDITS or (
        block.get("name") == "Bash" and bool(SHELL_EDIT.search(str((block.get("input") or {}).get("command") or ""))))


def read_thread(path):
    """([[input, read, write, output], ...] per request, (warm-up tokens, requests) or None)."""
    seen, order, warm = {}, [], None
    try:
        with open(path, encoding="utf-8", errors="replace") as f:
            for line in f:
                if '"assistant"' not in line or '"usage"' not in line:
                    continue
                try:
                    o = json.loads(line)
                except ValueError:
                    continue
                msg = o.get("message") or {}
                key, u = msg.get("id"), msg.get("usage") or {}
                if o.get("type") != "assistant" or o.get("isSidechain") or not key or msg.get("model") == "<synthetic>":
                    continue
                if key not in seen:
                    order.append(key)
                seen[key] = [u.get(k) or 0 for k in ("input_tokens", "cache_read_input_tokens",
                                                     "cache_creation_input_tokens", "output_tokens")]
                if warm is None and any(edits(b) for b in msg.get("content") or []):
                    warm = (max(0, sum(seen[key][:3]) - sum(seen[order[0]][:3])), len(order))
    except OSError:
        pass
    return [seen[k] for k in order], warm


def steps(thread):
    """(growth, output) of each request. A compact shows as no growth."""
    last, out = sum(thread[0][:3]), []
    for r in thread:
        size = sum(r[:3])
        out.append((max(0, size - last), r[3]))
        last = size
    return out


def price(work, limit, start, warm, warm_requests, usd):
    """(cost, threads) of one goal; limit None is one thread that keeps growing."""
    _, write, read, output = usd
    ctx, cost, threads = start, start * write, 1
    for grow, out in work:
        if limit and ctx + grow >= limit:
            for _ in range(CAPTURE[0]):
                cost += ctx * read + CAPTURE[1] * write + CAPTURE[2] * output
                ctx += CAPTURE[1]
            ctx, threads = start, threads + 1
            cost += start * write
            for _ in range(warm_requests):
                cost += ctx * read + warm / warm_requests * write + WARMUP_OUT * output
                ctx += warm / warm_requests
        cost += ctx * read + grow * write + out * output
        ctx += grow
    return cost, threads


def compacting(work, full, start, usd):
    """(cost, compacts) of one goal in one thread that auto-compacts at `full`."""
    _, write, read, output = usd
    ctx, cost, compacts = start, start * write, 0
    for grow, out in work:
        if ctx + grow >= full:
            cost += ctx * read + COMPACT[1] * output + COMPACT[0] * write
            ctx, compacts = start + COMPACT[0], compacts + 1
        cost += ctx * read + grow * write + out * output
        ctx += grow
    return cost, compacts


def numbers(text, name, count=None):
    try:
        out = [float(x) for x in text.split(",")]
    except ValueError:
        out = []
    if not out or min(out) <= 0 or (count and len(out) != count):
        print(f"ctx_replay: bad {name}: {text}", file=sys.stderr)
        sys.exit(2)
    return out


def main():
    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument("--limits", default="100,130,160,200,250,300")
    p.add_argument("--goal-k", type=float, default=700)
    p.add_argument("--start-k", type=float, default=25)
    p.add_argument("--warmup-k", type=float)
    p.add_argument("--compact-k", type=float, default=370)
    p.add_argument("--prices", default="4,8,0.2,20")
    p.add_argument("--days", type=float, default=45)
    p.add_argument("--files", type=int, default=250)
    p.add_argument("--dir", default=os.path.join(
        os.environ.get("CLAUDE_CONFIG_DIR") or os.path.join(os.path.expanduser("~"), ".claude"), "projects"))
    p.add_argument("--json", action="store_true")
    a = p.parse_args()
    usd = [x / 1e6 for x in numbers(a.prices, "--prices", 4)]
    limits = sorted(numbers(a.limits, "--limits"))

    since, sized = time.time() - a.days * 86400, []
    for path in glob.glob(os.path.join(os.path.expanduser(a.dir), "*", "*.jsonl")):
        st = os.stat(path)
        if st.st_mtime >= since:
            sized.append((st.st_size, path))
    paths = [path for _, path in sorted(sized, reverse=True)[:a.files]]
    with ProcessPoolExecutor(max(1, min(4, (os.cpu_count() or 2) // 2))) as pool:
        read = list(pool.map(read_thread, paths, chunksize=4))
    threads = [t for t, _ in read if len(t) >= 20]
    warms = sorted(w for t, w in read if len(t) >= 20 and w)
    goals, work, grown = [], [], 0
    for t in threads:
        for step in steps(t):
            work.append(step)
            grown += step[0]
        if grown >= a.goal_k * 1000:
            goals.append(work)
            work, grown = [], 0
    if len(goals) < 3 or not (warms or a.warmup_k):
        print(f"ctx_replay: {len(threads)} usable threads make {len(goals)} goals; 3 are needed. "
              "Try more --days or a smaller --goal-k.", file=sys.stderr)
        return 1
    warm = a.warmup_k * 1000 if a.warmup_k else warms[len(warms) // 2][0]
    warm_requests = max(1, sorted(w[1] for w in warms)[len(warms) // 2]) if warms else 25
    start = a.start_k * 1000

    actual = sum(r[0] * usd[0] + r[1] * usd[2] + r[2] * usd[1] + r[3] * usd[3] for t in threads for r in t)
    modelled = sum(price(steps(t), None, sum(t[0][:3]), 0, 1, usd)[0] for t in threads)
    long = [compacting(g, a.compact_k * 1000, start, usd) for g in goals]
    base, each = sum(c for c, _ in long), [1, 1, 1, 1]
    grow_cost, grow_tokens = (sum(price(g, None, start, 0, 1, p)[0] for g in goals) for p in (usd, each))
    rows = []
    for k in limits:
        if k * 1000 < start + warm + 20000:
            rows.append({"limit_k": k, "cost": None, "tokens": None, "cost_vs_compacting": None, "threads": None})  # no room left to work
            continue
        got = [price(g, k * 1000, start, warm, warm_requests, usd) for g in goals]
        rows.append({"limit_k": k, "cost": round(sum(c for c, _ in got) / grow_cost, 3),
                     "tokens": round(sum(price(g, k * 1000, start, warm, warm_requests, each)[0] for g in goals) / grow_tokens, 3),
                     "cost_vs_compacting": round(sum(c for c, _ in got) / base, 3),
                     "threads": round(sum(n for _, n in got) / len(goals), 1)})
    out = {"threads": len(threads), "requests": sum(map(len, threads)), "goals": len(goals),
           "compacts_per_goal": round(sum(n for _, n in long) / len(goals), 1),
           "model_vs_actual": round(modelled / actual, 3) if actual else None, "start_k": a.start_k,
           "warmup_k": round(warm / 1000, 1), "warmup_requests": warm_requests,
           "goal_growth_k": round(sum(s[0] for g in goals for s in g) / len(goals) / 1000), "limits": rows}
    if a.json:
        print(json.dumps(out, indent=1))
        return 0
    print(f"{out['threads']} threads, {out['requests']} requests; the model prices them at "
          f"{out['model_vs_actual']:.0%} of their real tokens' cost")
    print(f"{out['goals']} goals of ~{out['goal_growth_k']}K tokens each; a new thread starts at {a.start_k:g}K and "
          f"warms up with {out['warmup_k']:g}K over {warm_requests} requests")
    print(f"a thread that auto-compacts does so at {a.compact_k:g}K, {out['compacts_per_goal']:g} times per goal\n")
    print("        against one growing thread    against one that")
    print("limit   cost      tokens              auto-compacts: cost    threads per goal")
    for r in rows:
        print(f"{r['limit_k']:4g}K   " + (f"{r['cost']:>4.0%}      {r['tokens']:>4.0%}                {r['cost_vs_compacting']:>4.0%}"
                                          f"                   {r['threads']:g}" if r["cost"]
                                          else "no room to work after the warm-up"))
    return 0


if __name__ == "__main__":
    sys.exit(main())
