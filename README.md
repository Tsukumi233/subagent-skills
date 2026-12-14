# subagent-skills

[中文文档](README.zh-CN.md)

Reusable Agent Skills for delegating work to local **OpenAI Codex CLI** (`codex-agent`) and **Claude Code** (`claude-agent`) from any lead agent (Claude Code, Codex, Antigravity, Cursor, or your own scripts).

Instead of opaque one-shot subshells, delegated workers run as named native background sessions visible in `codex agents` and `claude agents` — so you can inspect live progress, attach interactively, fork branches, follow up in context, and wait cleanly for completion.

## Included Skills

| Skill | Runtime | Best For | Script Dependencies |
| --- | --- | --- | --- |
| [`skills/codex-agent`](skills/codex-agent/SKILL.md) | Local Codex `app-server` daemon (`codex agents`) | Substantial coding, multi-step debugging, long-running verification, mid-turn steering | `uv` (auto-installs `websockets>=13`), Python 3.11+ |
| [`skills/claude-agent`](skills/claude-agent/SKILL.md) | Local Claude Code background agents (`claude agents`) & headless `-p` (`ask`) | Context-heavy implementation (`--worktree`), read-only reviews/audits, human-facing docs, native `--json-schema` | Python 3.9+ standard library only |

### Capability Comparison

| Capability | `codex-agent` | `claude-agent` |
| --- | --- | --- |
| Visible & attachable sessions | `codex agents` | `claude agents` / `claude attach <id>` |
| Start / Fork / Follow-up | `start`, `fork`, `send` | `start`, `fork`, `send` |
| Event/poll wait + save reply | `wait <id> <out.md>` (WebSocket event + poll fallback) | `wait <id> <out.md>` (state.json + transcript fallback) |
| Live inspection | `status`, `peek`, `list` | `status`, `peek`, `logs`, `list` |
| Mid-turn guidance | `steer <id> <msg.md>` (non-interrupting) | `stop <id>` then `send <id> <msg.md>` |
| Headless one-shot mode | `start --sandbox read-only --rules ''` + `wait` | `ask <brief.md> <out.md>` (`-p` JSON mode) |
| Structured JSON output | `--schema` (`outputSchema` + prompt fallback) | `--schema` (native `--json-schema` in `ask`; prompt fallback in bg) |
| Git worktree isolation | Pass `--cwd` to an existing worktree | Native `--worktree [branch]` flag |

## Prerequisites

Works on **macOS, Linux, and Windows**:

