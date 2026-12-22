#!/usr/bin/env python3
"""Where the context-overhead scripts find their files. Imported by the others; run it to print what it resolved.

Root, the folder that holds guard/ and skills/ config, first match wins:
  1. CONTEXT_OVERHEAD_ROOT in the environment
  2. the nearest folder above these scripts that has guard/rules.json (a copy kept inside a repo uses that repo)
  3. CONTEXT_OVERHEAD_ROOT in the user config file
  4. the user config folder itself
Any other setting: the environment, then <root>/guard/config.env, then the user config file, then the default.
User config file: ~/.config/context-overhead/config.env ($XDG_CONFIG_HOME, or %APPDATA% on Windows), KEY=value lines.
A path in a config file may start with ~ or be relative to the folder that holds guard/ (or to the user config folder).

Settings:
  CONTEXT_OVERHEAD_WORKSPACES  folder that holds your projects (default: the current folder)
  MEMORY_GUARD_RULES           default <root>/guard/rules.json
  OVERHEAD_CONFIG              default <root>/guard/always-loaded.json
  SKILLS_CONFIG, SKILLS_ROUTES default <root>/skills/skill-overrides.json, <root>/skills/skill-routes.md
  MEMORY_GUARD_STATE           default ~/.cache/memory-guard
  MEMORY_GUARD_MODE            advise (default) or enforce

Usage: overhead_paths.py [--json]
Exit codes: 0 ok.
"""
import argparse
import json
import os
import sys
from pathlib import Path

HERE = Path(__file__).resolve().parent
NAME = "context-overhead"


def user_dir():
    base = os.environ.get("APPDATA") if os.name == "nt" else os.environ.get("XDG_CONFIG_HOME")
    return Path(base or Path.home() / ".config") / NAME


def read_env(path):
    out = {}
    try:
        lines = path.read_text(encoding="utf-8").splitlines()
    except OSError:
        return out
    for raw in lines:
        key, sep, val = raw.strip().partition("=")
        val = val.strip().strip("'\"")
        if sep and val and not key.startswith("#"):
            out[key.replace("export ", "").strip()] = val
    return out


def absolute(val, base):
    return Path(os.path.normpath(Path(base) / Path(val).expanduser()))


def repo_above(start):
    """The nearest parent folder with guard/rules.json, looking no higher than the home folder."""
    for folder in start.parents:
        if (folder / "guard" / "rules.json").is_file():
            return folder
        if folder == Path.home():
            break
    return None


def find_root():
    if os.environ.get("CONTEXT_OVERHEAD_ROOT"):
        return absolute(os.environ["CONTEXT_OVERHEAD_ROOT"], Path.cwd())
    val = read_env(user_dir() / "config.env").get("CONTEXT_OVERHEAD_ROOT")
    return repo_above(HERE) or (absolute(val, user_dir()) if val else user_dir())


ROOT = find_root()


def setting(key, default=None):
    """(value, folder a relative path starts from)."""
    if os.environ.get(key):
        return os.environ[key], Path.cwd()
    for folder, path in ((ROOT, ROOT / "guard" / "config.env"), (user_dir(), user_dir() / "config.env")):
        val = read_env(path).get(key)
        if val:
            return val, folder
    return default, ROOT


def path_setting(key, default):
    val, base = setting(key, str(default))
    return absolute(val, base)


def workspaces():
    """The configured projects folder, or None when nothing names one."""
    val, base = setting("CONTEXT_OVERHEAD_WORKSPACES")
    return absolute(val, base) if val else None


def rules_file():
    return path_setting("MEMORY_GUARD_RULES", ROOT / "guard" / "rules.json")


def budget_file():
    return path_setting("OVERHEAD_CONFIG", ROOT / "guard" / "always-loaded.json")


def skills_file():
    return path_setting("SKILLS_CONFIG", ROOT / "skills" / "skill-overrides.json")


def routes_file():
    return path_setting("SKILLS_ROUTES", ROOT / "skills" / "skill-routes.md")


def state_dir():
    return path_setting("MEMORY_GUARD_STATE", Path.home() / ".cache" / "memory-guard")


def claude_home():
    return Path(os.environ.get("CLAUDE_CONFIG_DIR") or Path.home() / ".claude")


def tilde(path):
    home, path = str(Path.home()), str(path)
    return "~" + path[len(home):] if path == home or path.startswith(home + os.sep) else path


def main():
    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument("--json", action="store_true")
    a = p.parse_args()
    rows = {"root": ROOT, "workspaces": workspaces() or Path.cwd(), "rules": rules_file(), "budgets": budget_file(),
            "skills": skills_file(), "routes": routes_file(), "state": state_dir(), "user_config": user_dir() / "config.env"}
    if a.json:
        print(json.dumps({k: str(v) for k, v in rows.items()}, indent=1))
    else:
        for k, v in rows.items():
            print("%-12s %s%s" % (k, tilde(v), "" if v.exists() else "  (not there)"))
    return 0


if __name__ == "__main__":
    sys.exit(main())
