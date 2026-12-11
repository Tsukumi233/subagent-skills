#!/usr/bin/env -S uv run --script
# /// script
# requires-python = ">=3.11"
# dependencies = ["websockets>=13"]
# ///
"""Delegate briefs as named threads on the local Codex app-server daemon (`codex agents`).

Usage:
  uv run codex_agent.py start <brief.md> <name> [--cwd DIR] [--model M] [--effort E]
                               [--sandbox MODE] [--rules R.md] [--extra-rules R.md]... [--schema S.json]
      -> starts a new thread and turn; prints thread id (cwd defaults to current directory)
  uv run codex_agent.py fork <thread_id> <brief.md> <name> [--last-turn T] [--cwd DIR] [--model M] [--effort E]
                              [--sandbox MODE] [--rules R.md] [--extra-rules R.md]... [--schema S.json]
      -> forks history up to latest finished turn (or T) into a new thread; source thread is untouched; prints new id
  uv run codex_agent.py send <thread_id> <message.md> [--model M] [--effort E] [--schema S.json]
      -> starts a follow-up turn on an idle thread (preserves thread model/effort unless overridden); prints turn id
  uv run codex_agent.py wait <thread_id> <out.md> [--poll SECONDS] [--timeout SECONDS]
      -> blocks until the latest turn finishes, writes final agent message to <out.md>, exits 0 iff completed (124 on timeout)
  uv run codex_agent.py status <thread_id>
      -> prints JSON summary (id, status, error, durationMs) of the latest turn
  uv run codex_agent.py peek <thread_id> [-n N] [--width W]
      -> prints the last N items of the latest turn (messages, commands + exit codes, file changes)
  uv run codex_agent.py steer <thread_id> <message.md>
      -> injects a message into a running turn (read on next step, no restart)
  uv run codex_agent.py interrupt <thread_id>          (alias: stop)
      -> stops the running turn (resume later with send)
  uv run codex_agent.py list [search] [-n N]
      -> lists recent threads: id, status, model, name
  uv run codex_agent.py models [--cwd DIR]
      -> prints effective configured defaults and models offered by the daemon
  uv run codex_agent.py effort <level> <thread_id>...
      -> updates reasoning effort for subsequent turns on existing thread(s)
  uv run codex_agent.py archive <thread_id>...
      -> archives finished thread(s) from `codex agents` and list (`codex unarchive` restores them)
  uv run codex_agent.py config [--cwd DIR]
      -> prints effective resolved configuration and loaded config/rules files as JSON

Configuration precedence (highest to lowest):
  1. CLI flags (--model, --effort, --sandbox, --rules, --extra-rules)
  2. Env vars (CODEX_AGENT_MODEL, CODEX_AGENT_EFFORT, CODEX_AGENT_SANDBOX,
               CODEX_AGENT_RULES, CODEX_AGENT_EXTRA_RULES, CODEX_CONTROL_SOCK, CODEX_HOME)
  3. Project config (.agents/subagent-skills.toml or .subagent-skills.toml, searched upward to git root)
  4. User config ($XDG_CONFIG_HOME/subagent-skills/config.toml or ~/.config/subagent-skills/config.toml)
  5. Built-in defaults (cwd=os.getcwd(), model/effort from Codex daemon, sandbox=danger-full-access, default_rules.md)

Needs: uv (auto-installs websockets) and a running Codex app-server daemon (`codex app-server daemon version`).
"""

from __future__ import annotations

import argparse
import asyncio
import contextlib
import json
import os
import shutil
import socket
import sys
import time
import tomllib
from collections import deque
from pathlib import Path
from typing import Any

from websockets.asyncio.client import unix_connect
from websockets.client import ClientProtocol
from websockets.exceptions import ConnectionClosed
from websockets.frames import Frame, Opcode
from websockets.http11 import Response
from websockets.uri import parse_uri

HERE = Path(__file__).resolve().parent
DEFAULT_RULES = HERE / 'default_rules.md'
ACTIVE = ('inProgress', 'queued')
SANDBOXES = ('read-only', 'workspace-write', 'danger-full-access')
PROJECT_CONFIG_NAMES = (Path('.agents') / 'subagent-skills.toml', Path('.subagent-skills.toml'))


def codex_home() -> Path:
    return Path(os.environ.get('CODEX_HOME') or '~/.codex').expanduser()