- **For `codex-agent`**:
  - OpenAI Codex CLI with `app-server daemon` support (`codex app-server daemon version` should show running). Connects directly over the Unix domain socket on macOS/Linux and via `codex app-server proxy` on Windows.
  - [`uv`](https://docs.astral.sh/uv/) installed (`uv run` handles Python 3.11+ and `websockets` automatically).
- **For `claude-agent`**:
  - Claude Code CLI with background agent support (`claude --bg`, `claude agents`, `claude attach`, `claude logs`).
  - `python3` / `python` (3.9+, zero third-party packages).

## Installation

### 1. Clone into `~/.agents/subagent-skills` and run the installer

macOS / Linux:

```bash
git clone https://github.com/Tsukumi233/subagent-skills.git ~/.agents/subagent-skills
~/.agents/subagent-skills/install.sh
```

Windows (PowerShell) or cross-platform Python:

```powershell
git clone https://github.com/Tsukumi233/subagent-skills.git "$HOME\.agents\subagent-skills"
python "$HOME\.agents\subagent-skills\install.py"
```

Keeping the repo in `~/.agents/subagent-skills` (one level above `~/.agents/skills/`) keeps your workspace tidy and lets every linked agent pick up updates with a single `git -C ~/.agents/subagent-skills pull`.

By default, both `install.sh` and `install.py` link both skills into `~/.agents/skills` (discovered automatically by Codex and other Agent Skills-compatible tools), plus `~/.claude/skills` when `~/.claude` exists. On Windows without symlink privileges, `install.py` automatically falls back to NTFS directory junctions.

Common install options (same flags for `install.sh` and `install.py`):

```bash
# Install into specific directories (for example, a custom CLI wrapper config dir)
python3 ~/.agents/subagent-skills/install.py --target ~/.claude/skills --target ~/.my-agent/skills

# Install only one skill
python3 ~/.agents/subagent-skills/install.py --skill claude-agent

# Copy into a repository instead of linking
python3 ~/.agents/subagent-skills/install.py --project /path/to/your-repo --copy

# Uninstall
python3 ~/.agents/subagent-skills/install.py --uninstall
```

### 2. Or use with `skills` CLI / manual symlink

Each skill directory under `skills/<name>/` is self-contained and follows the standard Agent Skills layout (`SKILL.md` + `scripts/`). You can copy or symlink `skills/codex-agent` or `skills/claude-agent` independently into any agent's skills directory.

## Configuration & Layered Rules

Both skills work out of the box with zero configuration — `--cwd` defaults to the current directory, model and reasoning effort follow each CLI's own default, and built-in generic worker rules (`scripts/default_rules.md`) are applied automatically.

When you want personal defaults or project-specific worker rules, layer them without modifying the installed skills. Precedence (highest to lowest):

1. **CLI flags**: `--model`, `--effort`, `--sandbox`, `--cli`, `--config-dir`, `--rules`, `--extra-rules`
2. **Environment variables**:
   - Codex: `CODEX_AGENT_MODEL`, `CODEX_AGENT_EFFORT`, `CODEX_AGENT_SANDBOX`, `CODEX_AGENT_RULES`, `CODEX_AGENT_EXTRA_RULES`, `CODEX_CONTROL_SOCK`, `CODEX_HOME`
   - Claude: `CLAUDE_AGENT_CLI`, `CLAUDE_AGENT_CONFIG_DIR` / `CLAUDE_CONFIG_DIR`, `CLAUDE_AGENT_MODEL`, `CLAUDE_AGENT_EFFORT`, `CLAUDE_AGENT_SANDBOX`, `CLAUDE_AGENT_RULES`, `CLAUDE_AGENT_EXTRA_RULES`
3. **Project config**: `.agents/subagent-skills.toml` or `.subagent-skills.toml` (searched upward from `--cwd` to the git root)
4. **User config**: `$XDG_CONFIG_HOME/subagent-skills/config.toml` (default `~/.config/subagent-skills/config.toml`)
5. **Built-in defaults**

### Example Project Config (`.agents/subagent-skills.toml`)

```toml
# Appended to built-in default_rules.md for both Codex and Claude Code.
# Relative paths resolve against this config file's directory.
extra_rules = ["project-rules.md"]

[codex]
# Pin a model/effort so external model switchers rewriting ~/.codex/config.toml cannot drift your threads.
model = "gpt-5.4"
effort = "high"
sandbox = "danger-full-access"

[claude]
# Optional: point to a custom wrapper binary if you do not invoke `claude` directly.
cli = "claude"
model = "opus"
effort = "high"
sandbox = "danger-full-access"
```

See [`examples/subagent-skills.toml`](examples/subagent-skills.toml), [`examples/project-rules.md`](examples/project-rules.md), and [`examples/brief-example.md`](examples/brief-example.md) for complete templates.

Verify effective settings at any time:

```bash
uv run skills/codex-agent/scripts/codex_agent.py config
python3 skills/claude-agent/scripts/claude_agent.py config
```

### Rule Override Semantics

- **Default**: built-in `default_rules.md` + user `extra_rules` + project `extra_rules` + env `*_EXTRA_RULES` + CLI `--extra-rules`.
- **`--rules custom.md`**: replaces `default_rules.md` with `custom.md` while keeping `extra_rules`.
- **`--rules ''`**: disables both base rules and configured `extra_rules` (clean slate for quick one-off Q&A; in Claude `read-only` mode, the read-only guard is still enforced).

## Quick Usage Examples

### Delegate a coding task to Codex

```bash
CA="uv run ~/.agents/skills/codex-agent/scripts/codex_agent.py"

tid=$($CA start examples/brief-example.md fix-http-retry)
$CA peek "$tid" -n 20
$CA wait "$tid" /tmp/reply.md
$CA archive "$tid"
```

### Run an independent read-only review with Claude Code

```bash
CLA="python3 ~/.agents/skills/claude-agent/scripts/claude_agent.py"

# Background session (visible in `claude agents`)
jid=$($CLA start review-brief.md pr-review --sandbox read-only)
$CLA wait "$jid" /tmp/review.md
$CLA rm "$jid"

# Fast headless run with strict JSON Schema output
$CLA ask review-brief.md /tmp/review.json --sandbox read-only --schema schema.json --no-persist
```

## Development & Tests

Run unit tests (no live daemon or API calls required):

```bash
python3 -m unittest discover -s tests -v
uv run --python 3.11 --with websockets python -m unittest discover -s tests -v
```

## License

[MIT](LICENSE)
