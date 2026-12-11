#!/usr/bin/env python3
"""Delegate briefs to local Claude Code as named background sessions or headless runs.

Background mode (visible in `claude agents`, attachable via `claude attach <id>`):
  python3 claude_agent.py start <brief.md> <name> [--cli BIN] [--config-dir DIR] [--cwd DIR]
                                [--model M] [--effort E] [--sandbox MODE]
                                [--rules R.md] [--extra-rules R.md]... [--schema S.json]
                                [--worktree [NAME]] [--add-dir DIR]... [--tools TOOLS]
      -> prints the 8-char job id (cwd defaults to current directory)
  python3 claude_agent.py fork <id> <brief.md> <name> [--cli BIN] [--config-dir DIR] [--cwd DIR]
                               [--model M] [--effort E] [--sandbox MODE]
                               [--rules R.md] [--extra-rules R.md]... [--schema S.json]
                               [--worktree [NAME]] [--add-dir DIR]...
      -> forks from an existing session into a new background session; source session is untouched; prints new job id
  python3 claude_agent.py send <id> <message.md> [--cli BIN] [--config-dir DIR]
                               [--model M] [--effort E] [--schema S.json]
      -> continues an idle/stopped background session in-place (stops idle process first, resumes with saved flags);
         if --model or --effort is passed, forks into a new session with the new flags and prints the new id
  python3 claude_agent.py wait <id> <out.md> [--cli BIN] [--config-dir DIR] [--poll SECONDS] [--timeout SECONDS]
      -> polls state.json until the turn reaches a terminal state (with transcript fallback),
         writes the last assistant reply to <out.md>, exits 0 iff state == done (2 if blocked, 124 on timeout)
  python3 claude_agent.py status <id> [--cli BIN] [--config-dir DIR]
      -> prints JSON summary (id, session_id, name, state, tempo, alive, model, cwd, updated_at, last_terminal_at, detail)
  python3 claude_agent.py peek <id> [-n N] [--width W] [--include-thinking] [--cli BIN] [--config-dir DIR]
      -> prints the last N structured events (user/assistant/tool_use/tool_result) from the session transcript JSONL
  python3 claude_agent.py logs <id> [--raw] [--tail N] [--cli BIN] [--config-dir DIR]
      -> prints recent terminal output from `<cli> logs <id>` (ANSI stripped by default)
  python3 claude_agent.py stop <id>... [--cli BIN] [--config-dir DIR]         (alias: interrupt)
      -> stops running background session(s); conversation history is preserved for later send/attach
  python3 claude_agent.py rm <id>... [--cli BIN] [--config-dir DIR]           (alias: archive)
      -> stops (if needed) and removes background session(s) from `<cli> agents` list (history kept in --resume)
  python3 claude_agent.py list [search] [-n N] [--cli BIN] [--config-dir DIR]
      -> lists recent background sessions: id, state(alive), model, updated_at, name

Headless mode (`-p`, returns structured JSON directly, does not enter `<cli> agents`):
  python3 claude_agent.py ask <brief.md> <out.md> [--cli BIN] [--config-dir DIR] [--cwd DIR] [--name NAME]
                              [--model M] [--effort E] [--sandbox MODE]
                              [--rules R.md] [--extra-rules R.md]... [--schema S.json]
                              [--resume SESSION_ID] [--fork-session] [--max-budget-usd USD]
                              [--no-persist] [--add-dir DIR]... [--tools TOOLS]
      -> runs one headless turn, writes final answer (or structured JSON) to <out.md>, prints metadata JSON

Inspection:
  python3 claude_agent.py config [--cli BIN] [--config-dir DIR] [--cwd DIR]
      -> prints effective resolved configuration and loaded config/rules files as JSON

Configuration precedence (highest to lowest):
  1. CLI flags (--cli, --config-dir, --model, --effort, --sandbox, --rules, --extra-rules)
  2. Env vars (CLAUDE_AGENT_CLI, CLAUDE_AGENT_CONFIG_DIR / CLAUDE_CONFIG_DIR, CLAUDE_AGENT_MODEL,
               CLAUDE_AGENT_EFFORT, CLAUDE_AGENT_SANDBOX, CLAUDE_AGENT_RULES, CLAUDE_AGENT_EXTRA_RULES)
  3. Project config (.agents/subagent-skills.toml or .subagent-skills.toml, searched upward to git root)
  4. User config ($XDG_CONFIG_HOME/subagent-skills/config.toml or ~/.config/subagent-skills/config.toml)
  5. Built-in defaults (cli=claude, cwd=os.getcwd(), model/effort from Claude Code default,
                        sandbox=danger-full-access for start/fork and read-only for ask, default_rules.md)
"""

from __future__ import annotations

import argparse
import contextlib
import json
import os
import re
import shutil
import subprocess
import sys
import time
from pathlib import Path
from typing import Any

try:
    import tomllib  # Python 3.11+
except ModuleNotFoundError:
    tomllib = None  # type: ignore[assignment]

HERE = Path(__file__).resolve().parent
DEFAULT_RULES = HERE / 'default_rules.md'
SANDBOXES = ('read-only', 'workspace-write', 'danger-full-access')
PROJECT_CONFIG_NAMES = (Path('.agents') / 'subagent-skills.toml', Path('.subagent-skills.toml'))

TERMINAL_STATES = {'done', 'failed', 'error', 'stopped', 'exited', 'crashed'}
BLOCKED_STATES = {'blocked', 'waiting_input', 'needs_approval'}
ACTIVE_STATES = {'starting', 'working', 'running', 'queued'}
ANSI_RE = re.compile(r'\x1b(?:[@-Z\\-_]|\[[0-?]*[ -/]*[@-~]|\][^\x07\x1b]*(?:\x07|\x1b\\))')
JOB_ID_RE = re.compile(r'backgrounded\s*[·•\-]\s*([0-9a-f]{8})\b')
READ_ONLY_TOOLS = ('Edit', 'Write', 'NotebookEdit')
READ_ONLY_NOTE = (
    '[Read-only mode] Edit, Write, and NotebookEdit are disabled. '
    'Do not modify, create, or delete files in the workspace via Bash '
    '(unless the brief explicitly specifies a report output path). '
    'Perform read-only inspection and analysis only.'
)