def user_config_path() -> Path:
    xdg = os.environ.get('XDG_CONFIG_HOME')
    base = Path(xdg).expanduser() if xdg else (Path.home() / '.config')
    return base / 'subagent-skills' / 'config.toml'


def find_project_config(start_dir: Path) -> Path | None:
    cur = start_dir.resolve()
    home = Path.home().resolve()
    while True:
        for rel in PROJECT_CONFIG_NAMES:
            candidate = cur / rel
            if candidate.is_file():
                return candidate
        if (cur / '.git').exists() or cur == home or cur.parent == cur:
            return None
        cur = cur.parent


def load_toml_file(path: Path) -> dict[str, Any]:
    try:
        return tomllib.loads(path.read_text(encoding='utf-8-sig'))
    except tomllib.TOMLDecodeError as exc:
        sys.exit(f'invalid TOML in {path}: {exc}')
    except OSError as exc:
        sys.exit(f'failed to read {path}: {exc}')


def _resolve_path(raw: str, base_dir: Path) -> str:
    p = Path(raw).expanduser()
    if not p.is_absolute():
        p = base_dir / p
    return str(p.resolve())


def _as_path_list(value: Any, base_dir: Path) -> list[str]:
    if not value:
        return []
    items = [value] if isinstance(value, str) else list(value)
    return [_resolve_path(str(item), base_dir) for item in items if str(item).strip()]


def _dedupe(items: list[str], exclude: str | None = None) -> list[str]:
    seen: set[str] = set()
    if exclude:
        seen.add(exclude)
    out: list[str] = []
    for item in items:
        if item and item not in seen:
            seen.add(item)
            out.append(item)
    return out


def resolve_config(
    cwd: str | None = None,
    *,
    model: str | None = None,
    effort: str | None = None,
    sandbox: str | None = None,
    rules: str | None = None,
    extra_rules: list[str] | None = None,
) -> dict[str, Any]:
    base_cwd = Path(cwd).expanduser().resolve() if cwd else Path.cwd().resolve()
    config_files: list[str] = []

    resolved_model: str | None = None
    resolved_effort: str | None = None
    resolved_sandbox: str = 'danger-full-access'
    resolved_socket: str | None = None
    base_rules: str | None = str(DEFAULT_RULES) if DEFAULT_RULES.is_file() else None
    accumulated_extra: list[str] = []

    layers: list[Path] = []
    u_cfg = user_config_path()
    if u_cfg.is_file():
        layers.append(u_cfg)
    p_cfg = find_project_config(base_cwd)
    if p_cfg and p_cfg.resolve() != u_cfg.resolve():
        layers.append(p_cfg)

    for cfg_path in layers:
        data = load_toml_file(cfg_path)
        config_files.append(str(cfg_path))
        cfg_dir = cfg_path.parent
        section = data.get('codex') if isinstance(data.get('codex'), dict) else {}

        if 'model' in section:
            resolved_model = str(section['model']).strip() or None
        if 'effort' in section:
            resolved_effort = str(section['effort']).strip() or None
        if 'sandbox' in section and str(section['sandbox']).strip():
            resolved_sandbox = str(section['sandbox']).strip()
        if 'socket' in section and str(section['socket']).strip():
            resolved_socket = _resolve_path(str(section['socket']).strip(), cfg_dir)
        if 'rules' in section:
            raw_r = str(section['rules']).strip()
            base_rules = _resolve_path(raw_r, cfg_dir) if raw_r else None

        accumulated_extra.extend(_as_path_list(data.get('extra_rules'), cfg_dir))
        accumulated_extra.extend(_as_path_list(section.get('extra_rules'), cfg_dir))

    # Environment variable overrides
    if 'CODEX_AGENT_MODEL' in os.environ:
        resolved_model = os.environ['CODEX_AGENT_MODEL'].strip() or None
    if 'CODEX_AGENT_EFFORT' in os.environ:
        resolved_effort = os.environ['CODEX_AGENT_EFFORT'].strip() or None
    if os.environ.get('CODEX_AGENT_SANDBOX', '').strip():
        resolved_sandbox = os.environ['CODEX_AGENT_SANDBOX'].strip()
    if os.environ.get('CODEX_CONTROL_SOCK', '').strip():
        resolved_socket = str(Path(os.environ['CODEX_CONTROL_SOCK']).expanduser())
    if 'CODEX_AGENT_RULES' in os.environ:
        raw_r = os.environ['CODEX_AGENT_RULES'].strip()
        base_rules = _resolve_path(raw_r, base_cwd) if raw_r else None
    if os.environ.get('CODEX_AGENT_EXTRA_RULES', '').strip():
        for part in os.environ['CODEX_AGENT_EXTRA_RULES'].split(os.pathsep):
            if part.strip():
                accumulated_extra.append(_resolve_path(part.strip(), base_cwd))

    # CLI flag overrides
    if model is not None:
        resolved_model = model.strip() or None
    if effort is not None:
        resolved_effort = effort.strip() or None
    if sandbox is not None:
        resolved_sandbox = sandbox
    if rules is not None:
        raw_r = rules.strip()
        if not raw_r:
            # Explicit `--rules ''` gives a clean slate unless `--extra-rules` is also passed on CLI.
            base_rules = None
            accumulated_extra = []
        else:
            base_rules = _resolve_path(raw_r, base_cwd)
    if extra_rules:
        for part in extra_rules:
            if part.strip():
                accumulated_extra.append(_resolve_path(part.strip(), base_cwd))

    if resolved_sandbox not in SANDBOXES:
        sys.exit(f'unknown sandbox mode {resolved_sandbox!r}; expected one of: {", ".join(SANDBOXES)}')

    if not resolved_socket:
        resolved_socket = str(codex_home() / 'app-server-control' / 'app-server-control.sock')

    return {
        'cwd': str(base_cwd),
        'socket': resolved_socket,
        'model': resolved_model,
        'effort': resolved_effort,
        'sandbox': resolved_sandbox,
        'base_rules': base_rules,
        'extra_rules': _dedupe(accumulated_extra, exclude=base_rules),
        'config_files': config_files,
    }


