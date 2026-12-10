#!/usr/bin/env bash
set -euo pipefail

REPO_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
SKILLS_SRC="$REPO_DIR/skills"

MODE="symlink"
UNINSTALL=0
DRY_RUN=0
PROJECT_DIR=""
SELECTED_SKILLS=()
TARGETS=()

usage() {
  cat <<'EOF'
Install or uninstall subagent-skills into local agent skill directories.

Usage:
  ./install.sh [options]

Options:
  --skill <name>     Install/uninstall only the named skill (repeatable; default: all)
  --target <dir>     Install into an explicit skills directory (repeatable; overrides auto-detection)
  --project [dir]    Install into a project's .agents/skills directory (default: current directory)
  --copy             Copy skill directories instead of creating symlinks
  --uninstall        Remove installed skill symlinks/directories from target directories
  --dry-run          Print actions without modifying the filesystem
  -h, --help         Show this help message

Default targets (when neither --target nor --project is given):
  - ~/.agents/skills (always created if missing)
  - ~/.claude/skills (if ~/.claude exists)
  - ~/.codex/skills  (if ~/.codex exists)

Examples:
  ./install.sh
  ./install.sh --target ~/.claude/skills --target ~/.codex/skills
  ./install.sh --project /path/to/repo --copy
  ./install.sh --skill claude-agent --uninstall
EOF
}

while [[ $# -gt 0 ]]; do
  case "$1" in
    --skill)
      [[ $# -ge 2 ]] || { echo "error: --skill requires an argument" >&2; exit 2; }
      SELECTED_SKILLS+=("$2")
      shift 2
      ;;
    --target)
      [[ $# -ge 2 ]] || { echo "error: --target requires an argument" >&2; exit 2; }
      TARGETS+=("$2")
      shift 2
      ;;
    --project)
      if [[ $# -ge 2 && "$2" != -* ]]; then
        PROJECT_DIR="$2"
        shift 2
      else
        PROJECT_DIR="$PWD"
        shift
      fi
      ;;
    --copy)
      MODE="copy"
      shift
      ;;
    --uninstall)
      UNINSTALL=1
      shift
      ;;
    --dry-run)
      DRY_RUN=1
      shift
      ;;
    -h|--help)
      usage
      exit 0
      ;;
    *)
      echo "error: unknown option: $1" >&2
      usage >&2
      exit 2
      ;;
  esac
done

if [[ ${#SELECTED_SKILLS[@]} -eq 0 ]]; then
  for d in "$SKILLS_SRC"/*/; do
    [[ -d "$d" ]] || continue
    SELECTED_SKILLS+=("$(basename "$d")")
  done
fi

for skill in "${SELECTED_SKILLS[@]}"; do
  if [[ ! -f "$SKILLS_SRC/$skill/SKILL.md" ]]; then
    echo "error: unknown skill '$skill' (expected $SKILLS_SRC/$skill/SKILL.md)" >&2
    exit 1
  fi
done

if [[ -n "$PROJECT_DIR" ]]; then
  TARGETS+=("${PROJECT_DIR%/}/.agents/skills")
fi

if [[ ${#TARGETS[@]} -eq 0 ]]; then
  TARGETS+=("$HOME/.agents/skills")
  [[ -d "$HOME/.claude" ]] && TARGETS+=("$HOME/.claude/skills")
  [[ -d "$HOME/.codex" ]] && TARGETS+=("$HOME/.codex/skills")
fi

run_cmd() {
  if [[ $DRY_RUN -eq 1 ]]; then
    printf '[dry-run] %s\n' "$*"
  else
    "$@"
  fi
}

for target_raw in "${TARGETS[@]}"; do
  target="${target_raw/#\~/$HOME}"
  if [[ $UNINSTALL -eq 1 ]]; then
    for skill in "${SELECTED_SKILLS[@]}"; do
      dest="$target/$skill"
      if [[ -L "$dest" || -d "$dest" ]]; then
        run_cmd rm -rf "$dest"
        echo "removed  $dest"
      else
        echo "skip     $dest (not installed)"
      fi
    done
    continue
  fi

  run_cmd mkdir -p "$target"
  for skill in "${SELECTED_SKILLS[@]}"; do
    src="$SKILLS_SRC/$skill"
    dest="$target/$skill"
    if [[ -L "$dest" || -e "$dest" ]]; then
      run_cmd rm -rf "$dest"
    fi
    if [[ "$MODE" == "symlink" ]]; then
      run_cmd ln -s "$src" "$dest"
      echo "linked   $dest -> $src"
    else
      run_cmd cp -R "$src" "$dest"
      echo "copied   $dest <- $src"
    fi
  done
done