def _strip_toml_comment(line: str) -> str:
    in_double = False
    in_single = False
    escaped = False
    for i, ch in enumerate(line):
        if in_double:
            if escaped:
                escaped = False
            elif ch == '\\':
                escaped = True
            elif ch == '"':
                in_double = False
        elif in_single:
            if ch == "'":
                in_single = False
        else:
            if ch == '"':
                in_double = True
            elif ch == "'":
                in_single = True
            elif ch == '#':
                return line[:i]
    return line


def _parse_toml_scalar(raw: str, path: Path) -> Any:
    s = raw.strip()
    if s == 'true':
        return True
    if s == 'false':
        return False
    if len(s) >= 2 and s[0] == '"' and s[-1] == '"':
        return json.loads(s)
    if len(s) >= 2 and s[0] == "'" and s[-1] == "'":
        return s[1:-1]
    if s.startswith('[') and s.endswith(']'):
        inner = s[1:-1].strip()
        if not inner:
            return []
        items: list[Any] = []
        buf: list[str] = []
        in_double = False
        in_single = False
        escaped = False
        for ch in inner:
            if in_double:
                buf.append(ch)
                if escaped:
                    escaped = False
                elif ch == '\\':
                    escaped = True
                elif ch == '"':
                    in_double = False
            elif in_single:
                buf.append(ch)
                if ch == "'":
                    in_single = False
            else:
                if ch == '"':
                    in_double = True
                    buf.append(ch)
                elif ch == "'":
                    in_single = True
                    buf.append(ch)
                elif ch == ',':
                    token = ''.join(buf).strip()
                    if token:
                        items.append(_parse_toml_scalar(token, path))
                    buf = []
                else:
                    buf.append(ch)
        tail = ''.join(buf).strip()
        if tail:
            items.append(_parse_toml_scalar(tail, path))
        return items
    raise ValueError(f'unsupported TOML value {raw!r} in {path}')


def _parse_toml_fallback(text: str, path: Path) -> dict[str, Any]:
    """Minimal TOML parser for Python 3.9-3.10 supporting [tables], strings, booleans, and string arrays."""
    root: dict[str, Any] = {}
    current: dict[str, Any] = root
    lines = text.splitlines()
    i = 0
    while i < len(lines):
        line = _strip_toml_comment(lines[i]).strip()
        i += 1
        if not line:
            continue
        if line.startswith('[') and line.endswith(']') and not line.startswith('[['):
            name = line[1:-1].strip()
            if name not in root or not isinstance(root[name], dict):
                root[name] = {}
            current = root[name]
            continue
        if '=' not in line:
            raise ValueError(f'invalid TOML line {line!r} in {path}')
        key, val = line.split('=', 1)
        key = key.strip().strip('"').strip("'")
        val = val.strip()
        while val.startswith('[') and not val.endswith(']') and i < len(lines):
            val += ' ' + _strip_toml_comment(lines[i]).strip()
            i += 1
        current[key] = _parse_toml_scalar(val, path)
    return root


def load_toml_file(path: Path) -> dict[str, Any]:
    try:
        text = path.read_text(encoding='utf-8-sig')
    except OSError as exc:
        sys.exit(f'failed to read {path}: {exc}')
    if tomllib is not None:
        try:
            return tomllib.loads(text)
        except Exception as exc:
            sys.exit(f'invalid TOML in {path}: {exc}')
    try:
        return _parse_toml_fallback(text, path)
    except Exception as exc:
        sys.exit(f'invalid TOML in {path}: {exc}')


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


def detect_config_dir(cli: str) -> Path:
    base = re.split(r'[/\\]', cli.rstrip('/\\'))[-1]
    lower = base.lower()
    for ext in ('.exe', '.cmd', '.bat', '.ps1'):
        if lower.endswith(ext):
            base = base[: -len(ext)]
            break
    if base and base.lower() != 'claude':
        candidate = Path.home() / f'.{base}'
        if candidate.is_dir():
            return candidate
    return Path.home() / '.claude'


