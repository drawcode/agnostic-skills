#!/usr/bin/env python3
"""Audit Python scripts (or shell scripts / transcripts) for expensive API call patterns.

Part of the api-call-optimizer skill (SKILL.md one folder up).

Findings:
  per-item-loop      An API-shaped call inside a loop (for, comprehension) whose arguments use
                     a loop variable: candidate for a server-side filter or a bulk fetch plus a
                     local lookup (Pattern A).
  repeated-call      The identical call expression appears more than once: hold the first
                     result in an in-process dict (Pattern E).
  missing-fields     A Jira/Confluence-shaped payload with no fields filter (Pattern C).
  sequential-fanout  The same API-shaped function called several times within a few lines,
                     outside a loop: candidate for a bulk endpoint or a thread pool (Pattern D).

What counts as an API call (matched against the dotted call name, e.g. `requests.get`):
  - a name segment containing `api` (`gh_api`, `client.api_call`, `glab_api`)
  - `urlopen`, `requests|httpx|session|client|http .get/.post/.put/.patch/.delete/.request`
  - a last segment `get_*`, `fetch_*`, `list_*`, `search_*`, `query_*`, `download_*`
  - `subprocess.run/check_output/check_call/Popen` whose source mentions api, curl, wget or http
  - every `--api-name REGEX` you add (a project add-on supplies its own wrapper names)
  - a function in the same file whose body makes one of the calls above (not counting the
    get_/fetch_/list_ prefixes, which are too common to mark a wrapper)
  Pagination `while` loops are not flagged. A call that only uses names from outside the loop
  is not flagged as per-item.

Severity: high = per-item loops and fan-outs of more than 3 calls; medium = repeated calls and
missing fields filters; low = fan-outs of 2-3 calls.

Output: one finding per line `severity<TAB>file:line<TAB>pattern<TAB>suggestion`; --json gives
a JSON array. --selftest audits a built-in sample with known waste and fails if any is missed.

Exit codes: 0 no high findings; 1 one or more high findings (or selftest failure); 2 usage error.

Examples:
  python3 api_audit.py scripts/store/*.py
  python3 api_audit.py my_sync.py --api-name '^asc_' --api-name 'play_publisher' --json
  python3 api_audit.py notes/session.log --severity high
  python3 api_audit.py --selftest
"""

import argparse
import ast
import json
import re
import sys
from collections import defaultdict
from pathlib import Path

SEV_RANK = {"low": 0, "medium": 1, "high": 2}

_DEFAULT_NAME_PATTERNS = [
    r"(^|\.)[A-Za-z_]*api[A-Za-z_]*$",             # gh_api, api_call, glab_api, client.api
    r"(^|\.)urlopen$",
    r"(^|\.)(requests|httpx|session|client|http)\.(get|post|put|patch|delete|request)$",
    r"(^|\.)(get|fetch|list|search|query|download)_[A-Za-z0-9_]+$",
]
_SUBPROCESS_RE = re.compile(r"(^|\.)subprocess\.(run|check_output|check_call|Popen)$|^(check_output|check_call|Popen)$")
_SUBPROCESS_API_HINT = re.compile(r"\bapi\b|curl|wget|https?:|\bgh\b|\bglab\b", re.IGNORECASE)

# Jira/Confluence tools and payload keys that return a full object unless filtered.
_ATLASSIAN_TOOLS = {"getJiraIssue", "searchJiraIssuesUsingJql", "getConfluenceContent",
                    "getConfluencePage", "searchConfluence", "searchConfluenceUsingCql"}
_ATLASSIAN_KEYS = {"issueIdOrKey", "jql", "pageId", "cql"}
_FILTER_KEYS = {"fields", "responseFields", "responseContentFormat", "expand"}


def dotted_name(func):
    if isinstance(func, ast.Name):
        return func.id
    if isinstance(func, ast.Attribute):
        inner = dotted_name(func.value)
        return f"{inner}.{func.attr}" if inner else func.attr
    return ""


def bound_names(target):
    return {n.id for n in ast.walk(target) if isinstance(n, ast.Name)}


def used_names(call):
    nodes = list(call.args) + [k.value for k in call.keywords]
    return {n.id for a in nodes for n in ast.walk(a) if isinstance(n, ast.Name)}


