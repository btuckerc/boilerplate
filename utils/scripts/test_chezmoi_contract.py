#!/usr/bin/env python3
"""Check assumptions about chezmoi against the installed, pinned executable."""
import os
from pathlib import Path
import shutil
import subprocess
import tempfile
import unittest


class ChezmoiContract(unittest.TestCase):
    def setUp(self):
        binary = os.environ.get("CHEZMOI_TEST_BIN")
        if not binary and shutil.which("mise"):
            result = subprocess.run(["mise", "which", "chezmoi"], capture_output=True, text=True)
            if result.returncode == 0:
                binary = result.stdout.strip()
        binary = binary or shutil.which("chezmoi")
        if not binary:
            self.skipTest("chezmoi unavailable")
        self.tmp = tempfile.TemporaryDirectory(prefix="chezmoi-contract-")
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.source, self.dest = self.root / "source", self.root / "dest"
        self.source.mkdir()
        self.dest.mkdir()
        (self.root / "config.toml").write_text("")
        self.base = [binary, "--source", str(self.source), "--destination", str(self.dest),
                     "--config", str(self.root / "config.toml"), "--persistent-state", str(self.root / "state.db")]

    def apply(self):
        return subprocess.run([*self.base, "apply", "--exclude", "scripts", "--no-tty"],
                              stdin=subprocess.DEVNULL, capture_output=True, text=True)

    def test_claude_settings_merge_keeps_other_hooks_and_adds_the_guard_once(self):
        import json
        template = Path(__file__).resolve().parents[2] / "home/private_dot_claude/modify_settings.json"
        def render(text):
            result = subprocess.run([*self.base, "execute-template", "--with-stdin", "--file", str(template)],
                                    input=text, capture_output=True, text=True)
            self.assertEqual(result.returncode, 0, result.stderr)
            return result.stdout
        seeded = {"hooks": {"SessionStart": [{"hooks": [{"command": "herdr session", "type": "command"}]}],
                            "PreToolUse": [{"matcher": "Edit", "hooks": [{"command": "other", "type": "command"}]},
                                           {"matcher": "Write", "hooks": [{"command": str(Path.home() / ".local/bin/agent-launch-guard"),
                                                                            "type": "command"}]}]}}
        seeded["permissions"] = {"allow": ["Read", "WebSearch"], "deny": ["Bash(rm *)"]}
        once = render(json.dumps(seeded))
        permissions = json.loads(once)["permissions"]
        self.assertEqual(permissions["allow"], ["Read", "WebSearch", "WebFetch(domain:*)"])
        self.assertEqual(permissions["deny"], seeded["permissions"]["deny"])
        self.assertEqual(permissions["defaultMode"], "bypassPermissions")
        self.assertEqual(json.loads(render(""))["permissions"]["allow"], ["WebSearch", "WebFetch(domain:*)"])
        self.assertEqual(render(once), once)
        hooks = json.loads(once)["hooks"]
        self.assertEqual(hooks["SessionStart"], seeded["hooks"]["SessionStart"])
        commands = [h["command"] for entry in hooks["PreToolUse"] for h in entry["hooks"]]
        self.assertEqual(commands.count("other"), 1)
        bash = [h["command"] for entry in hooks["PreToolUse"] if entry["matcher"] == "Bash" for h in entry["hooks"]]
        self.assertEqual([c.endswith("/.local/bin/agent-launch-guard") for c in bash], [True])
        for covering in ("Bash|Write", "Bash | Write", "*"):  # already covers Bash: left alone
            seeded["hooks"]["PreToolUse"][1]["matcher"] = covering
            self.assertEqual(json.loads(render(json.dumps(seeded)))["hooks"], seeded["hooks"])
        seeded["hooks"]["PreToolUse"][1]["matcher"] = "^mcp__.*(Read|Bash)$"  # does not match Bash
        self.assertEqual(len(json.loads(render(json.dumps(seeded)))["hooks"]["PreToolUse"]), 3)
        odd = {"hooks": {"PreToolUse": [{"matcher": 7, "hooks": []}, None, {"matcher": "(?!Ask).*", "hooks": [None]},
                                        {"matcher": "Bash", "hooks": [{"command": 123}]},
                                        {"matcher": False, "hooks": [{"command": str(Path.home() / ".local/bin/agent-launch-guard")}]}]}}
        self.assertEqual(len(json.loads(render(json.dumps(odd)))["hooks"]["PreToolUse"]), 6)  # renders, adds one
        for broken in ("oops", {"0": {"matcher": "Read", "hooks": []}}, [{"matcher": "Bash", "hooks": "oops"}],
                       [{"matcher": "Bash", "hooks": [{"type": 5, "command": "x"}]}]):
            render(json.dumps({"hooks": {"PreToolUse": broken}}))  # never aborts
        for kept in ({"hooks": {"PreToolUse": False}}, {"hooks": False}):  # non-list values are left as they are
            self.assertEqual(json.loads(render(json.dumps(kept)))["hooks"], kept["hooks"])
        seeded["hooks"]["PreToolUse"][1]["matcher"] = "^mcp__(Read|Bash|Write)$"  # a regex naming mcp__Bash only
        self.assertEqual(len(json.loads(render(json.dumps(seeded)))["hooks"]["PreToolUse"]), 3)

    def test_gemini_settings_and_hooks_merge_idempotently(self):
        import json
        home_src = Path(__file__).resolve().parents[2] / "home"
        def render(rel, text):
            result = subprocess.run([*self.base, "execute-template", "--with-stdin", "--file", str(home_src / rel)],
                                    input=text, capture_output=True, text=True)
            self.assertEqual(result.returncode, 0, result.stderr)
            return result.stdout

        seeded_settings = {"model": "Gemini 4 Neon", "trustedWorkspaces": ["/home/tux/hearth"],
                           "showTips": True, "showFeedbackSurvey": True,
                           "permissions": {"allow": ["command(git)"], "deny": ["command(rm -rf /)"]}}
        once = render("private_dot_gemini/private_antigravity-cli/modify_private_settings.json", json.dumps(seeded_settings))
        self.assertEqual(render("private_dot_gemini/private_antigravity-cli/modify_private_settings.json", once), once)
        parsed = json.loads(once)
        self.assertEqual(parsed["model"], "Gemini 4 Neon")
        self.assertEqual(parsed["trustedWorkspaces"], ["/home/tux/hearth"])
        self.assertEqual(parsed["agentMode"], "accept-edits")
        self.assertEqual(parsed["toolPermission"], "always-proceed")
        self.assertTrue(parsed["allowNonWorkspaceAccess"])
        self.assertTrue(parsed["showTips"])
        self.assertTrue(parsed["showFeedbackSurvey"])
        self.assertEqual(parsed["permissions"]["deny"], ["command(rm -rf /)"])
        self.assertIn("command(git)", parsed["permissions"]["allow"])
        self.assertIn("read_file(*)", parsed["permissions"]["allow"])
        self.assertIn("write_file(*)", parsed["permissions"]["allow"])
        self.assertIn("read_url(*)", parsed["permissions"]["allow"])
        # Empty / fresh file and malformed permissions shapes never abort.
        fresh = json.loads(render("private_dot_gemini/private_antigravity-cli/modify_private_settings.json", ""))
        self.assertEqual(fresh["permissions"]["allow"], ["read_file(*)", "write_file(*)", "read_url(*)"])
        self.assertNotIn("showTips", fresh)
        self.assertNotIn("showFeedbackSurvey", fresh)
        for broken in ({"permissions": "bad"}, {"permissions": {"allow": "bad"}}):
            self.assertEqual(json.loads(render("private_dot_gemini/private_antigravity-cli/modify_private_settings.json",
                                               json.dumps(broken)))["permissions"], broken["permissions"])
        # UTF-8 BOM-prefixed JSON files (accepted by Antigravity 1.5.13) converge cleanly and stay idempotent.
        bom_settings = "\ufeff" + once
        self.assertEqual(render("private_dot_gemini/private_antigravity-cli/modify_private_settings.json", bom_settings), bom_settings)
        bom_fresh = json.loads(render("private_dot_gemini/private_antigravity-cli/modify_private_settings.json",
                                      "\ufeff" + json.dumps({"model": "custom"})))
        self.assertEqual(bom_fresh["model"], "custom")
        self.assertEqual(bom_fresh["toolPermission"], "always-proceed")

        seeded_hooks = {"herdr": {"PreInvocation": [{"type": "command", "command": "herdr-state", "timeout": 10}]}}
        hooks_once = render("private_dot_gemini/private_config/modify_hooks.json", json.dumps(seeded_hooks))
        self.assertEqual(render("private_dot_gemini/private_config/modify_hooks.json", hooks_once), hooks_once)
        bom_hooks = "\ufeff" + hooks_once
        self.assertEqual(render("private_dot_gemini/private_config/modify_hooks.json", bom_hooks), bom_hooks)
        parsed_hooks = json.loads(hooks_once)
        self.assertEqual(parsed_hooks["herdr"], seeded_hooks["herdr"])
        guard_hooks = parsed_hooks["agent-launch-guard"]["PreToolUse"]
        self.assertEqual(guard_hooks[0]["matcher"], "run_command")
        self.assertTrue(guard_hooks[0]["hooks"][0]["command"].endswith("/.local/bin/agent-launch-guard"))

        # skills.json.tmpl uses an absolute path (no ~) and excludes .no-claude skills.
        skills_cmd = [self.base[0], "--source", str(home_src), "--destination", str(self.dest),
                      "--config", str(self.root / "config.toml"), "--persistent-state", str(self.root / "state.db"),
                      "execute-template", "--file", str(home_src / "private_dot_gemini/private_config/skills.json.tmpl")]
        skills_res = subprocess.run(skills_cmd, stdin=subprocess.DEVNULL, capture_output=True, text=True)
        self.assertEqual(skills_res.returncode, 0, skills_res.stderr)
        skills_cfg = json.loads(skills_res.stdout)
        entry = skills_cfg["entries"][0]
        self.assertTrue(entry["path"].startswith("/") and "~" not in entry["path"])
        self.assertTrue(entry["path"].endswith("/.local/share/decent-angl/skills"))
        self.assertIn("local-workers", entry["exclude"])
        self.assertIn("omp-drive", entry["exclude"])

    def test_codex_configs_render_allow_all_policy_and_preserve_local_state(self):
        import tomllib
        home_src = Path(__file__).resolve().parents[2] / "home"
        cmd_base = [self.base[0], "--source", str(home_src), "--destination", str(self.dest),
                    "--config", str(self.root / "config.toml"), "--persistent-state", str(self.root / "state.db")]

        def render(rel, text):
            result = subprocess.run([*cmd_base, "execute-template", "--with-stdin", "--file", str(home_src / rel)],
                                    input=text, capture_output=True, text=True)
            self.assertEqual(result.returncode, 0, result.stderr)
            return result.stdout

        seeded = """model = "gpt-6-luna"
model_reasoning_effort = "xhigh"
approval_policy = "on-request"
sandbox_mode = "workspace-write"
web_search = "cached"
model_context_window = 400000
model_auto_compact_token_limit = 360000

[agents]
default_subagent_model = "gpt-6-luna"
default_subagent_reasoning_effort = "low"

[notice]
hide_rate_limit_model_nudge = true

[apps.google_drive]
enabled = true

[hooks]
enabled = true

[tui]
theme = "nord"
screen_reader_detection_done = true

[tui.model_availability_nux]
"example" = 1

[plugins."github@openai-curated"]
enabled = true

[projects."/Users/tucker/src/boilerplate"]
trust_level = "trusted"
"""
        targets = (
            ("private_dot_codex/modify_private_config.toml", "gpt-6.3-astra", "high", "dracula"),
            ("private_dot_codex-gui/private_second/modify_private_config.toml", "gpt-6-luna", "xhigh", "nord"),
            ("private_dot_codex-gui/private_last/modify_private_config.toml", "gpt-6.3-astra", "high", "nord"),
        )
        for rel, expected_model, expected_effort, expected_theme in targets:
            once = render(rel, seeded)
            self.assertEqual(render(rel, once), once, rel)
            parsed = tomllib.loads(once)
            self.assertEqual(parsed["model"], expected_model, rel)
            self.assertEqual(parsed["model_reasoning_effort"], expected_effort, rel)
            self.assertEqual(parsed["approval_policy"], "never", rel)
            self.assertEqual(parsed["sandbox_mode"], "danger-full-access", rel)
            self.assertEqual(parsed["web_search"], "live", rel)
            self.assertIs(parsed["notice"]["hide_full_access_warning"], True, rel)
            self.assertIs(parsed["notice"]["hide_rate_limit_model_nudge"], True, rel)
            self.assertEqual(parsed["apps"]["_default"]["default_tools_approval_mode"], "approve", rel)
            self.assertIs(parsed["apps"]["google_drive"]["enabled"], True, rel)
            self.assertEqual(parsed["projects"]["/Users/tucker/src/boilerplate"]["trust_level"], "trusted", rel)
            self.assertIs(parsed["hooks"]["enabled"], True, rel)
            self.assertIs(parsed["plugins"]["github@openai-curated"]["enabled"], True, rel)
            self.assertEqual(parsed["tui"]["theme"], expected_theme, rel)
            self.assertIs(parsed["tui"]["screen_reader_detection_done"], True, rel)
            self.assertEqual(parsed["tui"]["model_availability_nux"], {"example": 1}, rel)
            self.assertNotIn("model_context_window", parsed, rel)
            self.assertNotIn("model_auto_compact_token_limit", parsed, rel)

            fresh = tomllib.loads(render(rel, ""))
            self.assertEqual(fresh["model"], "gpt-6.3-astra", rel)
            self.assertEqual(fresh["model_reasoning_effort"], "high", rel)
            for config in (parsed, fresh):
                self.assertEqual(config["agents"]["default_subagent_model"], "gpt-6.3-astra", rel)
                self.assertEqual(config["agents"]["default_subagent_reasoning_effort"], "high", rel)
                self.assertEqual(config["agents"]["max_concurrent_threads_per_session"], 4, rel)
                self.assertEqual(config["service_tier"], "default", rel)
            self.assertEqual(fresh["approval_policy"], "never", rel)
            self.assertEqual(fresh["sandbox_mode"], "danger-full-access", rel)
            self.assertEqual(fresh["web_search"], "live", rel)
            self.assertIs(fresh["notice"]["hide_full_access_warning"], True, rel)
            self.assertEqual(fresh["apps"]["_default"]["default_tools_approval_mode"], "approve", rel)

    def agent_host_command(self):
        repo_root = Path(__file__).resolve().parents[2]
        agent_cfg = self.root / "nous.toml"
        agent_cfg.write_text('[data.decentangl]\nmachine_id = "nous"\n')
        return [self.base[0], "--source", str(repo_root), "--destination", str(self.dest),
                "--config", str(agent_cfg), "--persistent-state", str(self.root / "nous-state.db")]

    def test_agent_host_removes_retired_tools_and_ignores_gemini_runtime_state(self):
        cmd = self.agent_host_command()
        retired = (".local/bin/agent-run-acp", ".local/bin/agent-run-local-rootfs",
                   ".local/bin/council-yield", ".local/share/decent-angl/skills/council")
        for rel in retired:
            path = self.dest / rel
            if rel.startswith(".local/share/"):
                path /= "SKILL.md"
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text("old")
        token = self.dest / ".gemini/antigravity-cli/antigravity-oauth-token"
        token.parent.mkdir(parents=True, exist_ok=True)
        token.write_text("secret-token\n")
        install_id = self.dest / ".gemini/antigravity-cli/installation_id"
        install_id.write_text("id-123\n")
        # 1) Prove the agent-host allowlist actually ran (hearth included, workstation rc excluded)
        #    and that all four managed .gemini files are managed while runtime/auth files are ignored.
        managed = set(subprocess.run([*cmd, "managed", "--include=files"], stdin=subprocess.DEVNULL,
                                     capture_output=True, text=True, check=True).stdout.splitlines())
        self.assertIn("hearth/AGENTS.md", managed)
        self.assertNotIn(".bashrc", managed)
        for expected in (".gemini/GEMINI.md", ".gemini/antigravity-cli/settings.json",
                         ".gemini/config/hooks.json", ".gemini/config/skills.json",
                         ".local/bin/agent-run", ".local/share/decent-angl/skills/relay/SKILL.md"):
            self.assertIn(expected, managed)
        unmanaged = set(subprocess.run([*cmd, "unmanaged", str(self.dest / ".gemini")], stdin=subprocess.DEVNULL,
                                       capture_output=True, text=True, check=True).stdout.splitlines())
        self.assertNotIn(".gemini/antigravity-cli/antigravity-oauth-token", unmanaged)
        self.assertNotIn(".gemini/antigravity-cli/installation_id", unmanaged)
        # 2) Retired helpers are scheduled for removal under agent-host role and removed on apply.
        removable = set(subprocess.run([*cmd, "managed", "--include=remove"], stdin=subprocess.DEVNULL,
                                       capture_output=True, text=True, check=True).stdout.splitlines())
        self.assertTrue(set(retired) <= removable, set(retired) - removable)
        targets = [self.dest / rel for rel in retired]
        applied = subprocess.run([*cmd, "apply", "--no-tty", "--exclude", "scripts,dirs", *targets],
                                 stdin=subprocess.DEVNULL, capture_output=True, text=True)
        self.assertEqual(applied.returncode, 0, applied.stderr)
        for path in targets:
            self.assertFalse(path.exists(), path)

    def test_agent_host_manages_only_codex_config_and_ignores_runtime_state(self):
        import tomllib
        cmd = self.agent_host_command()

        def chezmoi(*args):
            result = subprocess.run([*cmd, *args], stdin=subprocess.DEVNULL, capture_output=True, text=True)
            self.assertEqual(result.returncode, 0, result.stderr)
            return result.stdout.splitlines()

        codex = self.dest / ".codex"
        codex.mkdir(mode=0o700)
        config = codex / "config.toml"
        seeded = """approval_policy = "on-request"
sandbox_mode = "workspace-write"
web_search = "cached"
projects."/home/tux/hearth".trust_level = "trusted"
hooks.enabled = true
plugins."local@test".enabled = false
"""
        config.write_text(seeded)
        # Include an unknown file to exercise the role allowlist beyond Codex's own ignores.
        runtime = ("auth.json", "sessions/rollout.jsonl", "history.jsonl", "models_cache.json",
                   "state_5.sqlite", "logs_1.sqlite", "log/codex.log", "local-extra.dat")
        for name in runtime:
            path = codex / name
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(name)

        managed = chezmoi("managed")
        self.assertIn("hearth/AGENTS.md", managed)
        self.assertNotIn(".bashrc", managed)
        self.assertEqual({p for p in managed if p == ".codex" or p.startswith(".codex/")},
                         {".codex", ".codex/config.toml"})
        self.assertEqual(chezmoi("unmanaged", str(codex)), [])

        chezmoi("apply", "--no-tty", "--exclude", "scripts", str(codex))
        self.assertFalse((codex / "README.md").exists())
        for name in runtime:
            self.assertEqual((codex / name).read_text(), name)
        parsed = tomllib.loads(config.read_text())
        self.assertEqual(parsed["approval_policy"], "never")
        self.assertEqual(parsed["sandbox_mode"], "danger-full-access")
        self.assertEqual(parsed["web_search"], "live")
        original = tomllib.loads(seeded)
        for table in ("projects", "hooks", "plugins"):
            self.assertEqual(parsed[table], original[table])

    def test_excluding_scripts_still_installs_executable_files(self):
        (self.source / "executable_helper").write_text("#!/bin/sh\necho helper\n")
        (self.source / "run_once_hook").write_text("#!/bin/sh\nexit 43\n")
        result = self.apply()
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertTrue(os.access(self.dest / "helper", os.X_OK))

    def test_conflicting_live_edit_is_preserved_without_force(self):
        (self.source / "dot_example").write_text("initial\n")
        self.assertEqual(self.apply().returncode, 0)
        (self.dest / ".example").write_text("local edit\n")
        (self.source / "dot_example").write_text("published change\n")
        self.apply()
        self.assertEqual((self.dest / ".example").read_text(), "local edit\n")

    def test_director_rules_render_scoped_for_gemini_and_claude(self):
        repo_root = Path(__file__).resolve().parents[2]
        def render(rel):
            cmd = [self.base[0], "--source", str(repo_root), "--destination", str(self.dest),
                   "--config", str(self.root / "config.toml"), "--persistent-state", str(self.root / "state.db"),
                   "execute-template", "--file", str(repo_root / rel)]
            result = subprocess.run(cmd, stdin=subprocess.DEVNULL, capture_output=True, text=True)
            self.assertEqual(result.returncode, 0, result.stderr)
            return result.stdout

        for rel, role, skill_line in (
            ("home/private_dot_gemini/GEMINI.md.tmpl", "Gemini 4 Neon in Antigravity", True),
            ("home/private_dot_claude/CLAUDE.md.tmpl", "Opus high", False),
        ):
            rendered = render(rel)
            head, sep, body = rendered.partition("## When directing for Tucker")
            self.assertTrue(sep, rel)
            self.assertIn("Never force-push, rewrite published history, or commit secrets", head)
            self.assertIn("Flag unverified claims in plain words", head)
            self.assertNotIn("Commit and push verified work without asking.", head)
            self.assertIn("an `agent-run` worker or consult follows its prompt's contract instead.", body)
            self.assertIn("Commit and push verified work without asking.", body)
            self.assertIn(f"You are the director ({role})", body)
            self.assertIn("Hand over a viewable deliverable", body)
            self.assertIn("`release-gate`", body)
            self.assertIn("`agent-run accept ID`", body)
            self.assertIn("Never Sol", body)
            self.assertIn("Use `relay`", body)
            self.assertIn("Keep trivial or coupled work inline.", body)
            self.assertIn("`agent-run astra --repo DIR --brief FILE`", body)
            # Compare rendered bytes on every host without downloading a tokenizer.
            self.assertLessEqual(len(rendered.encode()), 3600, rel)
            if skill_line:
                self.assertIn("When Tucker names a skill", body)
            else:
                self.assertNotIn("When Tucker names a skill", body)

    def test_managed_directory_list_uses_nul_separator(self):
        (self.source / 'dot_nested').mkdir()
        (self.source / 'dot_nested/example').write_text('fixture\n')
        result = subprocess.run([*self.base, 'managed', '--include', 'dirs',
                                 '--path-style', 'absolute', '--nul-path-separator'],
                                capture_output=True, check=True)
        self.assertEqual(result.stdout.split(bytes([0])),
                         [os.fsencode(self.dest / '.nested'), b''])


if __name__ == "__main__":
    unittest.main()
