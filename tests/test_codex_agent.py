"""Unit tests for skills/codex-agent/scripts/codex_agent.py."""

from __future__ import annotations

import asyncio
import importlib.util
import io
import json
import os
import sys
import tempfile
import unittest
from contextlib import redirect_stdout
from pathlib import Path
from unittest import mock

SCRIPT_PATH = Path(__file__).resolve().parents[1] / 'skills' / 'codex-agent' / 'scripts' / 'codex_agent.py'


def _load_module():
    if sys.version_info < (3, 11):
        raise unittest.SkipTest('codex_agent.py requires Python 3.11+ (run via uv run)')
    try:
        import websockets  # noqa: F401
    except ImportError:
        raise unittest.SkipTest('websockets not installed in this interpreter (run via uv run --with websockets)')
    spec = importlib.util.spec_from_file_location('codex_agent', SCRIPT_PATH)
    mod = importlib.util.module_from_spec(spec)
    assert spec and spec.loader
    spec.loader.exec_module(mod)
    return mod


class FakeDaemon:
    def __init__(self, responses: dict[str, list]):
        self.responses = {k: list(v) for k, v in responses.items()}
        self.calls: list[tuple[str, dict]] = []
        self.ws = mock.AsyncMock()

    async def call(self, method: str, params: dict):
        self.calls.append((method, params))
        queue = self.responses.get(method)
        if not queue:
            return {}
        return queue.pop(0)


class CodexAgentTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.mod = _load_module()

    def _clean_env(self, extra: dict[str, str] | None = None):
        env = {k: v for k, v in os.environ.items() if not k.startswith(('CODEX_', 'XDG_CONFIG_HOME'))}
        if extra:
            env.update(extra)
        return mock.patch.dict(os.environ, env, clear=True)

    def test_default_config_has_no_hardcoded_model(self):
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            (tmp_path / '.git').mkdir()
            with self._clean_env({'XDG_CONFIG_HOME': str(tmp_path / 'xdg'), 'CODEX_HOME': str(tmp_path / 'codex')}):
                cfg = self.mod.resolve_config(str(tmp_path))
        self.assertEqual(cfg['cwd'], str(tmp_path.resolve()))
        self.assertIsNone(cfg['model'])
        self.assertIsNone(cfg['effort'])
        self.assertEqual(cfg['sandbox'], 'danger-full-access')
        self.assertEqual(cfg['socket'], str(tmp_path / 'codex' / 'app-server-control' / 'app-server-control.sock'))
        self.assertTrue(cfg['base_rules'].endswith('default_rules.md'))
        self.assertEqual(cfg['extra_rules'], [])

    def test_four_layer_precedence_and_upward_project_discovery(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            xdg = root / 'xdg'
            user_cfg_dir = xdg / 'subagent-skills'
            user_cfg_dir.mkdir(parents=True)
            (user_cfg_dir / 'user-rule.md').write_text('USER RULE for {name}', encoding='utf-8')
            (user_cfg_dir / 'config.toml').write_text(
                'extra_rules = ["user-rule.md"]\n\n'
                '[codex]\n'
                'model = "user-model"\n'
                'effort = "medium"\n'
                'sandbox = "workspace-write"\n',
                encoding='utf-8',
            )

            repo = root / 'repo'
            (repo / '.git').mkdir(parents=True)
            (repo / '.agents').mkdir()
            (repo / 'proj-rule.md').write_text('PROJ RULE for {name}', encoding='utf-8')
            (repo / '.agents' / 'subagent-skills.toml').write_text(
                'extra_rules = ["../proj-rule.md"]\n\n'
                '[codex]\n'
                'model = "proj-model"\n'
                'effort = "high"\n',
                encoding='utf-8',
            )
            nested = repo / 'pkg' / 'sub'
            nested.mkdir(parents=True)

            with self._clean_env({'XDG_CONFIG_HOME': str(xdg)}):
                cfg = self.mod.resolve_config(str(nested))
                self.assertEqual(cfg['model'], 'proj-model')
                self.assertEqual(cfg['effort'], 'high')
                self.assertEqual(cfg['sandbox'], 'workspace-write')
                self.assertEqual(len(cfg['extra_rules']), 2)
                rendered = self.mod.render_rules(cfg, 't-1')
                self.assertIn('USER RULE for t-1', rendered)
                self.assertIn('PROJ RULE for t-1', rendered)
                self.assertIn('thread `t-1`', rendered)

                # Env overrides project config
                with mock.patch.dict(os.environ, {'CODEX_AGENT_MODEL': 'env-model', 'CODEX_AGENT_EFFORT': 'xhigh'}):
                    cfg_env = self.mod.resolve_config(str(nested))
                    self.assertEqual(cfg_env['model'], 'env-model')
                    self.assertEqual(cfg_env['effort'], 'xhigh')

                    # CLI overrides env
                    cfg_cli = self.mod.resolve_config(str(nested), model='cli-model', effort='low')
                    self.assertEqual(cfg_cli['model'], 'cli-model')
                    self.assertEqual(cfg_cli['effort'], 'low')

                # Explicit `--rules ''` yields a clean slate
                cfg_clean = self.mod.resolve_config(str(nested), rules='')
                self.assertIsNone(cfg_clean['base_rules'])
                self.assertEqual(cfg_clean['extra_rules'], [])
                self.assertIsNone(self.mod.render_rules(cfg_clean, 'q'))

    def test_start_omits_unset_model_and_effort(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / '.git').mkdir()
            brief = root / 'brief.md'
            brief.write_text('Inspect files', encoding='utf-8')
            fake = FakeDaemon({
                'thread/start': [{'thread': {'id': 'thr_123', 'model': 'daemon-model'}}],
                'thread/name/set': [{}],
                'turn/start': [{'turn': {'id': 'turn_1'}}],
            })

            @self.mod.contextlib.asynccontextmanager
            async def fake_open(_sock):
                yield fake

            args = self.mod.build_parser().parse_args(['start', str(brief), 'smoke', '--cwd', str(root)])
            out = io.StringIO()
            with (
                self._clean_env({'XDG_CONFIG_HOME': str(root / 'xdg')}),
                mock.patch.object(self.mod, 'open_daemon', fake_open),
                redirect_stdout(out),
            ):
                rc = asyncio.run(self.mod.cmd_start(args))

            self.assertEqual(rc, 0)
            self.assertEqual(out.getvalue().strip(), 'thr_123')
            start_method, start_params = fake.calls[0]
            self.assertEqual(start_method, 'thread/start')
            self.assertNotIn('model', start_params)
            self.assertNotIn('config', start_params)
            self.assertEqual(start_params['cwd'], str(root.resolve()))
            turn_method, turn_params = fake.calls[2]
            self.assertEqual(turn_method, 'turn/start')
            self.assertNotIn('model', turn_params)
            self.assertNotIn('effort', turn_params)

    def test_send_preserves_thread_model_unless_overridden(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / '.git').mkdir()
            (root / '.subagent-skills.toml').write_text('[codex]\nmodel = "pinned-model"\neffort = "high"\n', encoding='utf-8')
            msg = root / 'msg.md'
            msg.write_text('Follow up', encoding='utf-8')
            fake = FakeDaemon({
                'thread/resume': [{}],
                'turn/start': [{'turn': {'id': 'turn_2'}}],
            })

            @self.mod.contextlib.asynccontextmanager
            async def fake_open(_sock):
                yield fake

            args = self.mod.build_parser().parse_args(['send', 'thr_123', str(msg)])
            prev_cwd = os.getcwd()
            os.chdir(root)
            try:
                with (
                    self._clean_env({'XDG_CONFIG_HOME': str(root / 'xdg')}),
                    mock.patch.object(self.mod, 'open_daemon', fake_open),
                    redirect_stdout(io.StringIO()),
                ):
                    asyncio.run(self.mod.cmd_send(args))
            finally:
                os.chdir(prev_cwd)

            _, turn_params = fake.calls[1]
            self.assertNotIn('model', turn_params)
            self.assertNotIn('effort', turn_params)

            # Now pass explicit overrides
            fake2 = FakeDaemon({'thread/resume': [{}], 'turn/start': [{'turn': {'id': 'turn_3'}}]})

            @self.mod.contextlib.asynccontextmanager
            async def fake_open2(_sock):
                yield fake2

            args2 = self.mod.build_parser().parse_args(['send', 'thr_123', str(msg), '--model', 'm2', '--effort', 'xhigh'])
            with (
                self._clean_env({'XDG_CONFIG_HOME': str(root / 'xdg')}),
                mock.patch.object(self.mod, 'open_daemon', fake_open2),
                redirect_stdout(io.StringIO()),
            ):
                asyncio.run(self.mod.cmd_send(args2))

            _, turn_params2 = fake2.calls[1]
            self.assertEqual(turn_params2['model'], 'm2')
            self.assertEqual(turn_params2['effort'], 'xhigh')

    def test_models_handles_missing_codex_config_toml(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            fake = FakeDaemon({
                'model/list': [{
                    'data': [{
                        'id': 'gpt-5.4',
                        'defaultReasoningEffort': 'medium',
                        'supportedReasoningEfforts': [{'reasoningEffort': 'low'}, {'reasoningEffort': 'high'}],
                    }]
                }]
            })

            @self.mod.contextlib.asynccontextmanager
            async def fake_open(_sock):
                yield fake

            args = self.mod.build_parser().parse_args(['models', '--cwd', str(root)])
            out = io.StringIO()
            with (
                self._clean_env({'XDG_CONFIG_HOME': str(root / 'xdg'), 'CODEX_HOME': str(root / 'missing-codex')}),
                mock.patch.object(self.mod, 'open_daemon', fake_open),
                redirect_stdout(out),
            ):
                rc = asyncio.run(self.mod.cmd_models(args))

            self.assertEqual(rc, 0)
            text = out.getvalue()
            self.assertIn('(follows config.toml)', text)
            self.assertIn('gpt-5.4', text)
            self.assertIn('low/high', text)

    def test_config_command_prints_valid_json(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / '.git').mkdir()
            args = self.mod.build_parser().parse_args(['config', '--cwd', str(root)])
            out = io.StringIO()
            with self._clean_env({'XDG_CONFIG_HOME': str(root / 'xdg')}), redirect_stdout(out):
                rc = asyncio.run(self.mod.cmd_config(args))
            self.assertEqual(rc, 0)
            parsed = json.loads(out.getvalue())
            self.assertEqual(parsed['cwd'], str(root.resolve()))

    def test_utf8_bom_config_and_rules(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / '.git').mkdir()
            (root / 'r.md').write_bytes('\ufeffBOM RULE for {name}'.encode('utf-8'))
            (root / '.subagent-skills.toml').write_bytes(
                '\ufeff[codex]\nmodel = "bom-model"\nextra_rules = ["r.md"]\n'.encode('utf-8')
            )
            with self._clean_env({'XDG_CONFIG_HOME': str(root / 'xdg')}):
                cfg = self.mod.resolve_config(str(root))
                self.assertEqual(cfg['model'], 'bom-model')
                rendered = self.mod.render_rules(cfg, 't-bom')
                self.assertIn('BOM RULE for t-bom', rendered)
                self.assertNotIn('\ufeff', rendered)

    def test_open_ws_uses_proxy_when_unix_connect_unavailable(self):
        sentinel = object()

        async def fake_proxy_connect(sock: str):
            return (sentinel, sock)

        with (
            mock.patch.object(self.mod, '_supports_unix_connect', return_value=False),
            mock.patch.object(self.mod.ProxyWebSocket, 'connect', side_effect=fake_proxy_connect),
        ):
            res = asyncio.run(self.mod._open_ws('/tmp/test.sock'))
        self.assertEqual(res, (sentinel, '/tmp/test.sock'))

        async def boom_unix(*_args, **_kwargs):
            raise NotImplementedError

        with (
            mock.patch.object(self.mod, '_supports_unix_connect', return_value=True),
            mock.patch.object(self.mod, 'unix_connect', side_effect=boom_unix),
            mock.patch.object(self.mod.ProxyWebSocket, 'connect', side_effect=fake_proxy_connect),
        ):
            res2 = asyncio.run(self.mod._open_ws('/tmp/test2.sock'))
        self.assertEqual(res2, (sentinel, '/tmp/test2.sock'))

    def test_proxy_websocket_handshake_coalesced_and_fragmented_frames(self):
        from websockets.frames import Frame, Opcode
        from websockets.server import ServerProtocol

        async def exercise():
            server = ServerProtocol(max_size=None)
            server_to_client = asyncio.StreamReader()
            received_on_server: list[str] = []

            class FakeStdin:
                def __init__(self):
                    self.closed = False

                def write(self, data: bytes):
                    server.receive_data(data)
                    for ev in server.events_received():
                        if hasattr(ev, 'path'):
                            server.send_response(server.accept(ev))
                            # Coalesce a notification frame into the same chunk as the HTTP 101 response.
                            server.send_text(json.dumps({'method': 'early/notify', 'params': {'n': 1}}).encode('utf-8'))
                            # Also send a ping and a fragmented message immediately after.
                            server.send_ping(b'hi')
                            server.send_frame(Frame(Opcode.TEXT, b'{"part":', fin=False))
                            server.send_frame(Frame(Opcode.CONT, b'"ok"}', fin=True))
                        elif isinstance(ev, Frame) and ev.opcode == Opcode.TEXT:
                            received_on_server.append(ev.data.decode('utf-8'))
                            server.send_text(json.dumps({'echo': json.loads(ev.data.decode('utf-8'))}).encode('utf-8'))
                    for out in server.data_to_send():
                        if out:
                            server_to_client.feed_data(out)

                async def drain(self):
                    return None

                def close(self):
                    self.closed = True
                    server_to_client.feed_eof()

            class FakeProc:
                def __init__(self):
                    self.stdin = FakeStdin()
                    self.stdout = server_to_client
                    self.stderr = asyncio.StreamReader()
                    self.stderr.feed_eof()
                    self.returncode = None

                def terminate(self):
                    self.returncode = 0

                def kill(self):
                    self.returncode = -9

                async def wait(self):
                    self.returncode = 0
                    return 0

            fake_proc = FakeProc()

            async def fake_create_subproc(*_cmd, **_kwargs):
                return fake_proc

            with (
                mock.patch.object(self.mod.shutil, 'which', return_value='codex'),
                mock.patch.object(asyncio, 'create_subprocess_exec', side_effect=fake_create_subproc),
            ):
                ws = await self.mod.ProxyWebSocket.connect('/tmp/mock.sock')
                msg1 = json.loads(await ws.recv())
                msg2 = json.loads(await ws.recv())
                await ws.send(json.dumps({'id': 7}))
                msg3 = json.loads(await ws.recv())
                await ws.close()
                return msg1, msg2, msg3, received_on_server, fake_proc.stdin.closed

        m1, m2, m3, received_on_server, stdin_closed = asyncio.run(exercise())
        self.assertEqual(m1, {'method': 'early/notify', 'params': {'n': 1}})
        self.assertEqual(m2, {'part': 'ok'})
        self.assertEqual(m3, {'echo': {'id': 7}})
        self.assertEqual(received_on_server, ['{"id": 7}'])
        self.assertTrue(stdin_closed)


if __name__ == '__main__':
    unittest.main()