def resolve_config(
    cwd: str | None = None,
    *,
    cli: str | None = None,
    config_dir_override: str | None = None,
    model: str | None = None,
    effort: str | None = None,
    sandbox: str | None = None,
    default_sandbox: str = 'danger-full-access',
    rules: str | None = None,
    extra_rules: list[str] | None = None,
) -> dict[str, Any]:
    base_cwd = Path(cwd).expanduser().resolve() if cwd else Path.cwd().resolve()
    config_files: list[str] = []

    resolved_cli = 'claude'
    explicit_config_dir: str | None = None
    export_config_dir = False
    resolved_model: str | None = None
    resolved_effort: str | None = None
    resolved_sandbox: str = default_sandbox
    sandbox_from_config = False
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
        section = data.get('claude') if isinstance(data.get('claude'), dict) else {}

        if 'cli' in section and str(section['cli']).strip():
            resolved_cli = str(section['cli']).strip()
        if 'config_dir' in section:
            raw_cd = str(section['config_dir']).strip()
            explicit_config_dir = _resolve_path(raw_cd, cfg_dir) if raw_cd else None
            export_config_dir = bool(explicit_config_dir)
        if 'model' in section:
            resolved_model = str(section['model']).strip() or None
        if 'effort' in section:
            resolved_effort = str(section['effort']).strip() or None
        if 'sandbox' in section and str(section['sandbox']).strip():
            resolved_sandbox = str(section['sandbox']).strip()
            sandbox_from_config = True
        if 'rules' in section:
            raw_r = str(section['rules']).strip()
            base_rules = _resolve_path(raw_r, cfg_dir) if raw_r else None

        accumulated_extra.extend(_as_path_list(data.get('extra_rules'), cfg_dir))
        accumulated_extra.extend(_as_path_list(section.get('extra_rules'), cfg_dir))

    # For headless `ask`, keep read-only as default unless overridden on CLI or env.
    if default_sandbox == 'read-only' and sandbox_from_config:
        resolved_sandbox = default_sandbox

    # Environment variable overrides
    if os.environ.get('CLAUDE_AGENT_CLI', '').strip():
        resolved_cli = os.environ['CLAUDE_AGENT_CLI'].strip()
    if os.environ.get('CLAUDE_CONFIG_DIR', '').strip():
        explicit_config_dir = str(Path(os.environ['CLAUDE_CONFIG_DIR']).expanduser().resolve())
        export_config_dir = False  # already in environment
    if os.environ.get('CLAUDE_AGENT_CONFIG_DIR', '').strip():
        explicit_config_dir = str(Path(os.environ['CLAUDE_AGENT_CONFIG_DIR']).expanduser().resolve())
        export_config_dir = True
    if 'CLAUDE_AGENT_MODEL' in os.environ:
        resolved_model = os.environ['CLAUDE_AGENT_MODEL'].strip() or None
    if 'CLAUDE_AGENT_EFFORT' in os.environ:
        resolved_effort = os.environ['CLAUDE_AGENT_EFFORT'].strip() or None
    if os.environ.get('CLAUDE_AGENT_SANDBOX', '').strip():
        resolved_sandbox = os.environ['CLAUDE_AGENT_SANDBOX'].strip()
    if 'CLAUDE_AGENT_RULES' in os.environ:
        raw_r = os.environ['CLAUDE_AGENT_RULES'].strip()
        base_rules = _resolve_path(raw_r, base_cwd) if raw_r else None
    if os.environ.get('CLAUDE_AGENT_EXTRA_RULES', '').strip():
        for part in os.environ['CLAUDE_AGENT_EXTRA_RULES'].split(os.pathsep):
            if part.strip():
                accumulated_extra.append(_resolve_path(part.strip(), base_cwd))

    # CLI flag overrides
    if cli is not None and cli.strip():
        resolved_cli = cli.strip()
    if config_dir_override is not None and config_dir_override.strip():
        explicit_config_dir = str(Path(config_dir_override).expanduser().resolve())
        export_config_dir = True
    if model is not None:
        resolved_model = model.strip() or None
    if effort is not None:
        resolved_effort = effort.strip() or None
    if sandbox is not None:
        resolved_sandbox = sandbox
    if rules is not None:
        raw_r = rules.strip()
        if not raw_r:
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

    resolved_config_dir = Path(explicit_config_dir) if explicit_config_dir else detect_config_dir(resolved_cli)

    return {
        'cwd': str(base_cwd),
        'cli': resolved_cli,
        'config_dir': str(resolved_config_dir),
        'export_config_dir': export_config_dir,
        'model': resolved_model,
        'effort': resolved_effort,
        'sandbox': resolved_sandbox,
        'base_rules': base_rules,
        'extra_rules': _dedupe(accumulated_extra, exclude=base_rules),
        'config_files': config_files,
    }


def job_dir(cfg_dir: Path, job_id: str) -> Path:
    return cfg_dir / 'jobs' / job_id


def state_path(cfg_dir: Path, job_id: str) -> Path:
    return job_dir(cfg_dir, job_id) / 'state.json'


def read_json(path: Path) -> dict[str, Any] | None:
    try:
        return json.loads(path.read_text(encoding='utf-8'))
    except (FileNotFoundError, json.JSONDecodeError, OSError):
        return None


def read_roster(cfg_dir: Path) -> dict[str, Any]:
    data = read_json(cfg_dir / 'daemon' / 'roster.json')
    return data.get('workers', {}) if isinstance(data, dict) else {}


def _pid_alive_windows(pid: int) -> bool:
    import ctypes

    process_query_limited_information = 0x1000
    still_active = 259
    error_access_denied = 5

    kernel32 = ctypes.WinDLL('kernel32', use_last_error=True)
    kernel32.OpenProcess.argtypes = [ctypes.c_uint32, ctypes.c_int, ctypes.c_uint32]
    kernel32.OpenProcess.restype = ctypes.c_void_p
    kernel32.GetExitCodeProcess.argtypes = [ctypes.c_void_p, ctypes.POINTER(ctypes.c_uint32)]
    kernel32.GetExitCodeProcess.restype = ctypes.c_int
    kernel32.CloseHandle.argtypes = [ctypes.c_void_p]
    kernel32.CloseHandle.restype = ctypes.c_int

    handle = kernel32.OpenProcess(process_query_limited_information, 0, int(pid))
    if not handle:
        return ctypes.get_last_error() == error_access_denied
    try:
        exit_code = ctypes.c_uint32()
        if not kernel32.GetExitCodeProcess(handle, ctypes.byref(exit_code)):
            return False
        return exit_code.value == still_active
    finally:
        kernel32.CloseHandle(handle)


def pid_alive(pid: int | None) -> bool:
    if not pid or pid <= 0:
        return False
    if sys.platform == 'win32':
        return _pid_alive_windows(pid)
    try:
        os.kill(pid, 0)
        return True
    except PermissionError:
        return True
    except OSError:
        return False


def is_job_alive(cfg_dir: Path, job_id: str) -> bool:
    worker = read_roster(cfg_dir).get(job_id)
    return bool(worker and pid_alive(worker.get('pid')))


def resolve_job_id(cfg_dir: Path, ref: str) -> tuple[str, dict[str, Any]]:
    """Resolve an 8-char job id, full session UUID, or unique name substring."""
    jobs_root = cfg_dir / 'jobs'
    if not jobs_root.exists():
        sys.exit(f'no jobs directory found under {jobs_root}')

    direct = read_json(jobs_root / ref / 'state.json')
    if direct is not None:
        return ref, direct

    matches: list[tuple[str, dict[str, Any]]] = []
    for p in jobs_root.glob('*/state.json'):
        d = read_json(p)
        if not d:
            continue
        jid = p.parent.name
        sid = d.get('sessionId') or ''
        name = d.get('name') or ''
        if sid == ref or sid.startswith(ref):
            return jid, d
        if ref.lower() in name.lower():
            matches.append((jid, d))

    if len(matches) == 1:
        return matches[0]
    if len(matches) > 1:
        ids = ', '.join(f'{jid} ({d.get("name", "")})' for jid, d in matches[:5])
        sys.exit(f'ambiguous session reference {ref!r}; matches: {ids}')
    sys.exit(f'no background session matching {ref!r} under {cfg_dir}')