def render_rules(cfg: dict[str, Any], name: str) -> str | None:
    paths: list[str] = []
    if cfg['base_rules']:
        paths.append(cfg['base_rules'])
    paths.extend(cfg['extra_rules'])
    parts: list[str] = []
    for raw in paths:
        p = Path(raw)
        if not p.is_file():
            sys.exit(f'rules file not found: {p}')
        text = p.read_text(encoding='utf-8-sig').replace('{name}', name).strip()
        if text:
            parts.append(text)
    return '\n\n'.join(parts) if parts else None


class Daemon:
    def __init__(self, ws):
        self.ws = ws
        self.next_id = 0
        self.notifications: deque[dict[str, Any]] = deque()

    async def receive(self) -> dict[str, Any]:
        # Responses carry an id and no method; notifications carry a method and no id.
        # Server requests (approvals, user input) carry both and are not expected under approvalPolicy='never'.
        msg = json.loads(await self.ws.recv())
        if 'method' in msg and 'id' not in msg:
            self.notifications.append(msg)
        return msg

    async def call(self, method: str, params: dict[str, Any]) -> dict[str, Any]:
        self.next_id += 1
        rid = self.next_id
        await self.ws.send(json.dumps({'id': rid, 'method': method, 'params': params}))
        while True:
            msg = await self.receive()
            if msg.get('id') == rid and 'method' not in msg:
                if 'error' in msg:
                    raise RuntimeError(f'{method}: {msg["error"]}')
                return msg['result']

    async def until(self, method: str, thread_id: str, timeout: float) -> dict[str, Any]:
        """Return the next `method` notification for `thread_id`; raise TimeoutError after `timeout` seconds."""
        async with asyncio.timeout(timeout):
            while True:
                while self.notifications:
                    msg = self.notifications.popleft()
                    if msg['method'] == method and msg['params'].get('threadId') == thread_id:
                        return msg['params']
                await self.receive()


def _supports_unix_connect() -> bool:
    return sys.platform != 'win32' and hasattr(socket, 'AF_UNIX')


