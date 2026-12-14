"""Unit tests for cross-platform install.py."""

from __future__ import annotations

import importlib.util
import io
import os
import sys
import tempfile
import unittest
from contextlib import redirect_stdout
from pathlib import Path
from unittest import mock

INSTALL_PATH = Path(__file__).resolve().parents[1] / 'install.py'


def _load_module():
    spec = importlib.util.spec_from_file_location('subagent_install', INSTALL_PATH)
    mod = importlib.util.module_from_spec(spec)
    assert spec and spec.loader
    spec.loader.exec_module(mod)
    return mod


class InstallTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.mod = _load_module()

    def _make_fake_skills(self, root: Path) -> Path:
        skills_src = root / 'repo' / 'skills'
        for name in ('codex-agent', 'claude-agent'):
            sdir = skills_src / name
            (sdir / 'scripts' / '__pycache__').mkdir(parents=True)
            (sdir / 'SKILL.md').write_text(f'# {name}\n', encoding='utf-8')
            (sdir / 'scripts' / 'tool.py').write_text('print("ok")\n', encoding='utf-8')
            (sdir / 'scripts' / '__pycache__' / 'tool.cpython-311.pyc').write_bytes(b'pyc')
        return skills_src

    def test_default_install_and_uninstall_preserves_source(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            skills_src = self._make_fake_skills(root)
            fake_home = root / 'home'
            (fake_home / '.claude').mkdir(parents=True)
            (fake_home / '.codex').mkdir(parents=True)

            out = io.StringIO()
            with redirect_stdout(out):
                rc = self.mod.run_install([], skills_src=skills_src, home=fake_home)
            self.assertEqual(rc, 0)

            for base in (fake_home / '.agents' / 'skills', fake_home / '.claude' / 'skills'):
                for skill in ('codex-agent', 'claude-agent'):
                    self.assertTrue((base / skill / 'SKILL.md').is_file())
            self.assertFalse((fake_home / '.codex' / 'skills').exists())

            # Uninstall removes links without deleting source files
            out2 = io.StringIO()
            with redirect_stdout(out2):
                rc2 = self.mod.run_install(['--uninstall'], skills_src=skills_src, home=fake_home)
            self.assertEqual(rc2, 0)

            for base in (fake_home / '.agents' / 'skills', fake_home / '.claude' / 'skills'):
                for skill in ('codex-agent', 'claude-agent'):
                    self.assertFalse(self.mod.path_exists_or_link(base / skill))
            self.assertTrue((skills_src / 'codex-agent' / 'SKILL.md').is_file())
            self.assertTrue((skills_src / 'claude-agent' / 'SKILL.md').is_file())

    def test_project_copy_mode_excludes_pycache_and_respects_skill_filter(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            skills_src = self._make_fake_skills(root)
            project = root / 'my-project'
            project.mkdir()

            with redirect_stdout(io.StringIO()):
                rc = self.mod.run_install(
                    ['--project', str(project), '--skill', 'claude-agent', '--copy'],
                    skills_src=skills_src,
                )
            self.assertEqual(rc, 0)
            installed = project / '.agents' / 'skills' / 'claude-agent'
            self.assertTrue((installed / 'SKILL.md').is_file())
            self.assertFalse(self.mod.is_link_or_junction(installed))
            self.assertFalse((installed / 'scripts' / '__pycache__').exists())
            self.assertFalse((project / '.agents' / 'skills' / 'codex-agent').exists())

    def test_dry_run_makes_no_filesystem_changes(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            skills_src = self._make_fake_skills(root)
            target = root / 'target-skills'

            out = io.StringIO()
            with redirect_stdout(out):
                rc = self.mod.run_install(['--target', str(target), '--dry-run'], skills_src=skills_src)
            self.assertEqual(rc, 0)
            self.assertFalse(target.exists())
            self.assertIn('[dry-run]', out.getvalue())

    def test_skips_when_target_is_source_directory(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            skills_src = self._make_fake_skills(root)

            out = io.StringIO()
            with redirect_stdout(out):
                rc = self.mod.run_install(['--target', str(skills_src)], skills_src=skills_src)
            self.assertEqual(rc, 0)
            self.assertIn('same as source', out.getvalue())
            self.assertTrue((skills_src / 'codex-agent' / 'SKILL.md').is_file())

            out2 = io.StringIO()
            with redirect_stdout(out2):
                rc2 = self.mod.run_install(['--target', str(skills_src), '--uninstall'], skills_src=skills_src)
            self.assertEqual(rc2, 0)
            self.assertIn('same as source', out2.getvalue())
            self.assertTrue((skills_src / 'codex-agent' / 'SKILL.md').is_file())

    @unittest.skipUnless(sys.platform == 'win32', 'Windows NTFS junction fallback test')
    def test_windows_junction_fallback_when_symlink_privilege_missing(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            skills_src = self._make_fake_skills(root)
            target = root / 'win-target'

            priv_err = OSError('A required privilege is not held by the client')
            priv_err.winerror = 1314  # type: ignore[attr-defined]

            out = io.StringIO()
            with mock.patch.object(os, 'symlink', side_effect=priv_err), redirect_stdout(out):
                rc = self.mod.run_install(['--target', str(target), '--skill', 'codex-agent'], skills_src=skills_src)
            self.assertEqual(rc, 0)
            self.assertIn('junction ', out.getvalue())
            installed = target / 'codex-agent'
            self.assertTrue(self.mod.is_link_or_junction(installed))
            self.assertTrue((installed / 'SKILL.md').is_file())

            # Uninstall must remove the junction without deleting source contents
            with redirect_stdout(io.StringIO()):
                rc2 = self.mod.run_install(
                    ['--target', str(target), '--skill', 'codex-agent', '--uninstall'],
                    skills_src=skills_src,
                )
            self.assertEqual(rc2, 0)
            self.assertFalse(self.mod.path_exists_or_link(installed))
            self.assertTrue((skills_src / 'codex-agent' / 'SKILL.md').is_file())


if __name__ == '__main__':
    unittest.main()