def encode_cwd(cwd: str) -> str:
    return re.sub(r'[^A-Za-z0-9-]', '-', cwd)


def find_transcript(cfg_dir: Path, session_id: str | None, cwd: str | None = None) -> Path | None:
    if not session_id:
        return None
    proj_root = cfg_dir / 'projects'
    if not proj_root.exists():
        return None
    if cwd:
        candidate = proj_root / encode_cwd(cwd) / f'{session_id}.jsonl'
        if candidate.exists():
            return candidate
    for match in proj_root.glob(f'*/{session_id}.jsonl'):
        return match
    return None


def build_rules(cfg: dict[str, Any], name: str) -> str | None:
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
    if cfg['sandbox'] == 'read-only':
        parts.append(READ_ONLY_NOTE)
    return '\n\n'.join(parts) if parts else None


def build_prompt(message_path: str, schema_path: str | None, append_schema: bool = True) -> str:
    text = Path(message_path).read_text(encoding='utf-8-sig')
    if schema_path and append_schema:
        schema = json.loads(Path(schema_path).read_text(encoding='utf-8-sig'))
        text += (
            '\n\nOutput ONLY a single JSON object matching this JSON Schema as your final message, '
            'with no surrounding prose or markdown fences:\n'
            f'```json\n{json.dumps(schema, ensure_ascii=False)}\n```\n'
        )
    return text


def sandbox_flags(sandbox: str) -> list[str]:
    if sandbox == 'danger-full-access':
        return ['--permission-mode', 'bypassPermissions']
    if sandbox == 'workspace-write':
        return ['--permission-mode', 'acceptEdits']
    if sandbox == 'read-only':
        return ['--permission-mode', 'bypassPermissions', '--disallowedTools', *READ_ONLY_TOOLS]
    sys.exit(f'unknown sandbox mode: {sandbox}')


def parse_job_id(stdout: str, stderr: str) -> str:
    clean_out = ANSI_RE.sub('', stdout)
    clean_err = ANSI_RE.sub('', stderr)
    m = JOB_ID_RE.search(clean_out) or JOB_ID_RE.search(clean_err)
    if not m:
        sys.exit(f'failed to parse background job id from output:\nSTDOUT: {stdout}\nSTDERR: {stderr}')
    return m.group(1)


def resolve_executable(cli: str) -> str:
    resolved = shutil.which(cli)
    return resolved if resolved else cli


def run_cli(
    cmd: list[str],
    *,
    cwd: str | None = None,
    cfg: dict[str, Any] | None = None,
) -> subprocess.CompletedProcess[str]:
    env = None
    if cfg and cfg.get('export_config_dir'):
        env = dict(os.environ)
        env['CLAUDE_CONFIG_DIR'] = cfg['config_dir']
    resolved_cmd = [resolve_executable(cmd[0]), *cmd[1:]]
    try:
        return subprocess.run(
            resolved_cmd,
            cwd=cwd,
            env=env,
            stdin=subprocess.DEVNULL,
            capture_output=True,
            text=True,
            encoding='utf-8',
            errors='replace',
        )
    except FileNotFoundError:
        sys.exit(f'CLI executable not found: {cmd[0]}')


def extract_model_from_state(state: dict[str, Any]) -> str:
    flags = state.get('respawnFlags') or []
    for i, item in enumerate(flags):
        if item == '--model' and i + 1 < len(flags):
            return str(flags[i + 1])
    return '-'


def _summarize_tool_input(name: str, inp: dict[str, Any]) -> str:
    if name == 'Bash':
        return f"Bash: {inp.get('command', '')}"
    for key in ('file_path', 'path', 'pattern', 'query', 'url', 'command'):
        if key in inp:
            return f'{name}: {inp[key]}'
    return f'{name}: {json.dumps(inp, ensure_ascii=False)}'


def parse_transcript_events(path: Path | None) -> list[dict[str, Any]]:
    """Parse transcript JSONL into chronological events (user, assistant, tool_use, tool_result, thinking)."""
    events: list[dict[str, Any]] = []
    if not path or not path.exists():
        return events
    with path.open(encoding='utf-8', errors='replace') as f:
        for line in f:
            line = line.strip()
            if not line:
                continue
            try:
                obj = json.loads(line)
            except json.JSONDecodeError:
                continue
            rtype = obj.get('type')
            if rtype not in ('user', 'assistant'):
                continue
            msg = obj.get('message')
            if not isinstance(msg, dict):
                continue
            content = msg.get('content')
            stop_reason = msg.get('stop_reason')
            ts = obj.get('timestamp')
            if isinstance(content, str):
                if content.strip():
                    events.append({'kind': rtype, 'text': content.strip(), 'stop_reason': stop_reason, 'ts': ts})
                continue
            if not isinstance(content, list):
                continue
            for block in content:
                if not isinstance(block, dict):
                    continue
                btype = block.get('type')
                if btype == 'text' and (block.get('text') or '').strip():
                    events.append(
                        {
                            'kind': rtype,
                            'text': block['text'].strip(),
                            'stop_reason': stop_reason,
                            'ts': ts,
                        }
                    )
                elif btype == 'tool_use':
                    name = block.get('name', '?')
                    inp = block.get('input') or {}
                    events.append({'kind': 'tool_use', 'name': name, 'text': _summarize_tool_input(name, inp), 'ts': ts})
                elif btype == 'tool_result':
                    is_err = bool(block.get('is_error'))
                    raw = block.get('content')
                    if isinstance(raw, list):
                        raw = ' '.join(b.get('text', '') for b in raw if isinstance(b, dict))
                    elif not isinstance(raw, str):
                        raw = json.dumps(raw, ensure_ascii=False)
                    prefix = 'ERR: ' if is_err else 'ok: '
                    events.append({'kind': 'tool_result', 'is_error': is_err, 'text': prefix + raw.strip(), 'ts': ts})
                elif btype == 'thinking':
                    thinking = (block.get('thinking') or '').strip()
                    if thinking:
                        events.append({'kind': 'thinking', 'text': thinking, 'ts': ts})
    return events


