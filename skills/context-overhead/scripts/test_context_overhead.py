#!/usr/bin/env python3
"""Self-test of the context-overhead skill: installs a copy into a throwaway home and runs every script there.

Run: python3 test_context_overhead.py   (stdlib unittest; touches nothing outside a temp folder; --help for options)
Exit codes: 0 all pass, 1 a test failed. No --json: unittest output only.
"""
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

HERE = Path(__file__).resolve().parent
SCRIPTS = ("overhead_paths.py", "memory_guard.py", "memory_guard_replay.py", "overhead_check.py", "mcp_on_demand.py",
           "skills_on_demand.py", "guard_hook_antigravity.py", "overhead_hooks_install.py")
# The installed skill keeps scripts and examples together; the repo it is built from does not.
SCRIPT_DIRS = (HERE, HERE.parent / "skills")
EXAMPLE_DIRS = (HERE.parent / "examples", HERE.parents[1] / "skills" / "context-overhead" / "examples")


def write(path, data):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(data if isinstance(data, str) else json.dumps(data), encoding="utf-8")


def load(path):
    return json.loads(path.read_text(encoding="utf-8"))


class Skill(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.home = Path(tmp.name).resolve() / "home"
        self.kit = self.home / ".claude" / "skills" / "context-overhead"
        self.scripts = self.kit / "scripts"
        self.scripts.mkdir(parents=True)
        for name in SCRIPTS:
            shutil.copy2(next(d / name for d in SCRIPT_DIRS if (d / name).is_file()), self.scripts / name)
        shutil.copytree(next(d for d in EXAMPLE_DIRS if d.is_dir()), self.kit / "examples")
        self.work = self.home / "work" / "app"
        self.work.mkdir(parents=True)
        self.root = self.home / ".config" / "context-overhead"
        self.env = {k: v for k, v in os.environ.items() if k in ("PATH", "SYSTEMROOT", "PATHEXT", "TEMP", "TMP")}
        self.env.update(HOME=str(self.home), USERPROFILE=str(self.home), APPDATA=str(self.home / ".config"))

    def run_script(self, name, *args, stdin="", code=0, cwd=None, **env):
        out = subprocess.run([sys.executable, str(self.scripts / name), *args], input=stdin, capture_output=True, text=True,
                             cwd=str(cwd or self.work), env=dict(self.env, **env))
        self.assertEqual(out.returncode, code, out.stdout + out.stderr)
        return out.stdout

    def guard(self, event, **env):
        out = self.run_script("memory_guard.py", "check", "--format", "claude", stdin=json.dumps(dict(event, session_id="s1", cwd=str(self.work))), **env)
        return json.loads(out) if out.strip() else {}

    def test_install_is_idempotent_and_uninstall_keeps_other_hooks(self):
        settings = self.home / ".claude" / "settings.json"
        before = {"model": "x", "hooks": {"PreToolUse": [{"matcher": "Bash", "hooks": [{"type": "command", "command": "mine.sh"}]}]}}
        write(settings, before)
        (self.home / ".gemini").mkdir()
        self.run_script("overhead_hooks_install.py", code=1)
        self.assertEqual(load(settings), before)
        self.run_script("overhead_hooks_install.py", "--write")
        self.run_script("overhead_hooks_install.py")
        self.assertEqual(len(load(settings)["hooks"]["PreToolUse"]), 2)
        self.assertIn("context-overhead", load(self.home / ".gemini" / "config" / "hooks.json"))
        self.assertTrue(list(settings.parent.glob("settings.json.bak-context-overhead-*")))
        for cmd in ("lint", "test"):
            self.run_script("memory_guard.py", cmd)
        rules = self.root / "guard" / "rules.json"
        write(rules, dict(load(rules), mine=1))
        self.run_script("overhead_hooks_install.py", "--write")
        self.assertEqual(load(rules)["mine"], 1)
        self.run_script("overhead_hooks_install.py", "--uninstall", "--write")
        self.assertEqual(load(settings), before)
        self.assertEqual(load(self.home / ".gemini" / "config" / "hooks.json"), {})
        self.assertTrue(rules.is_file())

    def test_guard_advises_enforces_and_fires_once(self):
        self.run_script("overhead_hooks_install.py", "--write")
        push = {"hook_event_name": "PreToolUse", "tool_name": "Bash", "tool_input": {"command": "git push --force"}}
        self.assertIn("WOULD ASK", self.guard(push)["hookSpecificOutput"]["additionalContext"])
        self.assertEqual(self.guard(push, MEMORY_GUARD_MODE="enforce")["hookSpecificOutput"]["permissionDecision"], "ask")
        self.assertEqual(self.guard({"hook_event_name": "PreToolUse", "tool_name": "Bash", "tool_input": {"command": "ls"}}), {})
        notes = {"hook_event_name": "UserPromptSubmit", "prompt": "write the release notes"}
        self.assertIn("release-notes", self.guard(notes)["hookSpecificOutput"]["additionalContext"])
        self.assertEqual(self.guard(notes), {})
        self.run_script("memory_guard.py", "reset", stdin=json.dumps({"session_id": "s1"}))
        self.assertTrue(self.guard(notes))

    def test_prompt_rules_skip_attached_blocks(self):
        self.run_script("overhead_hooks_install.py", "--write")

        def fires(prompt):
            return bool(self.guard({"hook_event_name": "UserPromptSubmit", "prompt": prompt}))
        for tag in ("system-reminder", "browser_instruction", "ide_opened_file", "ide_selection", "task-notification",
                    'agent-message from="a1"', 'cross-session-message from="s2"'):
            self.assertFalse(fires(f"<{tag}>\nwrite the release notes\n</{tag.split()[0]}>\nfix the login bug"), tag)
        self.assertTrue(fires("<ide_opened_file>a.md</ide_opened_file>\nwrite the release notes\n<system-reminder>x</system-reminder>"))
        self.run_script("memory_guard.py", "reset", stdin=json.dumps({"session_id": "s1"}))
        self.assertTrue(fires('see below\n<pasted_content id="1">write the release notes</pasted_content>'))

    def test_broken_rules_warn_and_never_block(self):
        write(self.root / "guard" / "rules.json", "{broken")
        self.assertIn("rules not applied", self.guard({"hook_event_name": "UserPromptSubmit", "prompt": "hi"})["systemMessage"])
        self.run_script("memory_guard.py", "lint", code=2)
        slow = {"id": "slow", "when": {"command": "(?s)(?=.*mp4).*ffmpeg"}, "rule": "x", "examples": {
            "violate": [{"tool": "bash", "args": {"command": "ffmpeg a.mp4"}}], "clean": [{"tool": "bash", "args": {"command": "ls"}}]}}
        write(self.root / "guard" / "rules.json", {"rules": [slow]})
        self.assertIn("slow regex", self.run_script("memory_guard.py", "lint", code=1))
        slow["when"]["command"] = "(?s)^(?=.*mp4).*ffmpeg"
        write(self.root / "guard" / "rules.json", {"rules": [slow]})
        self.run_script("memory_guard.py", "lint")

    def test_root_and_settings_order(self):
        def got(key, **env):
            return load_text(self.run_script("overhead_paths.py", "--json", **env))[key]
        load_text = json.loads
        self.assertEqual(got("root"), str(self.root))
        write(self.root / "config.env", "CONTEXT_OVERHEAD_ROOT=~/notes\nCONTEXT_OVERHEAD_WORKSPACES=~/work\n")
        self.assertEqual(got("root"), str(self.home / "notes"))
        self.assertEqual(got("workspaces"), str(self.home / "work"))
        write(self.home / "notes" / "guard" / "config.env", "CONTEXT_OVERHEAD_WORKSPACES=../code\n")
        self.assertEqual(got("workspaces"), str(self.home / "code"))
        self.assertEqual(got("root", CONTEXT_OVERHEAD_ROOT=str(self.work)), str(self.work))
        repo = self.home / "repo"
        write(repo / "guard" / "rules.json", {"rules": [{"id": "r", "kind": "prompt", "when": {"prompt": "hi"}, "rule": "See {root}/a.md"}]})
        shutil.copytree(self.kit, repo / "tools" / "context-overhead")
        self.scripts = repo / "tools" / "context-overhead" / "scripts"
        self.assertEqual(got("root"), str(repo))
        self.assertIn("See ~/repo/a.md", self.guard({"hook_event_name": "UserPromptSubmit", "prompt": "hi"})["hookSpecificOutput"]["additionalContext"])

    def test_antigravity_start_and_prompt(self):
        self.run_script("overhead_hooks_install.py", "--write")

        def hook(mode, **payload):
            body = json.dumps(dict({"conversationId": "c1", "workspacePaths": [str(self.work)]}, **payload))
            return self.run_script("guard_hook_antigravity.py", mode, stdin=body)
        self.assertIn("git-force-push", hook("start"))
        text = hook("prompt", lastUserInput="write the release notes")
        self.assertIn("release-notes", text)
        self.assertNotIn("git-force-push", text)
        self.assertEqual(hook("prompt", lastUserInput="write the release notes").strip(), "{}")
        self.assertEqual(hook("start", conversationId="c2", rootConversationId="c1").strip(), "{}")

    def test_overhead_counts_files_and_first_request(self):
        self.run_script("overhead_hooks_install.py", "--write")
        write(self.home / ".claude" / "CLAUDE.md", "x" * 400 + "\n" + "@more.md\n")
        write(self.home / ".claude" / "more.md", "y" * 8000)
        self.assertTrue(json.loads(self.run_script("overhead_check.py", "--json", OVERHEAD_STATE=str(self.home / "s.json")))["total"] > 2000)
        write(self.home / ".claude" / "more.md", "y" * 80000)
        self.assertIn("over budget", self.run_script("overhead_check.py", code=1))
        usage = {"input_tokens": 10, "cache_read_input_tokens": 30000, "cache_creation_input_tokens": 20000}
        write(self.home / ".claude" / "projects" / re.sub(r"[^A-Za-z0-9]", "-", str(self.work)) / "a.jsonl", json.dumps(
            {"type": "assistant", "entrypoint": "cli", "timestamp": "2026-01-02T03:04:05.678Z", "message": {"model": "m", "usage": usage}}) + "\n")
        self.assertIn("50,010", self.run_script("overhead_check.py", "--measured", code=1))

    def test_mcp_servers_off_on_and_back(self):
        other = str(self.home / "other")
        write(self.home / ".claude.json", {"mcpServers": {"db": {}}, "projects": {str(self.work): {}, other: {}}, "keep": 1})

        def off(ws):
            return load(self.home / ".claude.json")["projects"][ws].get("disabledMcpServers", [])
        self.run_script("mcp_on_demand.py", code=1)
        self.run_script("mcp_on_demand.py", "--apply")
        self.assertEqual((off(str(self.work)), off(other)), (["db"], []))
        sub = self.work / "src"
        sub.mkdir()
        self.run_script("mcp_on_demand.py", "--on", "db", cwd=sub)
        self.assertEqual(off(str(self.work)), [])
        self.run_script("mcp_on_demand.py", "--off", "db", cwd=sub)
        self.run_script("mcp_on_demand.py", "--once", "db", "--", sys.executable, "-c", "pass")
        self.assertEqual(off(str(self.work)), ["db"])
        self.assertEqual(load(self.home / ".claude.json")["keep"], 1)
        self.run_script("mcp_on_demand.py", "--on", "nope", code=2)

    def test_skills_hidden_but_routed(self):
        write(self.home / ".claude" / "skills" / "make-pdf" / "SKILL.md", "---\nname: make-pdf\ndescription: Build a PDF | any size\n---\n")
        self.run_script("skills_on_demand.py", code=2)
        self.run_script("skills_on_demand.py", "--init")
        self.assertIn("Build a PDF / any size | `make-pdf`", (self.root / "skills" / "skill-routes.md").read_text(encoding="utf-8"))
        self.run_script("skills_on_demand.py", code=1)
        self.run_script("skills_on_demand.py", "--apply")
        self.run_script("skills_on_demand.py")
        self.assertEqual(load(self.work / ".claude" / "settings.local.json")["skillOverrides"]["make-pdf"], "user-invocable-only")
        self.assertIn("make-pdf", self.run_script("skills_on_demand.py", "--path", "make-pdf"))
        write(self.root / "skills" / "skill-routes.md", "# Skill routes\n")
        self.assertIn("no rule or route names: make-pdf", self.run_script("skills_on_demand.py", code=1))


if __name__ == "__main__":
    sys.exit(0 if unittest.main(exit=False).result.wasSuccessful() else 1)