class ProxyWebSocket:
    """Async WebSocket client tunneled through `codex app-server proxy` stdio (used on Windows)."""

    def __init__(self, proc: asyncio.subprocess.Process, proto: ClientProtocol):
        assert proc.stdin is not None and proc.stdout is not None
        self.proc = proc
        self._stdin = proc.stdin
        self._stdout = proc.stdout
        self.proto = proto
        self._events: deque[Any] = deque()
        self._fragments: list[bytes] = []
        self._closed = False

    async def _flush(self) -> None:
        wrote = False
        for data in self.proto.data_to_send():
            if data:
                self._stdin.write(data)
                wrote = True
        if wrote:
            await self._stdin.drain()

    async def _read_stderr(self) -> str:
        if self.proc.stderr is None:
            return ''
        with contextlib.suppress(Exception):
            async with asyncio.timeout(1.0):
                data = await self.proc.stderr.read()
            return data.decode('utf-8', errors='replace').strip()
        return ''

    @classmethod
    async def connect(cls, sock: str, *, handshake_timeout: float = 10.0) -> ProxyWebSocket:
        codex_bin = shutil.which('codex')
        if not codex_bin:
            raise FileNotFoundError('codex executable not found in PATH')
        cmd = [codex_bin, 'app-server', 'proxy']
        if sock:
            cmd.extend(['--sock', sock])
        proc = await asyncio.create_subprocess_exec(
            *cmd,
            stdin=asyncio.subprocess.PIPE,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
        )
        proto = ClientProtocol(parse_uri('ws://localhost/'), max_size=None)
        proto.send_request(proto.connect())
        ws = cls(proc, proto)
        try:
            await ws._flush()
            async with asyncio.timeout(handshake_timeout):
                while True:
                    chunk = await ws._stdout.read(65536)
                    if not chunk:
                        err = await ws._read_stderr()
                        raise OSError(err or 'codex app-server proxy exited before WebSocket handshake')
                    proto.receive_data(chunk)
                    events = proto.events_received()
                    await ws._flush()
                    for idx, ev in enumerate(events):
                        if isinstance(ev, Response):
                            if proto.handshake_exc is not None:
                                raise OSError(f'WebSocket handshake failed: {proto.handshake_exc}') from proto.handshake_exc
                            ws._events.extend(events[idx + 1 :])
                            return ws
        except BaseException:
            await ws.close()
            raise

    async def send(self, text: str) -> None:
        if self._closed:
            raise OSError('Codex app-server proxy connection is closed')
        self.proto.send_text(text.encode('utf-8'))
        await self._flush()

    async def recv(self) -> str:
        while True:
            while self._events:
                ev = self._events.popleft()
                if not isinstance(ev, Frame):
                    continue
                if ev.opcode in (Opcode.TEXT, Opcode.BINARY):
                    self._fragments = [ev.data]
                    if ev.fin:
                        data = b''.join(self._fragments)
                        self._fragments.clear()
                        return data.decode('utf-8', errors='replace')
                elif ev.opcode == Opcode.CONT:
                    if self._fragments:
                        self._fragments.append(ev.data)
                        if ev.fin:
                            data = b''.join(self._fragments)
                            self._fragments.clear()
                            return data.decode('utf-8', errors='replace')
                elif ev.opcode == Opcode.CLOSE:
                    with contextlib.suppress(OSError):
                        await self._flush()
                    raise OSError('Codex app-server proxy connection closed by peer')
                elif ev.opcode in (Opcode.PING, Opcode.PONG):
                    await self._flush()
            chunk = await self._stdout.read(65536)
            if not chunk:
                self.proto.receive_eof()
                raise OSError('Codex app-server proxy connection closed')
            self.proto.receive_data(chunk)
            self._events.extend(self.proto.events_received())
            await self._flush()

    async def close(self) -> None:
        if self._closed:
            return
        self._closed = True
        with contextlib.suppress(Exception):
            self.proto.send_close()
            await self._flush()
        with contextlib.suppress(Exception):
            self._stdin.close()
        if self.proc.returncode is None:
            try:
                await asyncio.wait_for(self.proc.wait(), timeout=0.5)
                return
            except TimeoutError:
                pass
            with contextlib.suppress(ProcessLookupError):
                self.proc.terminate()
            try:
                await asyncio.wait_for(self.proc.wait(), timeout=2.0)
            except TimeoutError:
                with contextlib.suppress(ProcessLookupError):
                    self.proc.kill()
                with contextlib.suppress(Exception):
                    await self.proc.wait()


async def _open_ws(sock: str):
    if _supports_unix_connect():
        try:
            return await unix_connect(sock, uri='ws://localhost/', max_size=None)
        except (NotImplementedError, AttributeError):
            pass
    return await ProxyWebSocket.connect(sock)