class Finder(ast.NodeVisitor):
    def __init__(self, path, name_res, strong_res):
        self.path = path
        self.name_res = name_res
        self.strong_res = strong_res
        self.findings = []
        self._loops = []                       # stack of sets of loop-bound names
        self._exact = defaultdict(list)        # exact call source -> lines
        self._outside_loop = defaultdict(list) # call name -> lines (outside any loop)
        self.wrappers = set()                  # same-file functions that make an API call

    def add(self, line, sev, pattern, suggestion):
        self.findings.append({"severity": sev, "location": f"{self.path}:{line}",
                              "pattern": pattern, "suggestion": suggestion})

    def is_api(self, node, strong=False):
        """strong=True: only signals sure enough to make the enclosing function a wrapper."""
        name = dotted_name(node.func)
        if not name:
            return False
        if _SUBPROCESS_RE.search(name):
            return bool(_SUBPROCESS_API_HINT.search(ast.unparse(node)))
        if name.rpartition(".")[2] in self.wrappers and (name.count(".") == 0 or name.startswith(("self.", "cls."))):
            return True
        return any(r.search(name) for r in (self.strong_res if strong else self.name_res))

    def find_wrappers(self, tree):
        """A function whose body makes an API call is itself an API call (to a fixed point)."""
        funcs = [n for n in ast.walk(tree) if isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef))]
        changed = True
        while changed:
            changed = False
            for fn in funcs:
                if fn.name not in self.wrappers and any(
                        isinstance(c, ast.Call) and self.is_api(c, strong=True) for c in ast.walk(fn)):
                    self.wrappers.add(fn.name)
                    changed = True

    # -- scopes: a function body is not a per-iteration call site --------------------------------
    def _new_scope(self, node):
        saved, self._loops = self._loops, []
        self.generic_visit(node)
        self._loops = saved

    visit_FunctionDef = visit_AsyncFunctionDef = visit_Lambda = _new_scope

    # -- loops ------------------------------------------------------------------------------------
    def visit_For(self, node):
        self.visit(node.iter)                  # the iterable is evaluated once, outside the loop
        self._loops.append(bound_names(node.target))
        for stmt in node.body + node.orelse:
            self.visit(stmt)
        self._loops.pop()

    visit_AsyncFor = visit_For

    def _comprehension(self, node):
        names = set()
        for gen in node.generators:
            names |= bound_names(gen.target)
        self._loops.append(names)
        self.generic_visit(node)
        self._loops.pop()

    visit_ListComp = visit_SetComp = visit_GeneratorExp = visit_DictComp = _comprehension

    # -- calls ------------------------------------------------------------------------------------
    def visit_Call(self, node):
        if self.is_api(node):
            name = dotted_name(node.func)
            loop_vars = set().union(*self._loops) if self._loops else set()
            hit = used_names(node) & loop_vars
            if hit:
                self.add(node.lineno, "high", "per-item-loop",
                         f"`{name}` runs once per `{', '.join(sorted(hit))}`: use a server-side filter "
                         "or one bulk fetch before the loop, then a local lookup (Pattern A)")
            elif not self._loops:
                self._outside_loop[name].append(node.lineno)
            self._exact[ast.unparse(node)].append(node.lineno)
        self._check_fields(node)
        self.generic_visit(node)

    def _check_fields(self, node):
        for arg in list(node.args) + [k.value for k in node.keywords]:
            payload = None
            if isinstance(arg, ast.Dict):
                try:
                    payload = {ast.literal_eval(k): None for k in arg.keys if k is not None}
                    for k, v in zip(arg.keys, arg.values):
                        if k is not None and isinstance(v, ast.Constant):
                            payload[ast.literal_eval(k)] = v.value
                except (ValueError, TypeError):
                    continue
            elif isinstance(arg, ast.Constant) and isinstance(arg.value, str) and arg.value.lstrip().startswith("{"):
                try:
                    payload = json.loads(arg.value)
                except json.JSONDecodeError:
                    continue
            if not isinstance(payload, dict):
                continue
            keys = {str(k) for k in payload}
            tools = {str(v) for v in payload.values() if isinstance(v, str)} & _ATLASSIAN_TOOLS
            src = ast.unparse(node)
            tools |= {t for t in _ATLASSIAN_TOOLS if t in src}
            if (tools or keys & _ATLASSIAN_KEYS) and not keys & _FILTER_KEYS:
                what = ", ".join(sorted(tools)) or ", ".join(sorted(keys & _ATLASSIAN_KEYS))
                self.add(node.lineno, "medium", "missing-fields",
                         f"payload for {what} has no fields filter: request only the fields used (Pattern C)")

    def finish(self):
        for src, lines in self._exact.items():
            if len(lines) > 1:
                short = src if len(src) <= 70 else src[:67] + "..."
                self.add(lines[0], "medium", "repeated-call",
                         f"`{short}` appears {len(lines)} times (lines {', '.join(map(str, lines))}): "
                         "keep the first result in an in-process dict (Pattern E)")
        for name, lines in self._outside_loop.items():
            lines = sorted(set(lines))
            run = [lines[0]] if lines else []
            for ln in lines[1:] + [None]:
                if ln is not None and ln - run[-1] <= 10:
                    run.append(ln)
                    continue
                if len(run) >= 2:
                    sev = "high" if len(run) > 3 else "low"
                    self.add(run[0], sev, "sequential-fanout",
                             f"`{name}` called {len(run)} times in lines {run[0]}-{run[-1]}: a bulk "
                             "endpoint, or a ThreadPoolExecutor(max_workers=4) when independent (Pattern D)")
                run = [ln] if ln is not None else []