def last_assistant_reply(path: Path | None) -> str:
    """Return assistant text after the last real user text message."""
    if not path or not path.exists():
        return ''
    events = parse_transcript_events(path)
    last_user_idx = -1
    for i, ev in enumerate(events):
        if ev['kind'] == 'user':
            last_user_idx = i
    tail = events[last_user_idx + 1 :]
    texts = [ev['text'] for ev in tail if ev['kind'] == 'assistant']
    if not texts:
        return ''
    last_tool_idx = -1
    for i, ev in enumerate(tail):
        if ev['kind'] in ('tool_use', 'tool_result'):
            last_tool_idx = i
    final_texts = [ev['text'] for ev in tail[last_tool_idx + 1 :] if ev['kind'] == 'assistant']
    return '\n\n'.join(final_texts) if final_texts else texts[-1]


def marker_path(cfg_dir: Path, job_id: str) -> Path:
    return job_dir(cfg_dir, job_id) / '.claude_agent_send_marker.json'


def write_send_marker(cfg_dir: Path, job_id: str, prev_terminal_at: str | None) -> None:
    try:
        marker_path(cfg_dir, job_id).write_text(
            json.dumps({'prev_terminal_at': prev_terminal_at, 'sent_at': time.time()}),
            encoding='utf-8',
        )
    except OSError:
        pass


def read_send_marker(cfg_dir: Path, job_id: str) -> dict[str, Any] | None:
    return read_json(marker_path(cfg_dir, job_id))


def clear_send_marker(cfg_dir: Path, job_id: str) -> None:
    try:
        marker_path(cfg_dir, job_id).unlink(missing_ok=True)
    except OSError:
        pass


def _write_out(out_path: str, content: str) -> None:
    p = Path(out_path)
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text(content, encoding='utf-8')


def build_start_cmd(cfg: dict[str, Any], args: argparse.Namespace, prompt: str, rules_text: str | None) -> list[str]:
    cmd = [cfg['cli'], '--bg', '-n', args.name]
    if cfg['model']:
        cmd += ['--model', cfg['model']]
    if cfg['effort']:
        cmd += ['--effort', cfg['effort']]
    cmd += sandbox_flags(cfg['sandbox'])
    if rules_text:
        cmd += ['--append-system-prompt', rules_text]
    if args.worktree is not None:
        cmd.append('--worktree')
        if args.worktree:
            cmd.append(args.worktree)
    for d in args.add_dir or []:
        cmd += ['--add-dir', d]
    if args.tools is not None:
        cmd += ['--tools', args.tools]
    cmd += ['--', prompt]
    return cmd


def cmd_start(args: argparse.Namespace) -> int:
    cfg = resolve_config(
        args.cwd,
        cli=args.cli,
        config_dir_override=args.config_dir,
        model=args.model,
        effort=args.effort,
        sandbox=args.sandbox,
        rules=args.rules,
        extra_rules=args.extra_rules,
    )
    prompt = build_prompt(args.brief, args.schema, append_schema=True)
    rules_text = build_rules(cfg, args.name)
    cmd = build_start_cmd(cfg, args, prompt, rules_text)

    proc = run_cli(cmd, cwd=cfg['cwd'], cfg=cfg)
    if proc.returncode != 0:
        sys.stderr.write(proc.stderr or proc.stdout)
        return proc.returncode
    jid = parse_job_id(proc.stdout, proc.stderr)
    print(
        f"cli={cfg['cli']} model={cfg['model'] or '(default)'} "
        f"effort={cfg['effort'] or '(default)'} sandbox={cfg['sandbox']}",
        file=sys.stderr,
    )
    print(jid)
    return 0


def cmd_fork(args: argparse.Namespace) -> int:
    base_cfg = resolve_config(args.cwd, cli=args.cli, config_dir_override=args.config_dir)
    cfg_dir = Path(base_cfg['config_dir'])
    src_jid, src_state = resolve_job_id(cfg_dir, args.job_id)
    session_id = src_state.get('sessionId') or src_jid
    target_cwd = args.cwd or src_state.get('cwd') or os.getcwd()

    cfg = resolve_config(
        target_cwd,
        cli=args.cli,
        config_dir_override=args.config_dir,
        model=args.model,
        effort=args.effort,
        sandbox=args.sandbox,
        rules=args.rules,
        extra_rules=args.extra_rules,
    )
    prompt = build_prompt(args.brief, args.schema, append_schema=True)
    rules_text = build_rules(cfg, args.name)

    cmd = [cfg['cli'], '--bg', '--resume', session_id, '--fork-session', '-n', args.name]
    if cfg['model']:
        cmd += ['--model', cfg['model']]
    if cfg['effort']:
        cmd += ['--effort', cfg['effort']]
    cmd += sandbox_flags(cfg['sandbox'])
    if rules_text:
        cmd += ['--append-system-prompt', rules_text]
    if args.worktree is not None:
        cmd.append('--worktree')
        if args.worktree:
            cmd.append(args.worktree)
    for d in args.add_dir or []:
        cmd += ['--add-dir', d]
    cmd += ['--', prompt]

    proc = run_cli(cmd, cwd=cfg['cwd'], cfg=cfg)
    if proc.returncode != 0:
        sys.stderr.write(proc.stderr or proc.stdout)
        return proc.returncode
    jid = parse_job_id(proc.stdout, proc.stderr)
    print(
        f"forked {src_jid} -> {jid} (cli={cfg['cli']} model={cfg['model'] or '(default)'} "
        f"effort={cfg['effort'] or '(default)'})",
        file=sys.stderr,
    )
    print(jid)
    return 0


