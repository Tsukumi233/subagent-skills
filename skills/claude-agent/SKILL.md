---
name: claude-agent
description: Delegate coding, code/data review, audits, and document writing to local Claude Code as named background sessions (`claude agents`, attachable via `claude attach`) or headless JSON runs (`-p`). Use when the user asks to delegate, hand off, review with, or ask Claude ("delegate to claude", "ask claude", "review with claude", "让 claude 做", "交给 claude", "让 claude 审查", "问问 claude"), or when careful implementation, isolated worktree development, context-free review, or human-facing writing should be delegated to Claude Code.
---

# Claude Code Delegation

Run delegated tasks on local Claude Code as named background sessions visible in `claude agents` (and attachable anytime via `claude attach <id>`), or as fast headless `-p` runs (`ask`) with native `--json-schema` enforcement.

You act as tech lead: write a clear brief, launch the worker, wait for completion, and review its output.

The helper script lives at `scripts/claude_agent.py` inside this skill directory and uses only the Python standard library (Python 3.9+). Below, `CLA` stands for `python3 <this-skill-dir>/scripts/claude_agent.py` (or `python` on Windows; always invoke with the resolved absolute path). Always write briefs and follow-up messages to files and pass file paths to avoid shell quoting issues.

## When to Delegate to Claude Code

- **Focused code implementation & refactoring**: Changes that benefit from deep context reading and minimal, idiomatic diffs (pair with `--worktree` for isolated branch work).
- **Independent / blind reviews & audits**: Code reviews, data or rubric audits, and sanity checks using `--sandbox read-only` (blocks file edits while allowing read-only inspection commands).
- **Human-facing writing**: Design docs, reports, release notes, and clear technical prose.
- **Handle inline**: Single greps, quick status checks, or small few-line edits.

## Configuration & Layered Rules

Defaults resolve in order (highest to lowest):

1. **CLI flags**: `--cli`, `--config-dir`, `--model`, `--effort`, `--sandbox`, `--rules`, `--extra-rules`
2. **Environment variables**: `CLAUDE_AGENT_CLI`, `CLAUDE_AGENT_CONFIG_DIR` / `CLAUDE_CONFIG_DIR`, `CLAUDE_AGENT_MODEL`, `CLAUDE_AGENT_EFFORT`, `CLAUDE_AGENT_SANDBOX`, `CLAUDE_AGENT_RULES`, `CLAUDE_AGENT_EXTRA_RULES`
3. **Project config**: `.agents/subagent-skills.toml` or `.subagent-skills.toml` (searched upward from `--cwd` to git root)
4. **User config**: `$XDG_CONFIG_HOME/subagent-skills/config.toml` (default `~/.config/subagent-skills/config.toml`)
5. **Built-in defaults**: `--cli` = `claude`, `--cwd` = current directory, model/effort from Claude Code default, `--sandbox` = `danger-full-access` for `start`/`fork` and `read-only` for `ask`, base rules = `scripts/default_rules.md`

Run `CLA config` to inspect the active defaults, config directory, and loaded rules files.

- **Custom CLI wrappers**: Pass `--cli <binary>` (or set `cli` in `subagent-skills.toml` / `CLAUDE_AGENT_CLI`) if you use a wrapped Claude Code binary. If `~/.<binary>` exists, its config directory is auto-detected; otherwise pass `--config-dir`.
- **Sandbox modes (`--sandbox`)**:
  - `danger-full-access` (`start`/`fork` default): `--permission-mode bypassPermissions`, suitable for unattended implementation, test runs, and local tooling.
  - `read-only` (`ask` default; strongly recommended for reviews/audits): disables `Edit`, `Write`, and `NotebookEdit` and appends a read-only system constraint while allowing read-only inspection commands.
  - `workspace-write`: `--permission-mode acceptEdits`. Note that unattended Bash commands may still pause in `blocked` state if not pre-allowed.