# -- shell scripts and transcripts --------------------------------------------------------------
_CLI_API = r"\bgh api\b|\bglab api\b|\bcurl\b|\bwget\b|https?://|atlassian_mcp\.py call"
_FOR_LINE = re.compile(r"^\s*(for|foreach|while)\b|\bxargs\b")


def audit_text(text, path, extra):
    cli = re.compile("|".join([_CLI_API] + extra))
    findings, depth = [], 0
    for i, line in enumerate(text.splitlines(), 1):
        if _FOR_LINE.search(line):
            depth += 1
        if depth and cli.search(line):
            findings.append({"severity": "high", "location": f"{path}:{i}", "pattern": "per-item-loop",
                             "suggestion": "API call inside a shell loop: one filtered or bulk call, then filter locally"})
        if re.search(r"\bdone\b", line) and depth:
            depth -= 1
    return findings


def audit_source(text, path, extra):
    try:
        tree = ast.parse(text, filename=str(path))
    except SyntaxError:
        return audit_text(text, path, extra)
    strong = [re.compile(p) for p in _DEFAULT_NAME_PATTERNS[:3] + extra]   # not the get_/list_ prefixes
    finder = Finder(path, [re.compile(p) for p in _DEFAULT_NAME_PATTERNS + extra], strong)
    finder.find_wrappers(tree)
    finder.visit(tree)
    finder.finish()
    return finder.findings


# -- selftest: prove the guard fails on known waste before trusting a clean run ----------------
_SAMPLE = '''
import subprocess, requests
def get_item(i): pass
def run(ids, project):
    for it in ids:
        get_item(it)
    rows = [requests.get(f"https://x/{x}") for x in ids]
    for n in ids:
        subprocess.run(["gh", "api", f"repos/o/r/pulls/{n}"])
    for n in ids:
        get_item(project)
    get_item(1)
    get_item(1)
    call_tool({"tool": "getJiraIssue", "issueIdOrKey": "AB-1"})
    page = 1
    while page:
        page = fetch_page(page)
    for url in ids:
        pull(url)
def pull(u):
    import urllib.request
    return urllib.request.urlopen(u).read()
def render(parts):
    return [list_items(p) for p in parts] and None
def page(chunks):
    for c in chunks:
        render(c)
'''
_EXPECT = {("per-item-loop", 6), ("per-item-loop", 7), ("per-item-loop", 9), ("repeated-call", 12),
           ("missing-fields", 14), ("sequential-fanout", 12), ("per-item-loop", 19)}
_MUST_NOT = {("per-item-loop", 11), ("per-item-loop", 17), ("per-item-loop", 27)}


def selftest():
    got = {(f["pattern"], int(f["location"].rsplit(":", 1)[1]))
           for f in audit_source(_SAMPLE, "sample", [])}
    missed, false = _EXPECT - got, _MUST_NOT & got
    sh = audit_text('for n in $(seq 3); do\n  gh api "repos/o/r/pulls/$n"\ndone\ngh api user\n', "sample.sh", [])
    sh_ok = [int(f["location"].rsplit(":", 1)[1]) for f in sh] == [2]
    for m in sorted(missed):
        print(f"selftest: missed {m}", file=sys.stderr)
    for m in sorted(false):
        print(f"selftest: false positive {m}", file=sys.stderr)
    if not sh_ok:
        print(f"selftest: shell audit gave {sh}", file=sys.stderr)
    ok = not missed and not false and sh_ok
    print("selftest ok" if ok else "selftest FAILED", file=sys.stderr)
    return 0 if ok else 1


def main():
    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument("files", nargs="*", metavar="FILE", help="Python scripts, shell scripts or transcripts")
    p.add_argument("--api-name", action="append", default=[], metavar="REGEX",
                   help="extra regex for API wrapper names (repeatable)")
    p.add_argument("--severity", default="low", choices=list(SEV_RANK), help="minimum severity to report")
    p.add_argument("--json", action="store_true", help="JSON array on stdout")
    p.add_argument("--selftest", action="store_true", help="audit a built-in sample with known waste")
    a = p.parse_args()
    if a.selftest:
        return selftest()
    if not a.files:
        p.error("give at least one FILE (or --selftest)")
    floor, out = SEV_RANK[a.severity], []
    for f in a.files:
        try:
            text = Path(f).read_text(encoding="utf-8", errors="replace")
        except OSError as exc:
            print(f"error reading {f}: {exc}", file=sys.stderr)
            return 2
        out += [x for x in audit_source(text, f, a.api_name) if SEV_RANK[x["severity"]] >= floor]
    def loc(x):
        f, _, ln = x["location"].rpartition(":")
        return f, int(ln)
    out.sort(key=lambda x: (-SEV_RANK[x["severity"]], loc(x)))
    if a.json:
        print(json.dumps(out, indent=2))
    else:
        for x in out:
            print(f"{x['severity']}\t{x['location']}\t{x['pattern']}\t{x['suggestion']}")
        if not out:
            print("no findings", file=sys.stderr)
    return 1 if any(x["severity"] == "high" for x in out) else 0


if __name__ == "__main__":
    sys.exit(main())
