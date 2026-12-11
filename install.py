#!/usr/bin/env python3
"""Cross-platform installer for subagent-skills (macOS, Linux, and Windows).

Uses symlinks by default; on Windows without symlink privileges, falls back to
NTFS directory junctions (or copies if junctions are unavailable).
"""

from __future__ import annotations

import argparse
import contextlib
import os
import shutil
import stat
import sys
from pathlib import Path

REPO_DIR = Path(__file__).resolve().parent
SKILLS_SRC = REPO_DIR / 'skills'


def _configure_stdio() -> None:
    for stream in (sys.stdout, sys.stderr):
        if hasattr(stream, 'reconfigure'):
            with contextlib.suppress(Exception):
                stream.reconfigure(encoding='utf-8', errors='replace')


def discover_skills(skills_src: Path = SKILLS_SRC) -> list[str]:
    if not skills_src.is_dir():
        return []
    return sorted(d.name for d in skills_src.iterdir() if d.is_dir() and (d / 'SKILL.md').is_file())


def default_targets(home: Path | None = None) -> list[Path]:
    home_dir = home or Path.home()
    targets = [home_dir / '.agents' / 'skills']
    if (home_dir / '.claude').is_dir():
        targets.append(home_dir / '.claude' / 'skills')
    if (home_dir / '.codex').is_dir():
        targets.append(home_dir / '.codex' / 'skills')
    return targets


def is_link_or_junction(path: Path) -> bool:
    if path.is_symlink():
        return True
    if sys.platform == 'win32':
        if hasattr(os.path, 'isjunction') and os.path.isjunction(path):
            return True
        try:
            st = os.lstat(path)
            return bool(getattr(st, 'st_file_attributes', 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT)
        except OSError:
            return False
    return False


def path_exists_or_link(path: Path) -> bool:
    return is_link_or_junction(path) or path.exists()


def remove_existing(path: Path) -> None:
    if is_link_or_junction(path):
        try:
            os.unlink(path)
        except OSError:
            os.rmdir(path)
    elif path.is_dir():
        shutil.rmtree(path)
    elif path.exists():
        path.unlink()


def copy_skill(src: Path, dst: Path) -> None:
    shutil.copytree(src, dst, ignore=shutil.ignore_patterns('__pycache__', '*.pyc'))


def link_skill(src: Path, dst: Path) -> str:
    """Create a symlink (or Windows NTFS junction fallback) pointing dst -> src."""
    if sys.platform != 'win32':
        os.symlink(src, dst)
        return 'linked'

    try:
        os.symlink(src, dst, target_is_directory=True)
        return 'linked'
    except OSError as exc:
        if getattr(exc, 'winerror', None) != 1314:
            raise

    # Windows without Developer Mode / Administrator privileges: use NTFS directory junction.
    try:
        import _winapi

        _winapi.CreateJunction(str(src), str(dst))
        return 'junction'
    except (ImportError, AttributeError, OSError):
        copy_skill(src, dst)
        return 'copied'


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description='Install or uninstall subagent-skills into local agent skill directories (macOS, Linux, Windows).'
    )
    parser.add_argument(
        '--skill',
        dest='skills',
        action='append',
        default=[],
        help='Install/uninstall only the named skill (repeatable; default: all)',
    )
    parser.add_argument(
        '--target',
        dest='targets',
        action='append',
        default=[],
        help='Install into an explicit skills directory (repeatable; overrides auto-detection)',
    )
    parser.add_argument(
        '--project',
        nargs='?',
        const='.',
        default=None,
        help="Install into a project's .agents/skills directory (default: current directory)",
    )
    parser.add_argument('--copy', action='store_true', help='Copy skill directories instead of creating links')
    parser.add_argument('--uninstall', action='store_true', help='Remove installed skill links/directories from targets')
    parser.add_argument('--dry-run', action='store_true', help='Print actions without modifying the filesystem')
    return parser


def run_install(
    argv: list[str] | None = None,
    *,
    skills_src: Path = SKILLS_SRC,
    home: Path | None = None,
) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)

    selected = list(args.skills) if args.skills else discover_skills(skills_src)
    for skill in selected:
        if not (skills_src / skill / 'SKILL.md').is_file():
            sys.stderr.write(f"error: unknown skill '{skill}' (expected {skills_src / skill / 'SKILL.md'})\n")
            return 1

    targets: list[Path] = [Path(t).expanduser() for t in args.targets]
    if args.project is not None:
        targets.append(Path(args.project).expanduser().resolve() / '.agents' / 'skills')
    if not targets:
        targets = default_targets(home)

    for target in targets:
        if args.uninstall:
            for skill in selected:
                src = (skills_src / skill).resolve()
                dest = target / skill
                if path_exists_or_link(dest):
                    if not is_link_or_junction(dest) and dest.exists() and dest.resolve() == src:
                        print(f'skip     {dest} (same as source)')
                        continue
                    if args.dry_run:
                        print(f'[dry-run] remove {dest}')
                    else:
                        remove_existing(dest)
                    print(f'removed  {dest}')
                else:
                    print(f'skip     {dest} (not installed)')
            continue

        if args.dry_run:
            if not target.exists():
                print(f'[dry-run] mkdir -p {target}')
        else:
            target.mkdir(parents=True, exist_ok=True)

        for skill in selected:
            src = (skills_src / skill).resolve()
            dest = target / skill
            if not is_link_or_junction(dest) and dest.exists() and dest.resolve() == src:
                print(f'skip     {dest} (same as source)')
                continue

            if args.dry_run:
                if path_exists_or_link(dest):
                    print(f'[dry-run] remove {dest}')
                if args.copy:
                    print(f'[dry-run] copy {dest} <- {src}')
                    print(f'copied   {dest} <- {src}')
                else:
                    print(f'[dry-run] link {dest} -> {src}')
                    print(f'linked   {dest} -> {src}')
                continue

            if path_exists_or_link(dest):
                remove_existing(dest)
            if args.copy:
                copy_skill(src, dest)
                print(f'copied   {dest} <- {src}')
            else:
                mode = link_skill(src, dest)
                if mode == 'copied':
                    print(f'copied   {dest} <- {src} (symlink/junction unavailable)')
                elif mode == 'junction':
                    print(f'junction {dest} -> {src}')
                else:
                    print(f'linked   {dest} -> {src}')

    return 0


def main() -> None:
    _configure_stdio()
    sys.exit(run_install())


if __name__ == '__main__':
    main()
