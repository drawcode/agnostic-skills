#!/usr/bin/env python3
"""Keep MCP servers off by default in Claude Code for every workspace under a root; turn one on for a task.

  mcp_on_demand.py                    # check: which servers are on, per workspace; exit 1 when any is
  mcp_on_demand.py --apply            # turn every configured server off in every workspace under --root
  mcp_on_demand.py --on NAME ...      # turn servers on for the workspace holding the current folder (--workspace DIR)
  mcp_on_demand.py --off NAME ...     # and off again when the task is done
  mcp_on_demand.py --once NAME ... -- claude -p "..."   # on for one headless command, then back
  mcp_on_demand.py --json             # names and on/off only, never values

A change reaches NEW sessions; in a running one use /mcp. Servers stay configured: this only edits
projects[<workspace>].disabledMcpServers in ~/.claude.json, the same list /mcp > disable writes. Projects outside --root
are never touched. claude.ai connectors are not covered (they are managed in the app).
The file is re-read right before each atomic write because running sessions write it too; one backup is kept beside
it as .claude.json.bak-mcp-on-demand (mode 600; it can hold secrets, never copy it into a repo).

Config: --root / MCP_ON_DEMAND_ROOT (default: CONTEXT_OVERHEAD_WORKSPACES from overhead_paths.py, else the current folder;
--on, --off and --once then look at every known workspace), CLAUDE_JSON (default ~/.claude.json).
Exit codes: 0 ok, 1 something is on (check), 2 bad input.
"""
import argparse
import json
import os
import shutil
import subprocess
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import overhead_paths as paths  # noqa: E402

CLAUDE = Path(os.environ.get("CLAUDE_JSON") or Path.home() / ".claude.json")


def load(path):
    return json.loads(path.read_text(encoding="utf-8")) if path.is_file() else {}


def under(child, root):
    return root is None or child == root or child.startswith(root.rstrip(os.sep) + os.sep)


def names_for(data, ws):
    names = set(data.get("mcpServers", {})) | set(data.get("projects", {}).get(ws, {}).get("mcpServers", {}))
    return sorted(names | set(load(Path(ws) / ".mcp.json").get("mcpServers", {})))


def workspaces(data, root):
    return sorted(w for w in data.get("projects", {}) if under(w, root))


def state(data, root):
    out = {}
    for ws in workspaces(data, root):
        off = set(data["projects"][ws].get("disabledMcpServers") or [])
        out[ws] = {n: n not in off for n in names_for(data, ws)}
    return out


def switch(targets, names, on):
    """names None = every configured server. Returns the workspaces changed."""
    data, changed = load(CLAUDE), []
    for ws in targets:
        proj = data.get("projects", {}).get(ws)
        if proj is None:
            continue
        off = list(proj.get("disabledMcpServers") or [])
        new = [n for n in off if not (on and (names is None or n in names))]
        if not on:
            new += [n for n in names_for(data, ws) if (names is None or n in names) and n not in new]
        if new != off:
            proj["disabledMcpServers"] = new
            changed.append(ws)
    if changed:
        real = CLAUDE.resolve()
        bak = real.with_name(real.name + ".bak-mcp-on-demand")
        shutil.copy2(real, bak)
        os.chmod(bak, 0o600)
        tmp = real.with_name(real.name + ".tmp-mcp-on-demand")
        fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        with os.fdopen(fd, "w", encoding="utf-8", newline="\n") as f:
            json.dump(data, f, indent=2, ensure_ascii=False)
        os.chmod(tmp, real.stat().st_mode & 0o777)
        os.replace(tmp, real)
    return changed


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    g = ap.add_mutually_exclusive_group()
    g.add_argument("--apply", action="store_true")
    for flag in ("--on", "--off", "--once"):
        g.add_argument(flag, nargs="+", metavar="NAME")
    ap.add_argument("--root", default=os.environ.get("MCP_ON_DEMAND_ROOT") or paths.workspaces())
    ap.add_argument("--workspace", default=os.getcwd())
    ap.add_argument("--json", action="store_true")
    argv, cmd = sys.argv[1:], []
    if "--" in argv:
        k = argv.index("--")
        argv, cmd = argv[:k], argv[k + 1:]
    a = ap.parse_args(argv)
    named = a.on or a.off or a.once
    root = str(Path(a.root).expanduser().resolve()) if a.root else None if named else os.getcwd()
    data = load(CLAUDE)
    if named:
        here = str(Path(a.workspace).expanduser().resolve())
        owners = [w for w in workspaces(data, root) if under(here, w)]
        if not owners:
            print("no known workspace%s holds %s" % (" under " + root if root else "", here), file=sys.stderr)
            return 2
        ws = max(owners, key=len)
        unknown = [n for n in named if n not in names_for(data, ws)]
        if unknown:
            print("unknown server: %s (known: %s)" % (", ".join(unknown), ", ".join(names_for(data, ws))), file=sys.stderr)
            return 2
        if a.once:
            if not cmd:
                ap.error("--once needs a command after --")
            lift = [n for n in a.once if not state(data, root)[ws][n]]
            switch([ws], lift, True)
            try:
                return subprocess.run(cmd, cwd=ws, stdin=subprocess.DEVNULL).returncode
            finally:
                switch([ws], lift, False)
        switch([ws], a.on or a.off, bool(a.on))
        print("%s: %s %s (new sessions; /mcp in a running one)" % (ws, ", ".join(named), "on" if a.on else "off"))
        return 0
    if a.apply:
        print("changed %d workspace(s)" % len(switch(workspaces(data, root), None, False)), file=sys.stderr)
        data = load(CLAUDE)
    st = state(data, root)
    if a.json:
        print(json.dumps(st, indent=1))
    else:
        for ws, servers in st.items():
            up = [n for n, v in servers.items() if v]
            if up:
                print("%s: on: %s" % (ws, ", ".join(up)))
        if not any(v for s in st.values() for v in s.values()):
            print("all MCP servers off in %d workspace(s)" % len(st))
    return 1 if any(v for s in st.values() for v in s.values()) else 0


if __name__ == "__main__":
    sys.exit(main())