async def connect(sock: str, *, exit_on_error: bool = True) -> Daemon:
    try:
        ws = await _open_ws(sock)
    except (OSError, TimeoutError) as exc:
        if not exit_on_error:
            raise
        sys.exit(
            f'failed to connect to Codex app-server daemon at {sock}: {exc}\n'
            'check daemon status with: codex app-server daemon version'
        )
    daemon = Daemon(ws)
    try:
        await daemon.call(
            'initialize',
            {'clientInfo': {'name': 'codex-agent', 'version': '3'}, 'capabilities': {'experimentalApi': True}},
        )
        await ws.send(json.dumps({'method': 'initialized'}))
    except BaseException:
        with contextlib.suppress(Exception):
            await ws.close()
        raise
    return daemon


@contextlib.asynccontextmanager
async def open_daemon(sock: str):
    daemon = await connect(sock)
    try:
        yield daemon
    finally:
        with contextlib.suppress(Exception):
            await daemon.ws.close()


async def recent_turns(daemon: Daemon, thread_id: str, limit: int = 1) -> list[dict[str, Any]]:
    return (
        await daemon.call(
            'thread/turns/list',
            {'threadId': thread_id, 'limit': limit, 'sortDirection': 'desc'},
        )
    )['data']


async def latest_turn(daemon: Daemon, thread_id: str) -> dict[str, Any] | None:
    turns = await recent_turns(daemon, thread_id)
    return turns[0] if turns else None


async def running_turn(daemon: Daemon, thread_id: str) -> dict[str, Any]:
    turn = await latest_turn(daemon, thread_id)
    if not turn or turn['status'] not in ACTIVE:
        sys.exit(f'thread {thread_id} has no running turn; use send for an idle thread')
    return turn


async def run_turn(
    daemon: Daemon,
    thread_id: str,
    message_path: str,
    *,
    model: str | None = None,
    effort: str | None = None,
    schema_path: str | None = None,
) -> str:
    text = Path(message_path).read_text(encoding='utf-8-sig')
    schema = json.loads(Path(schema_path).read_text(encoding='utf-8-sig')) if schema_path else None
    if schema is not None:
        # Some OpenAI-compatible gateways ignore Responses `text.format` / outputSchema, so append
        # an explicit prompt fallback as well.
        text += (
            '\n\nOutput ONLY a single JSON object matching this JSON Schema as your final message, '
            'with no surrounding prose or markdown fences:\n'
            f'```json\n{json.dumps(schema, ensure_ascii=False)}\n```\n'
        )
    params: dict[str, Any] = {
        'threadId': thread_id,
        'input': [{'type': 'text', 'text': text}],
    }
    if model:
        params['model'] = model
    if effort:
        params['effort'] = effort
    if schema is not None:
        params['outputSchema'] = schema
    turn = (await daemon.call('turn/start', params))['turn']
    return turn['id']


def build_thread_params(
    cfg: dict[str, Any],
    *,
    name: str,
    cwd: str | None,
    extra: dict[str, Any] | None = None,
) -> dict[str, Any]:
    params: dict[str, Any] = {
        'sandbox': cfg['sandbox'],
        'approvalPolicy': 'never',
    }
    if cwd:
        params['cwd'] = cwd
    if cfg['model']:
        params['model'] = cfg['model']
    if cfg['effort']:
        params['config'] = {'model_reasoning_effort': cfg['effort']}
    instructions = render_rules(cfg, name)
    if instructions:
        params['developerInstructions'] = instructions
    if extra:
        params.update(extra)
    return params


async def cmd_start(args: argparse.Namespace) -> int:
    cfg = resolve_config(
        args.cwd,
        model=args.model,
        effort=args.effort,
        sandbox=args.sandbox,
        rules=args.rules,
        extra_rules=args.extra_rules,
    )
    params = build_thread_params(cfg, name=args.name, cwd=cfg['cwd'])
    async with open_daemon(cfg['socket']) as daemon:
        thread = (await daemon.call('thread/start', params))['thread']
        await daemon.call('thread/name/set', {'threadId': thread['id'], 'name': args.name})
        await run_turn(
            daemon,
            thread['id'],
            args.brief,
            model=cfg['model'],
            effort=cfg['effort'],
            schema_path=args.schema,
        )
    actual_model = thread.get('model') or cfg['model'] or '(daemon default)'
    effort_note = f" effort={cfg['effort']}" if cfg['effort'] else ''
    print(f"model={actual_model}{effort_note} sandbox={cfg['sandbox']}", file=sys.stderr)
    print(thread['id'])
    return 0


