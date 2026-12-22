#!/usr/bin/env python3
"""File-backed key/value cache for scripts that call APIs between runs (stdlib only).

Part of the api-call-optimizer skill (SKILL.md one folder up). Cache TERMINAL FACTS only: an
answer that can never flip back (a merged PR stays merged, a finished build keeps its result, an
uploaded build keeps its number). Never cache a decision derived from mutable state, and never let
a write path (--apply, delete, post, upload) read the cache.

Library use (import from the skill path, or copy this file next to your script):
  from call_cache import CallCache

  cache = CallCache(path)                     # JSON file; created on the first write
  merged = cache.get(f"pr_merged/{repo}/{n}")
  if merged is None:
      merged = fetch_pr(repo, n)["merged"]
      if merged:                              # terminal: store with no expiry
          cache.set(f"pr_merged/{repo}/{n}", True)
  cache.set(key, value, ttl_seconds=900)      # read-mostly data: a TTL instead
  cache.invalidate(key); cache.clear()

Fingerprints (append-only data only, such as an event log whose rows never change):
  if not cache.fingerprint_hit("events/x", rows, ts_field="at"):
      cache.set_with_fingerprint("events/x", rows, ts_field="at")
  A count + latest-timestamp fingerprint misses state changes on rows already in a list, so it
  is wrong for PR, ticket, build or branch lists.

Commands:
  call_cache.py check [--cache PATH] [--json]   stats; exit 1 when the file is unreadable
  call_cache.py clear [--cache PATH]            wipe all entries
  call_cache.py --selftest                      round-trip, TTL expiry and corrupt-file checks

Default cache path: <system temp dir>/call_cache.json (tempfile.gettempdir()).
Exit codes: 0 ok, 1 unreadable cache or selftest failure, 2 usage error.
"""

import argparse
import json
import os
import sys
import tempfile
import time
from pathlib import Path

CACHE_FORMAT = 1


class CallCache:
    def __init__(self, path):
        self.path = Path(path)
        self.load_error = None
        self._data = self._load()

    def _load(self):
        empty = {"format": CACHE_FORMAT, "entries": {}}
        if not self.path.exists():
            return empty
        try:
            with open(self.path, encoding="utf-8") as fh:
                data = json.load(fh)
        except (OSError, ValueError) as exc:
            self.load_error = str(exc)
            return empty
        entries = data.get("entries") if isinstance(data, dict) else None
        if not isinstance(entries, dict):
            self.load_error = "no entries object"
            return empty
        # keep every well-formed entry; drop only the malformed ones (a cache, so a miss is safe)
        data["entries"] = {k: e for k, e in entries.items() if isinstance(e, dict) and "value" in e}
        return data

    def _save(self):
        tmp = self.path.with_name(self.path.name + ".tmp")
        try:
            self.path.parent.mkdir(parents=True, exist_ok=True)
            with open(tmp, "w", encoding="utf-8", newline="\n") as fh:
                json.dump(self._data, fh, indent=2)
                fh.write("\n")
            os.replace(tmp, self.path)
        except OSError as exc:
            print(f"call_cache: could not write {self.path}: {exc}", file=sys.stderr)
            try:
                tmp.unlink()
            except OSError:
                pass

    @staticmethod
    def _expired(entry, now=None):
        exp = entry.get("expires_at")
        return bool(exp) and exp < (now or time.time())

    def get(self, key):
        """The cached value, or None when missing or expired."""
        entry = self._data["entries"].get(key)
        if not entry or self._expired(entry):
            return None
        return entry.get("value")

    def set(self, key, value, ttl_seconds=0):
        """Store value. ttl_seconds=0 means no expiry (terminal facts)."""
        self._data["entries"][key] = {
            "value": value, "stored_at": time.time(),
            "expires_at": time.time() + ttl_seconds if ttl_seconds > 0 else None,
        }
        self._save()

    def invalidate(self, key):
        if self._data["entries"].pop(key, None) is not None:
            self._save()

    def clear(self):
        self._data["entries"] = {}
        self._save()

    @staticmethod
    def _fingerprint(items, ts_field):
        stamps = [i[ts_field] for i in items if i.get(ts_field)]
        return {"count": len(items), "latest": max(stamps) if stamps else ""}

    def fingerprint_hit(self, key, items, ts_field):
        """True when the stored fingerprint matches items. Append-only data only."""
        entry = self._data["entries"].get(key)
        return bool(entry and entry.get("fingerprint") == self._fingerprint(items, ts_field))

    def set_with_fingerprint(self, key, items, ts_field, ttl_seconds=0):
        self.set(key, items, ttl_seconds)
        self._data["entries"][key]["fingerprint"] = self._fingerprint(items, ts_field)
        self._save()

    def stats(self):
        now = time.time()
        entries = self._data["entries"]
        expired = sum(1 for e in entries.values() if self._expired(e, now))
        return {"total": len(entries), "expired": expired, "live": len(entries) - expired,
                "keys": sorted(entries)}


