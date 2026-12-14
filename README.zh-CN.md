# subagent-skills

[English](README.md)

面向通用场景的 Agent Skills 仓库，用于在任意主 Agent（Claude Code、Codex、Antigravity、Cursor 或自定义脚本）中委派任务给本机 **OpenAI Codex CLI**（`codex-agent`）和 **Claude Code**（`claude-agent`）。

委派出去的 worker 会作为原生命名后台会话运行在 `codex agents` 和 `claude agents` 中：用户可以随时查看进展、介入接管、基于已有上下文分叉任务、多轮跟进并按事件等待完成，而不是丢进不可见的黑盒进程。

## 包含的 Skill

| Skill | 底层机制 | 适用场景 | 脚本依赖 |
| --- | --- | --- | --- |
| [`skills/codex-agent`](skills/codex-agent/SKILL.md) | 本机 Codex `app-server` daemon（`codex agents`） | 大体量代码实现与重构、多步排查、长耗时验证、运行中不中断纠偏 | `uv`（自动安装 `websockets>=13`），Python 3.11+ |
| [`skills/claude-agent`](skills/claude-agent/SKILL.md) | 本机 Claude Code 后台会话（`claude agents`）与无头 `-p`（`ask`） | 吃上下文的代码实现（支持 `--worktree`）、只读代码/数据盲审、面向人的文档写作、原生 `--json-schema` 输出 | 仅 Python 3.9+ 标准库 |

### 能力对比

| 能力 | `codex-agent` | `claude-agent` |
| --- | --- | --- |
| 可见与交互接管 | `codex agents` | `claude agents` / `claude attach <id>` |
| 启动 / 分叉 / 续问 | `start`、`fork`、`send` | `start`、`fork`、`send` |
| 等待并落盘结果 | `wait <id> <out.md>`（WebSocket 事件唤醒 + 轮询兜底） | `wait <id> <out.md>`（`state.json` + transcript 兜底） |
| 实时查看进展 | `status`、`peek`、`list` | `status`、`peek`、`logs`、`list` |
| 运行中干预 | `steer <id> <msg.md>`（下一步生效，不中断） | 先 `stop <id>`，再 `send <id> <msg.md>` |
| 轻量一次性问答 | `start --sandbox read-only --rules ''` + `wait` | `ask <brief.md> <out.md>`（`-p` 无头模式） |
| 结构化 JSON 回执 | `--schema`（`outputSchema` + prompt 兜底） | `--schema`（`ask` 走原生 `--json-schema`；后台模式走 prompt 兜底） |
| Git worktree 隔离 | 通过 `--cwd` 指定已有 worktree | 原生 `--worktree [branch]` 参数 |

## 前置条件

支持 **macOS、Linux 与 Windows**：