async def cmd_fork(args: argparse.Namespace) -> int:
    cfg = resolve_config(
        args.cwd,
        model=args.model,
        effort=args.effort,
        sandbox=args.sandbox,
        rules=args.rules,
        extra_rules=args.extra_rules,
    )
    fork_cwd = str(Path(args.cwd).expanduser().resolve()) if args.cwd else None
    async with open_daemon(cfg['socket']) as daemon:
        last_turn = args.last_turn
        if not last_turn:
            finished = [t for t in await recent_turns(daemon, args.thread_id, 5) if t['status'] not in ACTIVE]
            if not finished:
                sys.exit(f'thread {args.thread_id} has no finished turn in its last 5; pass --last-turn')
            last_turn = finished[0]['id']
        params = build_thread_params(
            cfg,
            name=args.name,
            cwd=fork_cwd,
            extra={
                'threadId': args.thread_id,
                'lastTurnId': last_turn,
                'excludeTurns': True,
            },
        )
        thread = (await daemon.call('thread/fork', params))['thread']
        await daemon.call('thread/name/set', {'threadId': thread['id'], 'name': args.name})
        await run_turn(
            daemon,
            thread['id'],
            args.brief,
            model=cfg['model'],
            effort=cfg['effort'],
            schema_path=args.schema,
        )
    actual_model = thread.get('model') or cfg['model'] or '(daemon default)'
    effort_note = f" effort={cfg['effort']}" if cfg['effort'] else ''
    print(f"forked {args.thread_id} -> {thread['id']} (model={actual_model}{effort_note})", file=sys.stderr)
    print(thread['id'])
    return 0


async def cmd_send(args: argparse.Namespace) -> int:
    cfg = resolve_config()
    # Preserve the thread's existing model and reasoning effort unless explicitly overridden on the CLI.
    model_override = args.model.strip() or None if args.model is not None else None
    effort_override = args.effort.strip() or None if args.effort is not None else None
    async with open_daemon(cfg['socket']) as daemon:
        await daemon.call('thread/resume', {'threadId': args.thread_id, 'excludeTurns': True})
        turn_id = await run_turn(
            daemon,
            args.thread_id,
            args.message,
            model=model_override,
            effort=effort_override,
            schema_path=args.schema,
        )
    print(turn_id)
    return 0


async def finished_turn(thread_id: str, poll: float, sock: str, timeout: float = 0) -> dict[str, Any] | None:
    deadline = (time.monotonic() + timeout) if timeout and timeout > 0 else None
    while True:
        if deadline is not None and time.monotonic() >= deadline:
            return None
        try:
            daemon = await connect(sock, exit_on_error=False)
            try:
                # Resuming subscribes this connection to the thread's notifications.
                await daemon.call('thread/resume', {'threadId': thread_id, 'excludeTurns': True})
                while True:
                    turn = await latest_turn(daemon, thread_id)
                    if turn and turn['status'] not in ACTIVE:
                        return turn
                    wait_s = poll
                    if deadline is not None:
                        remaining = deadline - time.monotonic()
                        if remaining <= 0:
                            return None
                        wait_s = min(poll, remaining)
                    with contextlib.suppress(TimeoutError):
                        await daemon.until('turn/completed', thread_id, wait_s)
            finally:
                with contextlib.suppress(Exception):
                    await daemon.ws.close()
        except (ConnectionClosed, OSError, TimeoutError):
            sleep_s = poll
            if deadline is not None:
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    return None
                sleep_s = min(poll, remaining)
            await asyncio.sleep(sleep_s)


async def cmd_wait(args: argparse.Namespace) -> int:
    cfg = resolve_config()
    turn = await finished_turn(args.thread_id, args.poll, cfg['socket'], timeout=args.timeout)
    if turn is None:
        print('timeout', file=sys.stderr)
        return 124
    answers = [item['text'] for item in turn.get('items') or [] if item.get('type') == 'agentMessage']
    out_path = Path(args.out)
    out_path.parent.mkdir(parents=True, exist_ok=True)
    out_path.write_text(answers[-1] if answers else '', encoding='utf-8')
    print(turn['status'], turn.get('error') or '')
    return 0 if turn['status'] == 'completed' else 1


async def cmd_status(args: argparse.Namespace) -> int:
    cfg = resolve_config()
    async with open_daemon(cfg['socket']) as daemon:
        turn = await latest_turn(daemon, args.thread_id)
    print(json.dumps({k: turn.get(k) for k in ('id', 'status', 'error', 'durationMs')} if turn else None))
    return 0