## Standard Workflow (Background Mode)

1. **Write a brief** (a markdown file):
   - One-sentence goal, settled facts/IDs (state "do not re-verify"), scope, ordered steps with acceptance criteria, and deliverable paths + final message format.
   - Standing worker rules (`scripts/default_rules.md` plus any configured `extra_rules`) are appended automatically via `--append-system-prompt` — do not repeat them in the brief.
2. **Start**: `CLA start <brief.md> <name>` prints the 8-character job ID.
   - Add `--sandbox read-only` for reviews and read-only investigations.
   - Add `--worktree [branch-name]` to isolate edits on a git worktree.
   - Pass `--cwd <dir>` when targeting another repository.
3. **Wait**: Run `CLA wait <id> <out.md>` in the background (or foreground for quick runs). It polls local job state (with transcript `turn_duration` fallback), writes the final assistant reply to `<out.md>`, and exits `0` on `done` (`1` on error/stopped, `2` if blocked waiting for input/approval, `124` on `--timeout`).
4. **Review**: Inspect the diff or output, verify key numbers and file changes, and use `CLA send` to request adjustments if needed.
5. **Clean up**: Run `CLA rm <id>` once done to remove it from `claude agents` (conversation history remains available via `claude --resume`).

## Control Commands

| Goal | Command | Notes |
| - | - | - |
| Start named background session | `CLA start <brief.md> <name>` | Prints 8-char job ID; visible in `claude agents`. |
| Wait and capture final reply | `CLA wait <id> <out.md>` | Polls every 3s by default; supports `--timeout`. |
| Continue in the same session | `CLA send <id> <msg.md>` | Stops idle process and resumes the same ID in-place; if `--model` or `--effort` is passed, forks into a new ID. |
| Branch into a parallel task | `CLA fork <id> <brief.md> <name>` | Copies history into a new background session; source session is untouched. |
| Inspect structured progress | `CLA peek <id> -n 20` | Reads recent user/assistant/tool events from transcript JSONL (`--include-thinking` optional). |
| View raw terminal output | `CLA logs <id>` | Wraps `<cli> logs <id>` with ANSI codes stripped by default (`--raw` keeps them). |
| Check JSON status | `CLA status <id>` | Returns id, session_id, state, tempo, alive, model, cwd, detail. |
| Pause a running session | `CLA stop <id>` (or `interrupt`) | Stops the worker process while preserving history for later `send`/`attach`. |
| Remove from agents list | `CLA rm <id>` (or `archive`) | Stops if running and removes from `claude agents` list. |
| List sessions | `CLA list [keyword]` | Shows id, state (`*` = process alive), model, updated time, and name. |
| Inspect active config | `CLA config` | Shows resolved cli, config_dir, model, effort, sandbox, rules, and config files. |

## Headless Mode (`ask`: Fast Reviews & Strict JSON Schema)

Does not enter `claude agents`. Best for fast one-off questions, context-free independent reviews, or structured output enforced natively by `--json-schema`:

```bash
CLA ask <brief.md> <out.md> --sandbox read-only --schema <schema.json> --no-persist
```

- Writes the final answer (or validated `structured_output` JSON) to `<out.md>` and prints compact metadata JSON (`session_id`, `cost_usd`, `duration_ms`, `num_turns`, `is_error`) to stdout.
- Pass `--rules ''` for minimal one-off Q&A without standing rules (note: `read-only` mode still keeps its read-only guard).
- Omit `--no-persist` and pass `--resume <session_id>` on subsequent calls for multi-turn headless runs.

## Notes vs Codex

- Claude Code background sessions do **not** support mid-turn non-interrupting `steer`. To redirect a running session, run `CLA stop <id>` followed by `CLA send <id> <new_msg.md>`.
- If `CLA wait` exits `2` (`blocked` / `needs_approval`), inspect with `CLA peek <id>` or `CLA logs <id>`, or let the user attach via `claude attach <id>`.
