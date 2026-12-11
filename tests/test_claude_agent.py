"""Unit tests for skills/claude-agent/scripts/claude_agent.py (runs on Python 3.9+ stdlib)."""

from __future__ import annotations

import importlib.util
import io
import json
import os
import subprocess
import tempfile
import unittest
from contextlib import redirect_stdout
from pathlib import Path
from unittest import mock

SCRIPT_PATH = Path(__file__).resolve().parents[1] / 'skills' / 'claude-agent' / 'scripts' / 'claude_agent.py'


def _load_module():
    spec = importlib.util.spec_from_file_location('claude_agent', SCRIPT_PATH)
    mod = importlib.util.module_from_spec(spec)
    assert spec and spec.loader
    spec.loader.exec_module(mod)
    return mod


class ClaudeAgentTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.mod = _load_module()

    def _clean_env(self, extra: dict[str, str] | None = None):
        env = {k: v for k, v in os.environ.items() if not k.startswith(('CLAUDE_', 'XDG_CONFIG_HOME'))}
        if extra:
            env.update(extra)
        return mock.patch.dict(os.environ, env, clear=True)

    def test_fallback_toml_parser_handles_comments_sections_and_multiline_arrays(self):
        sample = """
        # top-level comment
        extra_rules = [
          "shared-a.md", # inline comment
          'shared-b.md',
        ]

        [claude]
        cli = "my-claude"
        model = "opus" # pin model
        note = "contains # hash"
        extra_rules = ["c.md"]
        enabled = true
        """
        parsed = self.mod._parse_toml_fallback(sample, Path('test.toml'))
        self.assertEqual(parsed['extra_rules'], ['shared-a.md', 'shared-b.md'])
        self.assertEqual(parsed['claude']['cli'], 'my-claude')
        self.assertEqual(parsed['claude']['model'], 'opus')
        self.assertEqual(parsed['claude']['note'], 'contains # hash')
        self.assertEqual(parsed['claude']['extra_rules'], ['c.md'])
        self.assertIs(parsed['claude']['enabled'], True)

    def test_default_config_has_no_hardcoded_model_or_internal_cli(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / '.git').mkdir()
            with self._clean_env({'XDG_CONFIG_HOME': str(root / 'xdg')}):
                cfg = self.mod.resolve_config(str(root))
        self.assertEqual(cfg['cli'], 'claude')
        self.assertEqual(cfg['cwd'], str(root.resolve()))
        self.assertIsNone(cfg['model'])
        self.assertIsNone(cfg['effort'])
        self.assertEqual(cfg['sandbox'], 'danger-full-access')
        self.assertEqual(cfg['config_dir'], str(Path.home() / '.claude'))
        self.assertTrue(cfg['base_rules'].endswith('default_rules.md'))

    def test_custom_wrapper_cli_config_dir_autodetect(self):
        with tempfile.TemporaryDirectory() as tmp:
            fake_home = Path(tmp)
            wrapper_dir = fake_home / '.myclaude'
            wrapper_dir.mkdir()
            with mock.patch.object(Path, 'home', return_value=fake_home):
                self.assertEqual(self.mod.detect_config_dir('myclaude'), wrapper_dir)
                self.assertEqual(self.mod.detect_config_dir('/usr/local/bin/myclaude'), wrapper_dir)
                self.assertEqual(self.mod.detect_config_dir(r'C:\tools\myclaude.exe'), wrapper_dir)
                self.assertEqual(self.mod.detect_config_dir('myclaude.CMD'), wrapper_dir)
                self.assertEqual(self.mod.detect_config_dir(r'C:\tools\claude.exe'), fake_home / '.claude')
                self.assertEqual(self.mod.detect_config_dir('otherclaude'), fake_home / '.claude')

    def test_four_layer_precedence_and_ask_keeps_readonly_default(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            xdg = root / 'xdg'
            u_dir = xdg / 'subagent-skills'
            u_dir.mkdir(parents=True)
            (u_dir / 'u.md').write_text('USER {name}', encoding='utf-8')
            (u_dir / 'config.toml').write_text(
                '[claude]\nmodel = "sonnet"\neffort = "medium"\nextra_rules = ["u.md"]\n',
                encoding='utf-8',
            )

            repo = root / 'repo'
            (repo / '.git').mkdir(parents=True)
            (repo / '.agents').mkdir()
            (repo / 'p.md').write_text('PROJ {name}', encoding='utf-8')
            (repo / '.agents' / 'subagent-skills.toml').write_text(
                'extra_rules = ["../p.md"]\n\n'
                '[claude]\nmodel = "opus"\neffort = "high"\nsandbox = "danger-full-access"\n',
                encoding='utf-8',
            )

            with self._clean_env({'XDG_CONFIG_HOME': str(xdg)}):
                cfg_start = self.mod.resolve_config(str(repo))
                self.assertEqual(cfg_start['model'], 'opus')
                self.assertEqual(cfg_start['effort'], 'high')
                self.assertEqual(cfg_start['sandbox'], 'danger-full-access')
                self.assertEqual(len(cfg_start['extra_rules']), 2)

                # Headless ask keeps read-only even when project config sets danger-full-access for start/fork
                cfg_ask = self.mod.resolve_config(str(repo), default_sandbox='read-only')
                self.assertEqual(cfg_ask['sandbox'], 'read-only')

                # `--rules ''` disables rules, but read-only mode STILL appends READ_ONLY_NOTE
                cfg_ro = self.mod.resolve_config(str(repo), sandbox='read-only', rules='')
                rules_text = self.mod.build_rules(cfg_ro, 'audit')
                self.assertIsNotNone(rules_text)
                self.assertIn('[Read-only mode]', rules_text)
                self.assertNotIn('PROJ audit', rules_text)

    def test_start_and_ask_command_builders(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / '.git').mkdir()
            brief = root / 'brief.md'
            brief.write_text('Check module', encoding='utf-8')
            schema = root / 'schema.json'
            schema.write_text(json.dumps({'type': 'object', 'properties': {'ok': {'type': 'boolean'}}}), encoding='utf-8')

            with self._clean_env({'XDG_CONFIG_HOME': str(root / 'xdg')}):
                # Start without model/effort omits those flags
                args_start = self.mod.build_parser().parse_args(
                    ['start', str(brief), 'worker-1', '--cwd', str(root), '--sandbox', 'read-only', '--worktree', 'wt-1']
                )
                cfg = self.mod.resolve_config(str(root), sandbox=args_start.sandbox)
                cmd = self.mod.build_start_cmd(cfg, args_start, 'Check module', 'RULES')
                self.assertEqual(cmd[:4], ['claude', '--bg', '-n', 'worker-1'])
                self.assertNotIn('--model', cmd)
                self.assertNotIn('--effort', cmd)
                self.assertIn('--disallowedTools', cmd)
                self.assertIn('--worktree', cmd)
                self.assertIn('wt-1', cmd)

                # Ask uses native --json-schema
                args_ask = self.mod.build_parser().parse_args(
                    ['ask', str(brief), str(root / 'out.json'), '--cwd', str(root), '--schema', str(schema), '--no-persist']
                )
                cfg_ask = self.mod.resolve_config(str(root), default_sandbox='read-only')
                cmd_ask = self.mod.build_ask_cmd(cfg_ask, args_ask, 'Check module', None)
                self.assertEqual(cmd_ask[:4], ['claude', '-p', '--output-format', 'json'])
                self.assertIn('--json-schema', cmd_ask)
                self.assertIn('--no-session-persistence', cmd_ask)

    def test_transcript_parsing_and_turn_completion(self):
        with tempfile.TemporaryDirectory() as tmp:
            jl = Path(tmp) / 'sess.jsonl'
            rows = [
                {'type': 'user', 'message': {'content': 'Run checks'}},
                {'type': 'assistant', 'message': {'content': [{'type': 'tool_use', 'name': 'Bash', 'input': {'command': 'pytest'}}]}},
                {'type': 'user', 'message': {'content': [{'type': 'tool_result', 'content': '3 passed'}]}},
                {'type': 'assistant', 'message': {'content': [{'type': 'text', 'text': 'All 3 tests passed.'}]}},
                {'type': 'system', 'subtype': 'turn_duration', 'durationMs': 1200},
            ]
            jl.write_text('\n'.join(json.dumps(r) for r in rows) + '\n', encoding='utf-8')
            old = os.path.getmtime(jl) - 10
            os.utime(jl, (old, old))

            self.assertEqual(self.mod.last_assistant_reply(jl), 'All 3 tests passed.')
            self.assertTrue(self.mod.transcript_turn_finished(jl, min_mtime_age=1.0))

    def test_send_with_model_override_passes_fork_session(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            cfg_dir = root / '.claude'
            job_dir = cfg_dir / 'jobs' / 'abcd1234'
            job_dir.mkdir(parents=True)
            (job_dir / 'state.json').write_text(
                json.dumps({'sessionId': 'sess-uuid-1', 'state': 'done', 'cwd': str(root)}),
                encoding='utf-8',
            )
            msg = root / 'msg.md'
            msg.write_text('Continue on sonnet', encoding='utf-8')

            captured: list[list[str]] = []

            def fake_run_cli(cmd, *, cwd=None, cfg=None):
                captured.append(cmd)
                return subprocess.CompletedProcess(cmd, 0, stdout='backgrounded · ef567890\n', stderr='')

            args = self.mod.build_parser().parse_args(
                ['send', 'abcd1234', str(msg), '--config-dir', str(cfg_dir), '--model', 'sonnet']
            )
            out = io.StringIO()
            with (
                self._clean_env({'XDG_CONFIG_HOME': str(root / 'xdg')}),
                mock.patch.object(self.mod, 'run_cli', fake_run_cli),
                redirect_stdout(out),
            ):
                rc = self.mod.cmd_send(args)

            self.assertEqual(rc, 0)
            self.assertEqual(out.getvalue().strip(), 'ef567890')
            self.assertIn('--fork-session', captured[0])
            self.assertIn('--model', captured[0])
            self.assertIn('sonnet', captured[0])

    def test_config_command_prints_valid_json(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / '.git').mkdir()
            args = self.mod.build_parser().parse_args(['config', '--cwd', str(root)])
            out = io.StringIO()
            with self._clean_env({'XDG_CONFIG_HOME': str(root / 'xdg')}), redirect_stdout(out):
                rc = self.mod.cmd_config(args)
            self.assertEqual(rc, 0)
            parsed = json.loads(out.getvalue())
            self.assertEqual(parsed['cli'], 'claude')
            self.assertEqual(parsed['cwd'], str(root.resolve()))

    def test_pid_alive_checks_live_exited_and_invalid_pids(self):
        import sys

        self.assertTrue(self.mod.pid_alive(os.getpid()))
        self.assertFalse(self.mod.pid_alive(None))
        self.assertFalse(self.mod.pid_alive(0))
        self.assertFalse(self.mod.pid_alive(-1))

        proc = subprocess.Popen([sys.executable, '-c', 'pass'])
        proc.wait()
        self.assertFalse(self.mod.pid_alive(proc.pid))

    def test_run_cli_resolves_executable_and_uses_utf8(self):
        captured: dict = {}

        def fake_run(cmd, **kwargs):
            captured['cmd'] = cmd
            captured['kwargs'] = kwargs
            return subprocess.CompletedProcess(cmd, 0, stdout='ok', stderr='')

        with (
            mock.patch.object(self.mod.shutil, 'which', return_value='/resolved/claude.cmd'),
            mock.patch.object(subprocess, 'run', side_effect=fake_run),
        ):
            proc = self.mod.run_cli(['claude', '--version'])

        self.assertEqual(proc.returncode, 0)
        self.assertEqual(captured['cmd'], ['/resolved/claude.cmd', '--version'])
        self.assertEqual(captured['kwargs']['encoding'], 'utf-8')
        self.assertEqual(captured['kwargs']['errors'], 'replace')

    def test_parse_job_id_strips_ansi_and_handles_separators(self):
        self.assertEqual(self.mod.parse_job_id('\x1b[32mbackgrounded · abcd1234\x1b[0m\n', ''), 'abcd1234')
        self.assertEqual(self.mod.parse_job_id('', 'backgrounded - ef567890\n'), 'ef567890')

    def test_utf8_bom_config_and_prompt(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / '.git').mkdir()
            (root / '.subagent-skills.toml').write_bytes('\ufeff[claude]\nmodel = "opus"\n'.encode('utf-8'))
            brief = root / 'brief.md'
            brief.write_bytes('\ufeffHello BOM'.encode('utf-8'))
            schema = root / 'schema.json'
            schema.write_bytes('\ufeff{"type": "object"}'.encode('utf-8'))
            with self._clean_env({'XDG_CONFIG_HOME': str(root / 'xdg')}):
                cfg = self.mod.resolve_config(str(root))
                self.assertEqual(cfg['model'], 'opus')
            prompt = self.mod.build_prompt(str(brief), str(schema), append_schema=True)
            self.assertTrue(prompt.startswith('Hello BOM'))
            self.assertIn('"type": "object"', prompt)


if __name__ == '__main__':
    unittest.main()