def cmd_send(args: argparse.Namespace) -> int:
    cfg = resolve_config(cli=args.cli, config_dir_override=args.config_dir)
    cfg_dir = Path(cfg['config_dir'])
    jid, st = resolve_job_id(cfg_dir, args.job_id)
    state_val = st.get('state')
    if state_val in ACTIVE_STATES and is_job_alive(cfg_dir, jid):
        sys.exit(f'session {jid} is currently {state_val}; wait for it or stop it first')

    session_id = st.get('sessionId') or jid
    cwd = st.get('cwd') or os.getcwd()
    prev_terminal_at = st.get('lastTerminalAt')
    prompt = build_prompt(args.message, args.schema, append_schema=True)

    changing_flags = bool(args.model or args.effort)
    if not changing_flags:
        # Stop idle background worker first so `--bg --resume` wakes the same job id in-place.
        if is_job_alive(cfg_dir, jid):
            run_cli([cfg['cli'], 'stop', jid], cfg=cfg)
            for _ in range(20):
                if not is_job_alive(cfg_dir, jid):
                    break
                time.sleep(0.15)

        write_send_marker(cfg_dir, jid, prev_terminal_at)
        cmd = [cfg['cli'], '--bg', '--resume', session_id, '--', prompt]
        proc = run_cli(cmd, cwd=cwd, cfg=cfg)
        if proc.returncode != 0:
            clear_send_marker(cfg_dir, jid)
            sys.stderr.write(proc.stderr or proc.stdout)
            return proc.returncode

        new_jid = parse_job_id(proc.stdout, proc.stderr)
        sp = state_path(cfg_dir, new_jid)
        for _ in range(20):
            cur = read_json(sp)
            if cur and (cur.get('lastTerminalAt') != prev_terminal_at or cur.get('state') in ACTIVE_STATES):
                break
            time.sleep(0.15)
        if new_jid != jid:
            print(f'note: started copy {new_jid} from {jid}', file=sys.stderr)
        print(new_jid)
        return 0

    # Changing model/effort starts a forked copy with the new flags so the source session stays intact.
    cmd = [cfg['cli'], '--bg', '--resume', session_id, '--fork-session']
    if args.model:
        cmd += ['--model', args.model]
    if args.effort:
        cmd += ['--effort', args.effort]
    cmd += ['--', prompt]
    proc = run_cli(cmd, cwd=cwd, cfg=cfg)
    if proc.returncode != 0:
        sys.stderr.write(proc.stderr or proc.stdout)
        return proc.returncode
    new_jid = parse_job_id(proc.stdout, proc.stderr)
    print(f'note: model/effort changed; continued as new session {new_jid} (source {jid})', file=sys.stderr)
    print(new_jid)
    return 0


def transcript_turn_finished(path: Path | None, min_mtime_age: float = 3.0) -> bool:
    """Fallback check: True when the transcript has a `turn_duration` record after the last user message."""
    if not path or not path.exists():
        return False
    try:
        if (time.time() - path.stat().st_mtime) < min_mtime_age:
            return False
        lines = path.read_text(encoding='utf-8', errors='replace').splitlines()
    except OSError:
        return False
    last_user = -1
    last_turn_done = -1
    for i, line in enumerate(lines):
        if not line.strip():
            continue
        try:
            obj = json.loads(line)
        except json.JSONDecodeError:
            continue
        t = obj.get('type')
        if t == 'user':
            msg = obj.get('message')
            if isinstance(msg, dict) and isinstance(msg.get('content'), (str, list)):
                content = msg['content']
                if isinstance(content, str) or any(
                    isinstance(b, dict) and b.get('type') == 'text' for b in content
                ):
                    last_user = i
        elif t == 'system' and obj.get('subtype') == 'turn_duration':
            last_turn_done = i
    return last_user >= 0 and last_turn_done > last_user


def cmd_wait(args: argparse.Namespace) -> int:
    cfg = resolve_config(cli=args.cli, config_dir_override=args.config_dir)
    cfg_dir = Path(cfg['config_dir'])
    jid, _ = resolve_job_id(cfg_dir, args.job_id)
    marker = read_send_marker(cfg_dir, jid)
    prev_terminal_at = marker.get('prev_terminal_at') if marker else None
    sent_at = marker.get('sent_at') if marker else None
    sp = state_path(cfg_dir, jid)
    started = time.monotonic()

    while True:
        cur = read_json(sp)
        if cur:
            st_val = cur.get('state')
            term_at = cur.get('lastTerminalAt')
            is_new_terminal = bool(term_at) and (prev_terminal_at is None or term_at != prev_terminal_at)
            if st_val in TERMINAL_STATES and is_new_terminal:
                clear_send_marker(cfg_dir, jid)
                time.sleep(0.3)
                jl = find_transcript(cfg_dir, cur.get('sessionId'), cur.get('cwd'))
                reply = last_assistant_reply(jl) or (cur.get('detail') or '')
                _write_out(args.out, reply)
                print(st_val, (cur.get('detail') or '')[:160])
                return 0 if st_val == 'done' else 1
            if st_val in BLOCKED_STATES:
                clear_send_marker(cfg_dir, jid)
                jl = find_transcript(cfg_dir, cur.get('sessionId'), cur.get('cwd'))
                reply = last_assistant_reply(jl) or (cur.get('detail') or '')
                _write_out(args.out, reply)
                print(st_val, (cur.get('detail') or '')[:160])
                return 2
            if st_val in {'failed', 'error', 'stopped', 'exited', 'crashed'} and not is_job_alive(cfg_dir, jid):
                clear_send_marker(cfg_dir, jid)
                jl = find_transcript(cfg_dir, cur.get('sessionId'), cur.get('cwd'))
                reply = last_assistant_reply(jl) or (cur.get('detail') or '')
                _write_out(args.out, reply)
                print(st_val, (cur.get('detail') or '')[:160])
                return 1
            jl = find_transcript(cfg_dir, cur.get('sessionId'), cur.get('cwd'))
            if jl:
                try:
                    mtime = jl.stat().st_mtime
                except OSError:
                    mtime = 0
                if (sent_at is None or mtime > sent_at) and transcript_turn_finished(jl):
                    clear_send_marker(cfg_dir, jid)
                    reply = last_assistant_reply(jl) or (cur.get('detail') or '')
                    _write_out(args.out, reply)
                    print('done', (cur.get('detail') or 'turn_duration')[:160])
                    return 0
        if args.timeout and (time.monotonic() - started) >= args.timeout:
            print('timeout', file=sys.stderr)
            return 124
        time.sleep(args.poll)


