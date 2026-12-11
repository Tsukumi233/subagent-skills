---
name: codex-agent
description: Delegate work to OpenAI Codex CLI as named threads on the local Codex app-server daemon (`codex agents`) — start or fork a thread from a brief, wait for completion, send follow-ups, peek, steer, or interrupt a running turn, and inspect results as tech lead. Use when the user asks to delegate, hand off, or ask Codex ("delegate to codex", "ask codex", "codex resume", "让 codex 做", "交给 codex", "问问 codex"), or when heavy coding, multi-step debugging, or long-running checks should run in an isolated Codex thread.
---

# Codex Delegation

Run delegated tasks as named threads on the local Codex app-server daemon so they appear in `codex agents`, where the user can observe progress or join at any time.

You act as tech lead: write a clear brief, launch the worker, wait for completion, and review its output.

The helper script lives at `scripts/codex_agent.py` inside this skill directory. Below, `CA` stands for `uv run <this-skill-dir>/scripts/codex_agent.py` (always invoke with the resolved absolute path). Always write briefs and follow-up messages to files and pass file paths instead of inline `$(cat ...)` shell expansions.

## When to Delegate

- **Delegate to Codex**: Substantial code implementation or refactoring, multi-step debugging, long-running verification or monitoring jobs, independent parallel investigations.
- **Handle inline**: Single greps, quick status checks, or small few-line edits.
- **Prerequisites**: `codex app-server daemon version` reports running; `CA models` lists available models; `uv` is installed (connects via Unix socket on macOS/Linux and `codex app-server proxy` on Windows).

## Configuration & Layered Rules

Defaults resolve in order (highest to lowest):

1. **CLI flags**: `--model`, `--effort`, `--sandbox`, `--rules`, `--extra-rules`
2. **Environment variables**: `CODEX_AGENT_MODEL`, `CODEX_AGENT_EFFORT`, `CODEX_AGENT_SANDBOX`, `CODEX_AGENT_RULES`, `CODEX_AGENT_EXTRA_RULES`, `CODEX_CONTROL_SOCK`, `CODEX_HOME`
3. **Project config**: `.agents/subagent-skills.toml` or `.subagent-skills.toml` (searched upward from `--cwd` to git root)
4. **User config**: `$XDG_CONFIG_HOME/subagent-skills/config.toml` (default `~/.config/subagent-skills/config.toml`)
5. **Built-in defaults**: `--cwd` = current directory, model/effort from Codex daemon, `--sandbox` = `danger-full-access`, base rules = `scripts/default_rules.md`

Run `CA config` to inspect the active defaults and loaded config/rules files for the current workspace.

- **Pinning model/effort**: If you want threads pinned to a specific model or reasoning effort (for instance when a local model switcher rewrites `~/.codex/config.toml`), set `model` and `effort` under `[codex]` in user or project `subagent-skills.toml` (or via env vars). `start` and `fork` print the active model to stderr; verify with `CA list` when in doubt.
- **Explicit model requests**: Use exact IDs from `CA models` rather than guessing from memory. Use `CA send --model <id>` to switch models on an existing thread, or `CA effort <level> <id>...` to update reasoning effort for subsequent turns.
- **Sandbox modes (`--sandbox`)**:
  - `read-only`: Audits, code reviews, read-only Q&A, and investigations.
  - `workspace-write`: Local edits inside `--cwd` that do not require network or external tools.
  - `danger-full-access` (default): Full unattended work needing network, package managers, git worktrees, or MCP tools.

## Standard Workflow

1. **Write a brief** (a markdown file):
   - One-sentence goal.
   - Established facts and IDs (tell the worker not to re-verify settled facts).
   - Scope, boundaries, and what is out of bounds.
   - Ordered steps with concrete acceptance checks.
   - Deliverables: report/file paths plus exact format and length limit for the final message.
   - Standing worker rules (`scripts/default_rules.md` plus any configured `extra_rules`) are injected automatically as developer instructions — do not repeat them in the brief.