- **使用 `codex-agent`**：
  - 安装支持 `app-server daemon` 的 Codex CLI（`codex app-server daemon version` 显示 running）。macOS/Linux 直连控制 socket，Windows 自动通过 `codex app-server proxy` 隧道连接。
  - 安装 [`uv`](https://docs.astral.sh/uv/)（自动管理 Python 3.11+ 和 `websockets`）。
- **使用 `claude-agent`**：
  - 安装支持后台代理（`--bg`、`agents`、`attach`、`logs`）的 Claude Code CLI。
  - `python3` / `python`（3.9+，零第三方依赖）。

## 安装

### 1. 克隆到 `~/.agents/subagent-skills` 并运行安装脚本

macOS / Linux：

```bash
git clone https://github.com/Tsukumi233/subagent-skills.git ~/.agents/subagent-skills
~/.agents/subagent-skills/install.sh
```

Windows（PowerShell）或跨平台 Python：

```powershell
git clone https://github.com/Tsukumi233/subagent-skills.git "$HOME\.agents\subagent-skills"
python "$HOME\.agents\subagent-skills\install.py"
```

将仓库放在 `~/.agents/subagent-skills`（`~/.agents/skills/` 的上一层），既不占用项目目录，后续只需 `git -C ~/.agents/subagent-skills pull` 即可让所有链接自动更新。

默认会将两个 skill 链接到 `~/.agents/skills`（Codex 等支持 Agent Skills 的工具会自动识别该目录），并在检测到 `~/.claude` 目录时同步链接到 `~/.claude/skills`。在未开启开发者模式的 Windows 上，`install.py` 会自动回退到 NTFS 目录联接（junction）。

常用参数（`install.sh` 与 `install.py` 参数一致）：

```bash
# 指定安装目标目录（例如自定义包装 CLI 的技能目录）
python3 ~/.agents/subagent-skills/install.py --target ~/.claude/skills --target ~/.my-agent/skills

# 只安装其中一个 skill
python3 ~/.agents/subagent-skills/install.py --skill claude-agent

# 复制到具体项目的 .agents/skills 下（不建链接）
python3 ~/.agents/subagent-skills/install.py --project /path/to/your-repo --copy

# 卸载
python3 ~/.agents/subagent-skills/install.py --uninstall
```

### 2. 单 Skill 独立复用

`skills/codex-agent` 和 `skills/claude-agent` 各自完全自包含，符合标准 Agent Skills 目录结构（`SKILL.md` + `scripts/`），可以直接单独复制或软链到任意支持 Agent Skills 的工具目录中使用。

## 配置与规则分层

零配置即可开箱使用：`--cwd` 默认取当前目录，模型和推理强度默认跟随各自 CLI 配置，并自动注入仓库内置的通用 worker 规则（`scripts/default_rules.md`）。

如果需要个人默认配置或项目专属业务规则，无需修改已安装的 skill，按以下优先级覆盖（从高到低）：

1. **命令行参数**：`--model`、`--effort`、`--sandbox`、`--cli`、`--config-dir`、`--rules`、`--extra-rules`
2. **环境变量**：
   - Codex：`CODEX_AGENT_MODEL`、`CODEX_AGENT_EFFORT`、`CODEX_AGENT_SANDBOX`、`CODEX_AGENT_RULES`、`CODEX_AGENT_EXTRA_RULES`、`CODEX_CONTROL_SOCK`、`CODEX_HOME`
   - Claude：`CLAUDE_AGENT_CLI`、`CLAUDE_AGENT_CONFIG_DIR` / `CLAUDE_CONFIG_DIR`、`CLAUDE_AGENT_MODEL`、`CLAUDE_AGENT_EFFORT`、`CLAUDE_AGENT_SANDBOX`、`CLAUDE_AGENT_RULES`、`CLAUDE_AGENT_EXTRA_RULES`
3. **项目级配置**：从 `--cwd` 向上查找至 git 根目录，读取 `.agents/subagent-skills.toml` 或 `.subagent-skills.toml`
4. **用户级配置**：`$XDG_CONFIG_HOME/subagent-skills/config.toml`（默认 `~/.config/subagent-skills/config.toml`）
5. **内置默认值**

### 项目级配置示例（`.agents/subagent-skills.toml`）

```toml
# 同时追加到 Codex 和 Claude Code 的默认规则之后。
# 相对路径以当前 TOML 文件所在目录为基准解析。
extra_rules = ["project-rules.md"]

[codex]
# 锁定默认模型与推理强度（适合防止外部切模型工具改写 ~/.codex/config.toml 导致漂移）
model = "gpt-5.4"
effort = "high"
sandbox = "danger-full-access"

[claude]
# 可选：使用自定义 CLI 包装器时可指定命令名（自动探测 ~/.<cli> 配置目录）
cli = "claude"
model = "opus"
effort = "high"
sandbox = "danger-full-access"
```

更多示例见 [`examples/subagent-skills.toml`](examples/subagent-skills.toml)、[`examples/project-rules.md`](examples/project-rules.md) 和 [`examples/brief-example.md`](examples/brief-example.md)。

随时查看当前目录下生效的完整配置与规则文件：

```bash
uv run skills/codex-agent/scripts/codex_agent.py config
python3 skills/claude-agent/scripts/claude_agent.py config
```

### 规则叠加说明

- **默认**：内置 `default_rules.md` + 用户级 `extra_rules` + 项目级 `extra_rules` + 环境变量 `*_EXTRA_RULES` + 命令行 `--extra-rules`。
- **`--rules custom.md`**：用 `custom.md` 替换内置基础规则，仍保留 `extra_rules`。
- **`--rules ''`**：同时关闭基础规则与配置/环境变量里的 `extra_rules`，适合轻量一次性问答（Claude 的 `read-only` 模式下仍会保留只读保护约束）。

## 快速上手

### 委派代码任务给 Codex

```bash
CA="uv run ~/.agents/skills/codex-agent/scripts/codex_agent.py"

tid=$($CA start examples/brief-example.md fix-http-retry)
$CA peek "$tid" -n 20
$CA wait "$tid" /tmp/reply.md
$CA archive "$tid"
```

### 委派只读审查给 Claude Code

```bash
CLA="python3 ~/.agents/skills/claude-agent/scripts/claude_agent.py"

# 后台命名会话（claude agents 可见）
jid=$($CLA start review-brief.md pr-review --sandbox read-only)
$CLA wait "$jid" /tmp/review.md
$CLA rm "$jid"

# 无头快速审查 + 原生 JSON Schema 强校验
$CLA ask review-brief.md /tmp/review.json --sandbox read-only --schema schema.json --no-persist
```

## 测试

无需运行守护进程或消耗模型调用：

```bash
python3 -m unittest discover -s tests -v
uv run --python 3.11 --with websockets python -m unittest discover -s tests -v
```

## 协议

[MIT](LICENSE)