def cmd_status(args: argparse.Namespace) -> int:
    cfg = resolve_config(cli=args.cli, config_dir_override=args.config_dir)
    cfg_dir = Path(cfg['config_dir'])
    jid, st = resolve_job_id(cfg_dir, args.job_id)
    out = {
        'id': jid,
        'session_id': st.get('sessionId'),
        'name': st.get('name'),
        'state': st.get('state'),
        'tempo': st.get('tempo'),
        'alive': is_job_alive(cfg_dir, jid),
        'model': extract_model_from_state(st),
        'cwd': st.get('cwd'),
        'updated_at': st.get('updatedAt'),
        'last_terminal_at': st.get('lastTerminalAt'),
        'detail': st.get('detail'),
    }
    print(json.dumps(out, ensure_ascii=False))
    return 0


def cmd_peek(args: argparse.Namespace) -> int:
    cfg = resolve_config(cli=args.cli, config_dir_override=args.config_dir)
    cfg_dir = Path(cfg['config_dir'])
    jid, st = resolve_job_id(cfg_dir, args.job_id)
    jl = find_transcript(cfg_dir, st.get('sessionId'), st.get('cwd'))
    print(f"session {jid} ({st.get('name') or '-'}) state={st.get('state')} alive={is_job_alive(cfg_dir, jid)}")
    if not jl:
        print('(no transcript jsonl yet)')
        return 0
    events = parse_transcript_events(jl)
    if not args.include_thinking:
        events = [e for e in events if e['kind'] != 'thinking']
    for ev in events[-args.n :]:
        text = ' '.join(ev['text'].split())
        if len(text) > args.width:
            text = text[: args.width] + '…'
        print(f"- [{ev['kind']}] {text}")
    return 0


def cmd_logs(args: argparse.Namespace) -> int:
    cfg = resolve_config(cli=args.cli, config_dir_override=args.config_dir)
    cfg_dir = Path(cfg['config_dir'])
    jid, _ = resolve_job_id(cfg_dir, args.job_id)
    proc = run_cli([cfg['cli'], 'logs', jid], cfg=cfg)
    if proc.returncode != 0:
        sys.stderr.write(proc.stderr or proc.stdout)
        return proc.returncode
    text = proc.stdout if args.raw else ANSI_RE.sub('', proc.stdout)
    lines = text.splitlines()
    if args.tail and len(lines) > args.tail:
        lines = lines[-args.tail :]
    print('\n'.join(lines))
    return 0


def cmd_stop(args: argparse.Namespace) -> int:
    cfg = resolve_config(cli=args.cli, config_dir_override=args.config_dir)
    cfg_dir = Path(cfg['config_dir'])
    rc = 0
    for ref in args.job_ids:
        jid, _ = resolve_job_id(cfg_dir, ref)
        proc = run_cli([cfg['cli'], 'stop', jid], cfg=cfg)
        if proc.returncode == 0:
            print(jid)
        else:
            sys.stderr.write(proc.stderr or proc.stdout)
            rc = proc.returncode
    return rc


def cmd_rm(args: argparse.Namespace) -> int:
    cfg = resolve_config(cli=args.cli, config_dir_override=args.config_dir)
    cfg_dir = Path(cfg['config_dir'])
    rc = 0
    for ref in args.job_ids:
        jid, _ = resolve_job_id(cfg_dir, ref)
        if is_job_alive(cfg_dir, jid):
            run_cli([cfg['cli'], 'stop', jid], cfg=cfg)
        proc = run_cli([cfg['cli'], 'rm', jid], cfg=cfg)
        if proc.returncode == 0:
            print(jid)
        else:
            sys.stderr.write(proc.stderr or proc.stdout)
            rc = proc.returncode
    return rc


def cmd_list(args: argparse.Namespace) -> int:
    cfg = resolve_config(cli=args.cli, config_dir_override=args.config_dir)
    cfg_dir = Path(cfg['config_dir'])
    jobs_root = cfg_dir / 'jobs'
    if not jobs_root.exists():
        return 0
    roster = read_roster(cfg_dir)
    rows: list[tuple[str, str, dict[str, Any]]] = []
    for p in jobs_root.glob('*/state.json'):
        d = read_json(p)
        if not d:
            continue
        jid = p.parent.name
        name = d.get('name') or ''
        detail = d.get('detail') or ''
        if args.search and args.search.lower() not in f'{jid} {name} {detail}'.lower():
            continue
        rows.append((d.get('updatedAt') or '', jid, d))
    rows.sort(key=lambda x: x[0], reverse=True)
    for updated, jid, d in rows[: args.n]:
        worker = roster.get(jid)
        alive = bool(worker and pid_alive(worker.get('pid')))
        st = f"{d.get('state') or '-'}{'*' if alive else ''}"
        model = extract_model_from_state(d)
        label = d.get('name') or (d.get('detail') or '')[:60]
        ts = updated[:19].replace('T', ' ') if updated else '-'
        print(f'{jid}  {st:<10} {model:<16} {ts:<19} {label}')
    return 0


def build_ask_cmd(cfg: dict[str, Any], args: argparse.Namespace, prompt: str, rules_text: str | None) -> list[str]:
    cmd = [cfg['cli'], '-p', '--output-format', 'json']
    if cfg['model']:
        cmd += ['--model', cfg['model']]
    if cfg['effort']:
        cmd += ['--effort', cfg['effort']]
    cmd += sandbox_flags(cfg['sandbox'])
    if args.name:
        cmd += ['-n', args.name]
    if rules_text:
        cmd += ['--append-system-prompt', rules_text]
    if args.schema:
        schema = json.loads(Path(args.schema).read_text(encoding='utf-8-sig'))
        cmd += ['--json-schema', json.dumps(schema, ensure_ascii=False)]
    if args.resume:
        cmd += ['--resume', args.resume]
    if args.fork_session:
        cmd.append('--fork-session')
    if args.max_budget_usd is not None:
        cmd += ['--max-budget-usd', str(args.max_budget_usd)]
    if args.no_persist:
        cmd.append('--no-session-persistence')
    for d in args.add_dir or []:
        cmd += ['--add-dir', d]
    if args.tools is not None:
        cmd += ['--tools', args.tools]
    cmd += ['--', prompt]
    return cmd