def default_cache_path(name="call_cache"):
    return Path(tempfile.gettempdir()) / f"{name}.json"


def cmd_check(args):
    path = Path(args.cache) if args.cache else default_cache_path()
    if not path.exists():
        print(f"no cache file at {path}", file=sys.stderr)
        return 0
    cache = CallCache(path)
    if cache.load_error:
        print(f"cache unreadable: {path}: {cache.load_error}", file=sys.stderr)
        return 1
    st = cache.stats()
    if args.json:
        st["path"] = str(path)
        print(json.dumps(st))
        return 0
    print(f"cache: {path}  total={st['total']}  live={st['live']}  expired={st['expired']}")
    for k in st["keys"]:
        e = cache._data["entries"][k]
        print(f"  {'expired' if cache._expired(e) else 'live'} {'fp' if e.get('fingerprint') else 'no-fp'}  {k}")
    return 0


def cmd_clear(args):
    path = Path(args.cache) if args.cache else default_cache_path()
    if path.exists():
        CallCache(path).clear()
        print(f"cleared {path}", file=sys.stderr)
    return 0


def selftest():
    fails = []
    with tempfile.TemporaryDirectory() as d:
        p = Path(d) / "c.json"
        c = CallCache(p)
        c.set("a", {"x": 1})
        c.set("b", 2, ttl_seconds=1)
        c2 = CallCache(p)
        if c2.get("a") != {"x": 1} or c2.get("b") != 2:
            fails.append("round-trip")
        c2._data["entries"]["b"]["expires_at"] = time.time() - 1
        if c2.get("b") is not None:
            fails.append("ttl expiry")
        rows = [{"at": "1"}, {"at": "2"}]
        c2.set_with_fingerprint("log", rows, "at")
        if not CallCache(p).fingerprint_hit("log", rows, "at") or c2.fingerprint_hit("log", rows[:1], "at"):
            fails.append("fingerprint")
        with open(p, "w", encoding="utf-8") as fh:
            fh.write("{not json")
        bad = CallCache(p)
        if not bad.load_error or bad.get("a") is not None:
            fails.append("corrupt file is reported")
        ns = argparse.Namespace(cache=str(p), json=False)
        if cmd_check(ns) != 1:
            fails.append("check exits 1 on a corrupt file")
    for f in fails:
        print(f"selftest: failed {f}", file=sys.stderr)
    print("selftest ok" if not fails else "selftest FAILED", file=sys.stderr)
    return 1 if fails else 0


def main():
    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument("--selftest", action="store_true", help="run the built-in checks")
    sub = p.add_subparsers(dest="cmd")
    pc = sub.add_parser("check", help="print stats; exit 1 when the cache file is unreadable")
    pc.add_argument("--cache", metavar="PATH")
    pc.add_argument("--json", action="store_true")
    pk = sub.add_parser("clear", help="wipe all entries")
    pk.add_argument("--cache", metavar="PATH")
    a = p.parse_args()
    if a.selftest:
        return selftest()
    if a.cmd == "check":
        return cmd_check(a)
    if a.cmd == "clear":
        return cmd_clear(a)
    p.print_help(sys.stderr)
    return 2


if __name__ == "__main__":
    sys.exit(main())