2. **Start**: `CA start <brief.md> <name>` prints the thread ID.
   - Use a short kebab-case `<name>`.
   - Pass `--cwd <dir>` when targeting another repository.
   - Pick the narrowest `--sandbox` that fits the task.
3. **Wait**: Run `CA wait <id> <out.md>` in the background (or foreground for quick questions). It wakes on the daemon's `turn/completed` event, writes the final agent message to `<out.md>`, and exits `0` on completion (`124` on `--timeout`).
4. **Review**: Inspect the diff or report critically. Strip unrequested defensive guards, fallback branches, speculative `try/except` wrappers, and extra config knobs. Verify key numbers and check for scope creep. Use `CA send` to request fixes.
5. **Clean up**: Run `CA archive <id>` once the thread is no longer needed (`codex unarchive` can restore it later).

## Control Commands

| Goal | Command | Notes |
| - | - | - |
| Follow up on an idle thread | `CA send <id> <msg.md>` | Preserves the thread's existing model/effort unless `--model`/`--effort` is passed. Write follow-ups as a mini-brief: settled state first, then next steps and deliverable. |
| Branch into a parallel task | `CA fork <id> <brief.md> <name>` | Copies history up to the latest finished turn (or `--last-turn T`); source thread is untouched. |
| Inspect a running turn | `CA peek <id> -n 20` | Shows recent messages, commands with exit codes, and changed files. |
| Steer mid-turn | `CA steer <id> <msg.md>` | Injects guidance read on the worker's next step without interrupting. |
| Stop a running turn | `CA interrupt <id>` (or `stop`) | Halts the active turn; resume later with `CA send`. |
| Check turn status | `CA status <id>` | JSON with turn id, status, error, and `durationMs`. |
| Find thread IDs | `CA list [keyword]` | Lists id, status, model, and name. |
| Change reasoning effort | `CA effort <level> <id>...` | Applies to subsequent turns via `thread/settings/update`. |
| List models | `CA models` | Prints configured defaults and daemon `model/list` with supported efforts. |
| Inspect active config | `CA config` | Shows resolved socket, model, effort, sandbox, rules, and config files. |

Avoid `codex exec resume --last`: when multiple threads run concurrently, `--last` is ambiguous.

## One-Off Read-Only Q&A

For a quick question or code read without standing rules:

1. Write the question to a file.
2. Run `CA start q.md <name> --sandbox read-only --rules ''` (`--rules ''` disables both default and configured extra rules).
3. Wait synchronously: `CA wait <id> <out.md> --poll 30`, then read `<out.md>`.
4. Archive when done: `CA archive <id>`.

## Structured JSON Output

Pass `--schema <schema.json>` to `start`, `fork`, or `send` when machine-readable output is needed.

- The script passes `outputSchema` to the daemon and also appends the schema as a prompt instruction (since some OpenAI-compatible gateways ignore `outputSchema`).
- Always parse `<out.md>` with `json.loads`; if formatting drifted, follow up via `CA send` asking for valid JSON only.

## Tech Lead Mindset

- Treat Codex as a capable peer, not an authority: its training knowledge may be stale on newer APIs, model names, or local conventions. Verify disagreements against docs, code, or live data.
- When pushing back via `CA send`, state your disagreement and concrete evidence directly. Escalate genuine ambiguity to the user.

## Troubleshooting

- **`start` / `send` fails**: Report the exact error to the user rather than retrying with random mutations.
- **`wait` exits `1` (failed / interrupted)**: Run `CA peek <id>` first to diagnose before deciding whether to `send` or re-brief.
- **Daemon unreachable**: `wait` auto-reconnects across daemon restarts; for other commands, check `codex app-server daemon version` (and `$CODEX_CONTROL_SOCK` / `$CODEX_HOME`).
