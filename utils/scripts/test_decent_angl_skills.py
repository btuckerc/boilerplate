#!/usr/bin/env python3
"""Tests for decent-angl-skills discovery, projection, symlink safety, and fail-closed probes."""
import os
import re
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import unittest

SCRIPT = Path(__file__).resolve().parents[2] / "home/dot_local/bin/executable_decent-angl-skills"


class DecentAnglSkillsTest(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory(prefix="decent-angl-skills-test-")
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.home = self.root / "home"
        self.repo = self.root / "repo"
        self.source = self.repo / "source"
        self.canonical = self.home / "canonical"
        self.render = self.home / "render"
        self.codex = self.home / "codex"
        self.omp = self.home / "omp"
        # Managed roots must sit below HOME or /tmp (macOS TMPDIR is neither).
        self.state = self.home / "state"
        self.bin = self.root / "bin"
        for path in (self.home, self.source, self.canonical, self.render,
                     self.codex, self.omp, self.state, self.bin):
            path.mkdir(parents=True, exist_ok=True)
        self.skill = self.source / "demo"
        self.skill.mkdir()
        self.skill_file = self.skill / "SKILL.md"
        self.skill_file.write_text("---\nname: demo\ndescription: d\n---\nbody\n")
        canonical_skill = self.canonical / "demo"
        canonical_skill.mkdir()
        (canonical_skill / "SKILL.md").write_text(self.skill_file.read_text())
        self.env = {
            "HOME": str(self.home),
            "PATH": f"{self.bin}{os.pathsep}/usr/bin{os.pathsep}/bin",
            "DECENT_ANGL_REPO_ROOT": str(self.repo),
            "DECENT_ANGL_SKILL_SOURCE_ROOT": str(self.source),
            "DECENT_ANGL_SKILL_ROOT": str(self.canonical),
            "DECENT_ANGL_SKILL_RENDER_ROOT": str(self.render),
            "DECENT_ANGL_CODEX_SKILL_ROOT": str(self.codex),
            "DECENT_ANGL_OMP_SKILL_ROOT": str(self.omp),
            "XDG_STATE_HOME": str(self.state),
        }

    def run_script(self, *args, **extra):
        return subprocess.run([sys.executable, str(SCRIPT), *args], env={**self.env, **extra},
                              capture_output=True, text=True, timeout=30)

    def sync_and_validate(self):
        synced = self.run_script("sync")
        self.assertEqual(0, synced.returncode, synced.stderr)
        result = self.run_script("validate")
        self.assertEqual(0, result.returncode, result.stderr)
        self.assertIn("SKILL  live ok 1 skill(s)", result.stdout)
        return result

    def test_header_checks_stop_at_fence_and_reject_invalid_fields(self):
        valid = "name: demo\ndescription:   multi word detail\nargument-hint: text\n"
        self.skill_file.write_text("---\n" + valid + "---\nname: body\nunknown: body\n")
        self.assertEqual(0, self.run_script("audit-source").returncode)
        for header in (valid + "description: other\n", valid + "name: demo\n",
                       valid + "disable-model-invocation: false\n",
                       valid + 2 * "disable-model-invocation: true\n", valid + "extra: value\n",
                       "name: demo\ndescription:  \n", "name: other\ndescription: d\n",
                       "name: demo\ndescription: " + "x" * 1025 + "\n"):
            with self.subTest(header=header[:60]):
                self.skill_file.write_text("---\n" + header + "---\n")
                self.assertNotEqual(0, self.run_script("audit-source").returncode)
        self.skill_file.write_text("---\n" + valid)
        self.assertNotEqual(0, self.run_script("audit-source").returncode)

    def test_validation_removes_temporary_inventories(self):
        scratch = self.root / "scratch"
        scratch.mkdir()
        self.env["TMPDIR"] = str(scratch)
        self.sync_and_validate()
        self.assertEqual([], list(scratch.iterdir()))
        (self.codex / "demo").unlink()
        self.assertNotEqual(0, self.run_script("validate").returncode)
        self.assertEqual([], list(scratch.iterdir()))

    def test_validate_control(self):
        self.sync_and_validate()

    def test_sync_leaves_identical_projections_in_place_and_repairs_drift(self):
        skill = self.canonical / "demo" / "SKILL.md"
        target = self.render / "codex/demo/SKILL.md"
        state = self.state / "decent-angl/shared-skills.tsv"
        self.sync_and_validate()
        def identity(path):
            stat = path.stat()
            return stat.st_ino, stat.st_mtime_ns
        unchanged = [identity(p) for p in (target.parent, target, state)]
        (self.codex / "demo").unlink()
        self.sync_and_validate()
        self.assertTrue((self.codex / "demo").is_symlink())
        self.assertEqual(unchanged, [identity(p) for p in (target.parent, target, state)])
        target.chmod(0o700)
        self.sync_and_validate()
        self.assertFalse(os.access(target, os.X_OK))
        target.unlink()
        target.symlink_to(skill)
        self.sync_and_validate()
        self.assertFalse(target.is_symlink())
        target.write_text("stale\n")
        extra = target.with_name("obsolete")
        extra.write_text("obsolete")
        self.sync_and_validate()
        self.assertEqual(target.read_text(), skill.read_text())
        self.assertFalse(extra.exists())
        skill.write_text(skill.read_text() + "changed\n")
        self.sync_and_validate()
        self.assertEqual(target.read_text(), skill.read_text())

    def test_no_claude_marker_withdraws_only_the_claude_link(self):
        self.sync_and_validate()
        claude_link = self.home / ".claude/skills/demo"
        self.assertEqual(str(self.canonical / "demo"), os.readlink(claude_link))
        (self.skill / ".no-claude").write_text("")
        self.sync_and_validate()
        self.assertFalse(claude_link.is_symlink())
        self.assertTrue((self.omp / "demo").is_symlink())
        self.assertTrue((self.codex / "demo").is_symlink())
        claude_link.symlink_to(self.canonical / "demo")
        result = self.run_script("validate")
        self.assertNotEqual(0, result.returncode)
        self.assertIn("live Claude link for .no-claude skill: demo", result.stderr)

    def test_validate_rejects_untracked_managed_claude_link(self):
        self.sync_and_validate()
        stale = self.home / ".claude/skills/retired-demo"
        stale.symlink_to(self.canonical / "demo")
        result = self.run_script("validate")
        self.assertNotEqual(0, result.returncode)
        self.assertIn("SKILL  live Claude link stale: retired-demo", result.stderr)

    def test_sync_removes_untracked_managed_claude_link(self):
        self.sync_and_validate()
        stale = self.home / ".claude/skills/retired-demo"
        stale.symlink_to(self.render / "codex/demo")
        result = self.run_script("sync")
        self.assertEqual(0, result.returncode, result.stderr)
        self.assertFalse(stale.is_symlink())
        self.assertEqual(0, self.run_script("validate").returncode)

    def test_validate_rejects_relative_untracked_managed_claude_link(self):
        self.sync_and_validate()
        stale = self.home / ".claude/skills/retired-demo"
        stale.symlink_to("../../canonical/demo")
        result = self.run_script("validate")
        self.assertNotEqual(0, result.returncode)
        self.assertIn("SKILL  live Claude link stale: retired-demo", result.stderr)

    def test_sync_removes_relative_untracked_managed_claude_link(self):
        self.sync_and_validate()
        stale = self.home / ".claude/skills/retired-demo"
        stale.symlink_to("../../canonical/demo")
        result = self.run_script("sync")
        self.assertEqual(0, result.returncode, result.stderr)
        self.assertFalse(stale.is_symlink())

    def test_validate_ignores_absolute_target_outside_managed_root(self):
        self.sync_and_validate()
        outside = self.home / "outside-dir"
        outside.mkdir()
        stale = self.home / ".claude/skills/user-link"
        stale.symlink_to(self.canonical / ".." / "outside-dir")
        result = self.run_script("validate")
        self.assertEqual(0, result.returncode, result.stderr)
        synced = self.run_script("sync")
        self.assertEqual(0, synced.returncode, synced.stderr)
        self.assertTrue(stale.is_symlink())
        self.assertEqual(str(self.canonical / ".." / "outside-dir"), os.readlink(stale))

    def test_validate_rejects_untracked_link_through_managed_root_alias(self):
        self.sync_and_validate()
        alias = self.home / "canonical-alias"
        alias.symlink_to(self.canonical, target_is_directory=True)
        stale = self.home / ".claude/skills/retired-demo"
        stale.symlink_to(alias / "demo")
        result = self.run_script("validate")
        self.assertNotEqual(0, result.returncode)
        self.assertIn("SKILL  live Claude link stale: retired-demo", result.stderr)

    def test_dot_dot_after_symlinked_component_follows_the_symlink_first(self):
        # alias/../<canonical name>/demo really lives under outside/, not under the managed root.
        self.sync_and_validate()
        nested = self.home / "outside/nested"
        nested.mkdir(parents=True)
        alias = self.home / "alias"
        alias.symlink_to(nested, target_is_directory=True)
        target = f"{alias}/../{self.canonical.name}/demo"
        self.assertEqual(self.home, self.canonical.parent)
        user = self.home / ".claude/skills/user-link"
        user.symlink_to(target)
        result = self.run_script("validate")
        self.assertEqual(0, result.returncode, result.stderr)
        synced = self.run_script("sync")
        self.assertEqual(0, synced.returncode, synced.stderr)
        self.assertEqual(target, os.readlink(user))

    def test_retired_owned_name_keeps_link_retargeted_outside_managed_roots(self):
        retired = self.source / "retired"
        canonical_retired = self.canonical / "retired"
        for path in (retired, canonical_retired):
            path.mkdir()
            (path / "SKILL.md").write_text("---\nname: retired\ndescription: d\n---\nbody\n")
        synced = self.run_script("sync")
        self.assertEqual(0, synced.returncode, synced.stderr)
        link = self.home / ".claude/skills/retired"
        self.assertTrue(link.is_symlink())
        shutil.rmtree(retired)
        (self.home / "user-skill").mkdir()
        link.unlink()
        target = f"{self.canonical}/../user-skill"
        link.symlink_to(target)
        synced = self.run_script("sync")
        self.assertEqual(0, synced.returncode, synced.stderr)
        self.assertEqual(target, os.readlink(link))

    def test_current_name_linked_outside_managed_roots_is_a_collision(self):
        self.sync_and_validate()
        (self.home / "user-skill").mkdir()
        link = self.home / ".claude/skills/demo"
        link.unlink()
        target = f"{self.canonical}/../user-skill"
        link.symlink_to(target)
        synced = self.run_script("sync")
        self.assertNotEqual(0, synced.returncode)
        self.assertIn("SKILL  collision", synced.stderr)
        self.assertEqual(target, os.readlink(link))

    def assert_unmanaged_link_kept(self, target):
        self.sync_and_validate()
        link = self.home / ".claude/skills/user-link"
        link.symlink_to(target)
        validated = self.run_script("validate")
        self.assertEqual(0, validated.returncode, validated.stderr)
        synced = self.run_script("sync")
        self.assertEqual(0, synced.returncode, synced.stderr)
        self.assertEqual(target, os.readlink(link))

    def test_link_target_with_embedded_newline_is_unmanaged(self):
        (self.home / f"{self.canonical.name}\n").mkdir()
        (self.home / "user-skill").mkdir()
        self.assert_unmanaged_link_kept(f"{self.canonical}\n/../user-skill")

    def test_link_target_with_trailing_newline_is_unmanaged(self):
        (self.home / f"{self.canonical.name}\n").mkdir()
        self.assert_unmanaged_link_kept(f"{self.canonical}\n")

    def test_link_through_alias_of_newline_directory_is_unmanaged(self):
        newline_dir = self.home / f"{self.canonical.name}\n"
        newline_dir.mkdir()
        (newline_dir / "user-skill").mkdir()
        alias = self.home / "alias"
        alias.symlink_to(newline_dir)
        self.assert_unmanaged_link_kept(f"{alias}/user-skill")

    def assert_stale_link_removed(self, link, target):
        self.sync_and_validate()
        link.symlink_to(target)
        validated = self.run_script("validate")
        self.assertNotEqual(0, validated.returncode)
        self.assertIn("link stale", validated.stderr)
        synced = self.run_script("sync")
        self.assertEqual(0, synced.returncode, synced.stderr)
        self.assertFalse(os.path.lexists(link))

    def test_newline_target_resolving_into_canonical_is_stale(self):
        (self.home / "staging\n").mkdir()
        self.assert_stale_link_removed(
            self.home / ".claude/skills/retired-demo",
            f"{self.home}/staging\n/../canonical/demo",
        )

    def test_newline_link_name_is_not_an_inventory_match(self):
        self.assert_stale_link_removed(
            self.home / ".claude/skills/demo\nextra", f"{self.canonical}/demo"
        )

    def test_newline_directory_name_fails_inventory(self):
        self.sync_and_validate()
        (self.canonical / "demo\nextra").mkdir()
        validated = self.run_script("validate")
        self.assertNotEqual(0, validated.returncode)
        self.assertIn("SKILL  unsupported directory name", validated.stderr)
        self.assertNotIn("SKILL  live ok", validated.stdout)

    def test_link_through_render_alias_to_outside_is_unmanaged(self):
        (self.home / "user-skill").mkdir()
        alias = self.render / "user-alias"
        self.sync_and_validate()
        alias.symlink_to(self.home / "user-skill")
        self.assert_unmanaged_link_kept(str(alias))

    def test_link_through_render_alias_dangling_outside_is_unmanaged(self):
        alias = self.render / "user-alias"
        self.sync_and_validate()
        alias.symlink_to(self.home / "missing-skill")
        self.assert_unmanaged_link_kept(str(alias))

    def test_link_through_symlink_loop_is_unmanaged(self):
        loop = self.render / "loop"
        self.sync_and_validate()
        loop.symlink_to("loop")
        self.assert_unmanaged_link_kept(str(loop))

    def test_dangling_intermediate_symlink_is_unmanaged(self):
        (self.home / "dangling").symlink_to(self.home / "absent")
        self.assert_unmanaged_link_kept(f"{self.home}/dangling/../render/codex/demo")

    def test_file_intermediate_component_is_unmanaged(self):
        (self.home / "plain-file").write_text("x")
        self.assert_unmanaged_link_kept(f"{self.home}/plain-file/../render/codex/demo")

    def test_dotdot_after_absent_component_is_unmanaged(self):
        self.assert_unmanaged_link_kept(f"{self.home}/absent/../canonical/demo")

    def test_dangling_link_outside_written_form_is_unmanaged(self):
        self.assert_unmanaged_link_kept(f"{self.render}/gone/demo")

    def test_dangling_link_in_written_form_is_stale(self):
        self.assert_stale_link_removed(
            self.home / ".claude/skills/retired-demo", f"{self.canonical}/retired-demo"
        )

    def test_dangling_overlong_name_is_unmanaged(self):
        self.assert_unmanaged_link_kept(f"{self.canonical}/" + "x" * 256)

    def test_written_form_naming_dangling_alias_is_unmanaged(self):
        self.sync_and_validate()
        (self.canonical / "alias").symlink_to(self.home / "missing-skill")
        self.assert_unmanaged_link_kept(f"{self.canonical}/alias")

    def test_written_form_under_codex_symlinked_outside_render_is_unmanaged(self):
        self.sync_and_validate()
        outside = self.home / "outside-codex"
        (self.render / "codex").rename(outside)
        (self.render / "codex").symlink_to(outside)
        link = self.home / ".claude/skills/user-link"
        link.symlink_to(f"{self.render}/codex/gone")
        validated = self.run_script("validate")
        self.assertNotIn("link stale: user-link", validated.stderr)
        synced = self.run_script("sync")
        self.assertEqual(f"{self.render}/codex/gone", os.readlink(link), synced.stderr)

    def test_written_form_through_symlink_chain_root_hitting_eloop_is_unmanaged(self):
        previous = self.canonical
        for index in range(39, -1, -1):
            hop = self.home / f"chain{index}"
            hop.symlink_to(previous)
            previous = hop
        link = self.home / ".claude/skills/user-link"
        link.parent.mkdir(parents=True, exist_ok=True)
        target = f"{self.home}/chain0/retired"
        link.symlink_to(target)
        self.run_script("sync", DECENT_ANGL_SKILL_ROOT=str(self.home / "chain0"))
        self.assertEqual(target, os.readlink(link))

    def test_trailing_slash_on_file_target_is_unmanaged(self):
        self.sync_and_validate()
        (self.render / "plain-file").write_text("x")
        self.assert_unmanaged_link_kept(f"{self.render}/plain-file/")

    def test_symlink_loop_limit_in_intermediate_components_is_unmanaged(self):
        (self.home / "bounce").symlink_to(".")
        for count in (40, 41):
            with self.subTest(count=count):
                self.assert_unmanaged_link_kept(
                    f"{self.home}/" + "bounce/" * count + "canonical/demo"
                )
                (self.home / ".claude/skills/user-link").unlink()

    def test_link_through_render_alias_into_canonical_is_stale(self):
        alias = self.render / "demo-alias"
        self.sync_and_validate()
        alias.symlink_to("../canonical/demo")
        self.assert_stale_link_removed(self.home / ".claude/skills/retired-demo", str(alias))

    def test_unmanaged_claude_content_is_ignored(self):
        self.sync_and_validate()
        skills = self.home / ".claude/skills"
        user_dir = skills / "user-skill"
        user_dir.mkdir()
        unmanaged_target = self.home / "user-skill"
        unmanaged_target.mkdir()
        user_link = skills / "user-link"
        user_link.symlink_to(unmanaged_target)
        result = self.run_script("validate")
        self.assertEqual(0, result.returncode, result.stderr)
        self.assertTrue(user_dir.is_dir())
        self.assertEqual(str(unmanaged_target), os.readlink(user_link))

    def test_bash_invocation_compat(self):
        self.sync_and_validate()
        env = {**self.env, "PATH": f"{os.path.dirname(sys.executable)}{os.pathsep}{self.env['PATH']}"}
        for cmd in ("audit-source", "validate"):
            result = subprocess.run(["bash", str(SCRIPT), cmd], env=env, capture_output=True, text=True, timeout=30)
            self.assertEqual(0, result.returncode, result.stderr)

    @unittest.skipIf(os.geteuid() == 0, "root bypasses chmod 000")
    def test_unreadable_references_directory_fails_audit(self):
        refs = self.skill / "references"
        sub = refs / "sub"
        sub.mkdir(parents=True)
        (sub / "note.md").write_text("reference\n")
        self.skill_file.write_text("---\nname: demo\ndescription: d\n---\nSee (references/sub/note.md)\n")
        sub.chmod(0o000)
        self.addCleanup(lambda: sub.chmod(0o700))
        result = self.run_script("audit-source")
        self.assertNotEqual(0, result.returncode)
        self.assertIn("references unreadable", result.stderr)
        self.assertNotIn("SKILL  source ok", result.stdout)

    @unittest.skipIf(os.geteuid() == 0, "root bypasses chmod 000")
    def test_unreadable_skill_root_fails_probe(self):
        self.sync_and_validate()
        claude_dir = self.home / ".claude/skills"
        claude_dir.chmod(0o000)
        self.addCleanup(lambda: claude_dir.chmod(0o700))
        for command in ("validate", "sync"):
            result = self.run_script(command)
            self.assertNotEqual(0, result.returncode, command)
            self.assertNotIn("SKILL  live ok", result.stdout, command)

    def test_foreign_file_in_way_refuses_sync_without_mutation(self):
        self.sync_and_validate()
        claude_path = self.home / ".claude/skills/demo"
        claude_path.unlink()
        claude_path.write_text("user file\n")
        validated = self.run_script("validate")
        self.assertNotEqual(0, validated.returncode)
        synced = self.run_script("sync")
        self.assertNotEqual(0, synced.returncode)
        self.assertIn("SKILL  collision unmanaged path", synced.stderr)
        self.assertEqual("user file\n", claude_path.read_text())

    def test_missing_rendered_skill_fails_validate_and_sync_repairs(self):
        self.sync_and_validate()
        shutil.rmtree(self.render / "codex/demo")
        validated = self.run_script("validate")
        self.assertNotEqual(0, validated.returncode)
        self.assertIn("SKILL  Codex projection drift: demo", validated.stderr)
        self.sync_and_validate()

    def test_macos_only_skill_skipped_on_non_darwin(self):
        mac = self.source / "mac-tool"
        mac.mkdir()
        (mac / ".macos-only").write_text("")
        (mac / "SKILL.md").write_text("---\nname: mac-tool\ndescription: macOS only\n---\nbody\n")
        if os.uname().sysname == "Darwin":
            shutil.copytree(mac, self.canonical / "mac-tool", ignore=shutil.ignore_patterns(".macos-only"))
            synced = self.run_script("sync")
            self.assertEqual(0, synced.returncode, synced.stderr)
            self.assertIn("SKILL  live ok 2 skill(s)", synced.stdout)
        else:
            result = self.sync_and_validate()
            self.assertIn("SKILL  skipped on", result.stdout)
            self.assertIn("mac-tool", result.stdout)
            self.assertFalse((self.omp / "mac-tool").exists())

    def test_interrupted_sync_artifacts_repaired_on_rerun(self):
        self.sync_and_validate()
        (self.render / "codex/.sync.leftover").mkdir()
        (self.render / "codex/.demo.old.99999").mkdir()
        (self.omp / ".demo.tmp.99999").symlink_to(self.canonical / "demo")
        (self.state / "decent-angl/shared-skills.tsv").write_text("demo\tomp\n")
        (self.codex / "demo").unlink()
        self.sync_and_validate()
        self.assertFalse((self.omp / ".demo.tmp.99999").is_symlink())

    def test_list_add_update_and_provenance(self):
        listed = self.run_script("list")
        self.assertEqual(0, listed.returncode, listed.stderr)
        self.assertIn("demo\tmodel\t", listed.stdout)
        staged = self.root / "staged-fresh"
        (staged / "agents").mkdir(parents=True)
        (staged / "agents/openai.yaml").write_text("stale\n")
        (staged / "SKILL.md").write_text("---\nname: fresh\ndescription: fresh skill\ndisable-model-invocation: true\n---\nbody\n")
        (staged / "LICENSE").write_text("MIT\n")
        added = self.run_script("add", str(staged), "https://example.com/fresh")
        self.assertEqual(0, added.returncode, added.stderr)
        self.assertIn("SKILL  add fresh", added.stdout)
        self.assertFalse((self.source / "fresh/agents").exists())
        self.assertTrue((self.source / "fresh/provenance.tsv").is_file())
        self.assertEqual(0, self.run_script("audit-source").returncode)
        self.assertIn("fresh\texplicit\t", self.run_script("list").stdout)
        (self.source / "fresh/SKILL.md").write_text("---\nname: fresh\ndescription: tampered\n---\n")
        bad_prov = self.run_script("audit-source")
        self.assertNotEqual(0, bad_prov.returncode)
        self.assertIn("vendored skill differs from pinned upstream", bad_prov.stderr)
        bad_staged = self.root / "staged-bad"
        bad_staged.mkdir()
        (bad_staged / "SKILL.md").write_text("---\nname: fresh\ndescription: \n---\n")
        rejected = self.run_script("update", str(bad_staged), "https://example.com/fresh2")
        self.assertNotEqual(0, rejected.returncode)
        self.assertIn("Import rejected", rejected.stderr)

    def test_unsafe_roots_rejected(self):
        for bad in ("/", str(self.home), "/etc/decent-angl", f"{self.home}/../escape"):
            with self.subTest(bad=bad):
                res = self.run_script("validate", DECENT_ANGL_CODEX_SKILL_ROOT=bad)
                self.assertNotEqual(0, res.returncode)


if __name__ == "__main__":
    unittest.main()


def test_every_skill_frontmatter_parses_as_yaml():
    try:
        import yaml
    except ImportError:  # hosts without PyYAML still check the plain-scalar rules that broke routing before
        yaml = None
    root = Path(__file__).resolve().parents[2] / "home/dot_local/share/decent-angl/skills"
    skills = sorted(root.glob("*/SKILL.md*"))
    assert skills
    for skill in skills:
        frontmatter = re.sub(r"\{\{.*?\}\}", "", skill.read_text().split("---")[1])  # chezmoi renders first
        if yaml is not None:
            data = yaml.safe_load(frontmatter)
            assert isinstance(data.get("description"), str) and data["description"], skill
        # Without PyYAML, require a safe plain scalar: what every description here uses.
        description = re.search(r"^description: (.*)$", frontmatter, re.M).group(1)
        assert ": " not in description and " #" not in description, skill
        assert description[0] not in "-?:,[]{}#&*!|>%@`'\"", skill
        assert description.lower() not in {"true", "false", "yes", "no", "on", "off", "null", "~"}, skill
        assert not re.fullmatch(r"[-+]?[0-9.]+", description), skill


def test_shared_prompt_sizes():
    # These are UTF-8 byte budgets for the common entry points, not model token counts.
    # Keep platform-specific procedures in linked references. Allow the catalog to grow.
    home = Path(__file__).resolve().parents[2] / "home"
    skills = home / "dot_local/share/decent-angl/skills"
    headers = [p.read_text().split("---", 2)[1] for p in skills.glob("*/SKILL.md*")]
    descriptions = [re.search(r"^description: (.*)$", h, re.M).group(1).encode() for h in headers
                    if "disable-model-invocation: true" not in h]
    assert descriptions and sum(map(len, descriptions)) <= 135 * len(descriptions)
    for name, limit in (("omp-config", 5000), ("local-workers", 3000), ("decent-angl-config", 3400)):
        assert (skills / name / "SKILL.md").stat().st_size <= limit, name
    assert (home / "private_dot_omp/private_agent/RULES.md").stat().st_size <= 3000