def cmd_ask(args: argparse.Namespace) -> int:
    cfg = resolve_config(
        args.cwd,
        cli=args.cli,
        config_dir_override=args.config_dir,
        model=args.model,
        effort=args.effort,
        sandbox=args.sandbox,
        default_sandbox='read-only',
        rules=args.rules,
        extra_rules=args.extra_rules,
    )
    prompt = build_prompt(args.brief, args.schema, append_schema=False)
    rules_text = build_rules(cfg, args.name or 'headless-ask')
    cmd = build_ask_cmd(cfg, args, prompt, rules_text)

    proc = run_cli(cmd, cwd=cfg['cwd'], cfg=cfg)
    if proc.returncode != 0 and not proc.stdout.strip():
        sys.stderr.write(proc.stderr or proc.stdout)
        return proc.returncode

    try:
        data = json.loads(proc.stdout)
    except json.JSONDecodeError:
        _write_out(args.out, proc.stdout)
        sys.stderr.write(proc.stderr)
        return proc.returncode

    if 'structured_output' in data and data['structured_output'] is not None:
        content = json.dumps(data['structured_output'], ensure_ascii=False, indent=2) + '\n'
    else:
        content = data.get('result') or ''
    _write_out(args.out, content)

    summary = {
        'session_id': data.get('session_id'),
        'is_error': data.get('is_error'),
        'subtype': data.get('subtype'),
        'num_turns': data.get('num_turns'),
        'duration_ms': data.get('duration_ms'),
        'cost_usd': data.get('total_cost_usd'),
        'permission_denials': len(data.get('permission_denials') or []),
    }
    print(json.dumps(summary, ensure_ascii=False))
    return 0 if not data.get('is_error') and proc.returncode == 0 else 1


def cmd_config(args: argparse.Namespace) -> int:
    cfg = resolve_config(args.cwd, cli=args.cli, config_dir_override=args.config_dir)
    out = {k: v for k, v in cfg.items() if k != 'export_config_dir'}
    print(json.dumps(out, ensure_ascii=False, indent=2))
    return 0


def add_common_cli(parser: argparse.ArgumentParser) -> None:
    parser.add_argument('--cli', help='Claude Code binary name or path (default: claude)')
    parser.add_argument('--config-dir', help='Override Claude Code config directory')


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description='Control local Claude Code background sessions and headless runs.')
    sub = parser.add_subparsers(dest='cmd', required=True)

    p = sub.add_parser('start', help='Start a named background session')
    add_common_cli(p)
    p.add_argument('brief')
    p.add_argument('name')
    p.add_argument('--cwd')
    p.add_argument('--model')
    p.add_argument('--effort')
    p.add_argument('--sandbox', choices=SANDBOXES)
    p.add_argument('--rules')
    p.add_argument('--extra-rules', action='append')
    p.add_argument('--schema')
    p.add_argument('--worktree', nargs='?', const='', default=None)
    p.add_argument('--add-dir', action='append')
    p.add_argument('--tools')

    p = sub.add_parser('fork', help='Fork an existing session into a new background session')
    add_common_cli(p)
    p.add_argument('job_id')
    p.add_argument('brief')
    p.add_argument('name')
    p.add_argument('--cwd')
    p.add_argument('--model')
    p.add_argument('--effort')
    p.add_argument('--sandbox', choices=SANDBOXES)
    p.add_argument('--rules')
    p.add_argument('--extra-rules', action='append')
    p.add_argument('--schema')
    p.add_argument('--worktree', nargs='?', const='', default=None)
    p.add_argument('--add-dir', action='append')

    p = sub.add_parser('send', help='Send a follow-up message to an idle/stopped session')
    add_common_cli(p)
    p.add_argument('job_id')
    p.add_argument('message')
    p.add_argument('--model')
    p.add_argument('--effort')
    p.add_argument('--schema')

    p = sub.add_parser('wait', help='Wait until a background session finishes its turn and save its reply')
    add_common_cli(p)
    p.add_argument('job_id')
    p.add_argument('out')
    p.add_argument('--poll', type=float, default=3.0)
    p.add_argument('--timeout', type=float, default=0)

    p = sub.add_parser('status', help='Print JSON status of a background session')
    add_common_cli(p)
    p.add_argument('job_id')

    p = sub.add_parser('peek', help='Show recent structured events from the session transcript')
    add_common_cli(p)
    p.add_argument('job_id')
    p.add_argument('-n', type=int, default=15)
    p.add_argument('--width', type=int, default=300)
    p.add_argument('--include-thinking', action='store_true')

    p = sub.add_parser('logs', help='Show recent terminal output of a background session')
    add_common_cli(p)
    p.add_argument('job_id')
    p.add_argument('--raw', action='store_true')
    p.add_argument('--tail', type=int, default=80)

    p = sub.add_parser('stop', aliases=['interrupt'], help='Stop running background session(s)')
    add_common_cli(p)
    p.add_argument('job_ids', nargs='+')

    p = sub.add_parser('rm', aliases=['archive'], help='Remove background session(s) from agents list')
    add_common_cli(p)
    p.add_argument('job_ids', nargs='+')

    p = sub.add_parser('list', help='List recent background sessions')
    add_common_cli(p)
    p.add_argument('search', nargs='?')
    p.add_argument('-n', type=int, default=20)

    p = sub.add_parser('ask', help='Run a headless (-p) turn and save the answer')
    add_common_cli(p)
    p.add_argument('brief')
    p.add_argument('out')
    p.add_argument('--name')
    p.add_argument('--cwd')
    p.add_argument('--model')
    p.add_argument('--effort')
    p.add_argument('--sandbox', choices=SANDBOXES)
    p.add_argument('--rules')
    p.add_argument('--extra-rules', action='append')
    p.add_argument('--schema')
    p.add_argument('--resume')
    p.add_argument('--fork-session', action='store_true')
    p.add_argument('--max-budget-usd', type=float)
    p.add_argument('--no-persist', action='store_true')
    p.add_argument('--add-dir', action='append')
    p.add_argument('--tools')

    p = sub.add_parser('config', help='Print effective resolved configuration as JSON')
    add_common_cli(p)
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
        'logs': cmd_logs,
        'stop': cmd_stop,
        'interrupt': cmd_stop,
        'rm': cmd_rm,
        'archive': cmd_rm,
        'list': cmd_list,
        'ask': cmd_ask,
        'config': cmd_config,
    }
    sys.exit(commands[args.cmd](args) or 0)


if __name__ == '__main__':
    main()