def summarize(item: dict[str, Any]) -> str:
    kind = item['type']
    if kind == 'commandExecution':
        return f"$ {item['command']}  -> {item.get('status')} exit={item.get('exitCode')}"
    if kind in ('agentMessage', 'plan'):
        return item['text']
    if kind == 'fileChange':
        return 'files: ' + ', '.join(c.get('path', '?') for c in item.get('changes') or [])
    if kind == 'userMessage':
        return 'user: ' + ' '.join(c.get('text', '') for c in item.get('content') or [])
    if kind == 'reasoning':
        return 'reasoning: ' + ' '.join(item.get('summary') or [])
    return kind


async def cmd_peek(args: argparse.Namespace) -> int:
    cfg = resolve_config()
    async with open_daemon(cfg['socket']) as daemon:
        turn = await latest_turn(daemon, args.thread_id)
        if not turn:
            sys.exit(f'thread {args.thread_id} has no turns yet')
        items = (
            await daemon.call(
                'thread/items/list',
                {'threadId': args.thread_id, 'turnId': turn['id'], 'limit': args.n, 'sortDirection': 'desc'},
            )
        )['data']
    print(f"turn {turn['id']} {turn['status']}")
    for entry in reversed(items):
        text = summarize(entry['item'])
        if len(text) > args.width:
            text = text[: args.width] + '…'
        print(f"- [{entry['item']['type']}] {text}")
    return 0


async def cmd_steer(args: argparse.Namespace) -> int:
    cfg = resolve_config()
    async with open_daemon(cfg['socket']) as daemon:
        turn = await running_turn(daemon, args.thread_id)
        await daemon.call(
            'turn/steer',
            {
                'threadId': args.thread_id,
                'expectedTurnId': turn['id'],
                'input': [{'type': 'text', 'text': Path(args.message).read_text(encoding='utf-8-sig')}],
            },
        )
    print(turn['id'])
    return 0


async def cmd_interrupt(args: argparse.Namespace) -> int:
    cfg = resolve_config()
    async with open_daemon(cfg['socket']) as daemon:
        turn = await running_turn(daemon, args.thread_id)
        await daemon.call('turn/interrupt', {'threadId': args.thread_id, 'turnId': turn['id']})
    print(turn['id'])
    return 0


async def cmd_list(args: argparse.Namespace) -> int:
    cfg = resolve_config()
    async with open_daemon(cfg['socket']) as daemon:
        threads = (
            await daemon.call(
                'thread/list',
                {'searchTerm': args.search, 'limit': args.n, 'sortKey': 'updated_at', 'sortDirection': 'desc'},
            )
        )['data']
    for t in threads:
        st = t.get('status')
        st = st.get('type') if isinstance(st, dict) else st
        label = t.get('name') or (t.get('preview') or '')[:60]
        print(f"{t['id']}  {st or '-':<8} {t.get('model') or '-':<36} {label}")
    return 0


async def cmd_models(args: argparse.Namespace) -> int:
    cfg = resolve_config(args.cwd)
    codex_cfg_path = codex_home() / 'config.toml'
    codex_cfg: dict[str, Any] = {}
    if codex_cfg_path.is_file():
        with contextlib.suppress(tomllib.TOMLDecodeError, OSError):
            codex_cfg = tomllib.loads(codex_cfg_path.read_text(encoding='utf-8-sig'))
    print(
        f"configured: model={cfg['model'] or '(follows config.toml)'} "
        f"effort={cfg['effort'] or '(follows config.toml)'}; "
        f"config.toml: model={codex_cfg.get('model')} effort={codex_cfg.get('model_reasoning_effort')}"
    )
    async with open_daemon(cfg['socket']) as daemon:
        for m in (await daemon.call('model/list', {}))['data']:
            efforts = [e.get('reasoningEffort') for e in m.get('supportedReasoningEfforts', []) if e.get('reasoningEffort')]
            print(f"{m.get('id'):<44} default={m.get('defaultReasoningEffort')}  {'/'.join(efforts)}")
    return 0


async def cmd_effort(args: argparse.Namespace) -> int:
    cfg = resolve_config()
    async with open_daemon(cfg['socket']) as daemon:
        for thread_id in args.thread_ids:
            await daemon.call('thread/resume', {'threadId': thread_id, 'excludeTurns': True})
            await daemon.call('thread/settings/update', {'threadId': thread_id, 'effort': args.effort})
            print(thread_id, args.effort)
    return 0


async def cmd_archive(args: argparse.Namespace) -> int:
    cfg = resolve_config()
    async with open_daemon(cfg['socket']) as daemon:
        for thread_id in args.thread_ids:
            await daemon.call('thread/archive', {'threadId': thread_id})
            print(thread_id)
    return 0


async def cmd_config(args: argparse.Namespace) -> int:
    cfg = resolve_config(args.cwd)
    print(json.dumps(cfg, ensure_ascii=False, indent=2))
    return 0


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description='Control local Codex app-server daemon threads.')
    sub = parser.add_subparsers(dest='cmd', required=True)

    p = sub.add_parser('start', help='Start a new named thread from a brief')
    p.add_argument('brief')
    p.add_argument('name')
    p.add_argument('--cwd')
    p.add_argument('--model')
    p.add_argument('--effort')
    p.add_argument('--sandbox', choices=SANDBOXES)
    p.add_argument('--rules')
    p.add_argument('--extra-rules', action='append')
    p.add_argument('--schema')

    p = sub.add_parser('fork', help='Fork an existing thread into a new named thread')
    p.add_argument('thread_id')
    p.add_argument('brief')
    p.add_argument('name')
    p.add_argument('--last-turn')
    p.add_argument('--cwd')
    p.add_argument('--model')
    p.add_argument('--effort')
    p.add_argument('--sandbox', choices=SANDBOXES)
    p.add_argument('--rules')
    p.add_argument('--extra-rules', action='append')
    p.add_argument('--schema')

    p = sub.add_parser('send', help='Send a follow-up message to an idle thread')
    p.add_argument('thread_id')
    p.add_argument('message')
    p.add_argument('--model')
    p.add_argument('--effort')
    p.add_argument('--schema')

    p = sub.add_parser('wait', help='Wait for the latest turn to finish and save its final message')
    p.add_argument('thread_id')
    p.add_argument('out')
    p.add_argument('--poll', type=float, default=60)
    p.add_argument('--timeout', type=float, default=0)

    p = sub.add_parser('status', help='Print JSON status of the latest turn')
    p.add_argument('thread_id')

    p = sub.add_parser('peek', help='Print recent items of the latest turn')
    p.add_argument('thread_id')
    p.add_argument('-n', type=int, default=15)
    p.add_argument('--width', type=int, default=300)

    p = sub.add_parser('steer', help='Inject a message into the currently running turn')
    p.add_argument('thread_id')
    p.add_argument('message')

    p = sub.add_parser('interrupt', aliases=['stop'], help='Stop the currently running turn')
    p.add_argument('thread_id')

    p = sub.add_parser('list', help='List recent threads')
    p.add_argument('search', nargs='?')
    p.add_argument('-n', type=int, default=20)

    p = sub.add_parser('models', help='List models offered by the daemon')
    p.add_argument('--cwd')

    p = sub.add_parser('effort', help='Update default reasoning effort for subsequent turns')
    p.add_argument('effort')
    p.add_argument('thread_ids', nargs='+')

    p = sub.add_parser('archive', help='Archive finished thread(s)')
    p.add_argument('thread_ids', nargs='+')

    p = sub.add_parser('config', help='Print effective resolved configuration as JSON')
    p.add_argument('--cwd')

    return parser


def _configure_stdio() -> None:
    for stream in (sys.stdout, sys.stderr):
        if hasattr(stream, 'reconfigure'):
            with contextlib.suppress(Exception):
                stream.reconfigure(encoding='utf-8', errors='replace')


def main() -> None:
    _configure_stdio()
    parser = build_parser()
    args = parser.parse_args()
    commands = {
        'start': cmd_start,
        'fork': cmd_fork,
        'send': cmd_send,
        'wait': cmd_wait,
        'status': cmd_status,
        'peek': cmd_peek,
        'steer': cmd_steer,
        'interrupt': cmd_interrupt,
        'stop': cmd_interrupt,
        'list': cmd_list,
        'models': cmd_models,
        'effort': cmd_effort,
        'archive': cmd_archive,
        'config': cmd_config,
    }
    sys.exit(asyncio.run(commands[args.cmd](args)) or 0)


if __name__ == '__main__':
    main()
