"""Bidirectional sync & CI parity check between .opencode/ and .agents/."""

from __future__ import annotations

import argparse
import shutil
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
SHARED_SUBPATHS: tuple[str, ...] = (
    "agents",
    "commands",
    "skills/aeterna-handoff",
    "skills/aeterna-invariants",
    "skills/aeterna-milestone-gate",
    "skills/aeterna-task-protocol",
    "skills/aeterna-verify",
)


def _norm_bytes(path: Path) -> bytes:
    """Normalize CRLF/LF for cross-OS parity comparison."""
    return path.read_bytes().replace(b"\r\n", b"\n")


def _collect_files(base: Path) -> dict[str, Path]:
    out: dict[str, Path] = {}
    for sub in SHARED_SUBPATHS:
        root_sub = base / sub
        if not root_sub.exists():
            continue
        for p in sorted(root_sub.rglob("*")):
            if p.is_file():
                rel = p.relative_to(base).as_posix()
                out[rel] = p
    return out


def check_sync(opencode_dir: Path, agents_dir: Path) -> list[str]:
    """Return list of out-of-sync relative paths between .opencode and .agents."""
    left = _collect_files(opencode_dir)
    right = _collect_files(agents_dir)
    diffs: list[str] = []
    for rel in sorted(set(left) | set(right)):
        if rel not in left or rel not in right:
            diffs.append(f"missing:{rel}")
        elif _norm_bytes(left[rel]) != _norm_bytes(right[rel]):
            diffs.append(f"mismatch:{rel}")
    return diffs


def sync_dirs(
    opencode_dir: Path,
    agents_dir: Path,
    *,
    direction: str = "newest",
) -> list[str]:
    """Synchronize shared files between .opencode and .agents; return copied paths."""
    left = _collect_files(opencode_dir)
    right = _collect_files(agents_dir)
    copied: list[str] = []

    for rel in sorted(set(left) | set(right)):
        l_path = left.get(rel)
        r_path = right.get(rel)
        dst_l = opencode_dir / rel
        dst_r = agents_dir / rel

        if l_path is not None and r_path is None:
            dst_r.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(l_path, dst_r)
            copied.append(f".opencode->{rel}")
        elif r_path is not None and l_path is None:
            dst_l.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(r_path, dst_l)
            copied.append(f".agents->{rel}")
        elif l_path is not None and r_path is not None and _norm_bytes(l_path) != _norm_bytes(r_path):
            if direction == "opencode-to-agents":
                shutil.copy2(l_path, dst_r)
                copied.append(f".opencode->{rel}")
            elif direction == "agents-to-opencode":
                shutil.copy2(r_path, dst_l)
                copied.append(f".agents->{rel}")
            else:
                if l_path.stat().st_mtime >= r_path.stat().st_mtime:
                    shutil.copy2(l_path, dst_r)
                    copied.append(f".opencode->{rel}")
                else:
                    shutil.copy2(r_path, dst_l)
                    copied.append(f".agents->{rel}")
    return copied


def install_pre_commit_hook(repo_root: Path) -> Path:
    """Install local .git/hooks/pre-commit to auto-sync .opencode and .agents."""
    hook_path = repo_root / ".git" / "hooks" / "pre-commit"
    hook_path.parent.mkdir(parents=True, exist_ok=True)
    script = (
        "#!/bin/sh\n"
        "set -e\n"
        "changed=$(git diff --cached --name-only)\n"
        "if echo \"$changed\" | grep -qE '^(\\.(opencode|agents))/'; then\n"
        "  uv run python scripts/sync_agents.py --direction newest\n"
        "  git add .agents/agents .agents/commands .agents/skills .opencode/agents .opencode/commands .opencode/skills\n"
        "fi\n"
    )
    hook_path.write_text(script, encoding="utf-8")
    return hook_path


def main() -> int:
    parser = argparse.ArgumentParser(description="Sync .opencode and .agents configs")
    parser.add_argument("--check", action="store_true", help="Exit 1 if out of sync")
    parser.add_argument(
        "--direction",
        choices=("newest", "opencode-to-agents", "agents-to-opencode"),
        default="newest",
    )
    parser.add_argument("--install-hook", action="store_true")
    args = parser.parse_args()

    opencode_dir = ROOT / ".opencode"
    agents_dir = ROOT / ".agents"

    if args.install_hook:
        hp = install_pre_commit_hook(ROOT)
        print(f"Installed pre-commit hook at {hp}")
        return 0

    if args.check:
        diffs = check_sync(opencode_dir, agents_dir)
        if diffs:
            print("OUT_OF_SYNC:", ", ".join(diffs))
            return 1
        print("SYNC_OK: .opencode and .agents are identical across shared configs")
        return 0

    copied = sync_dirs(opencode_dir, agents_dir, direction=args.direction)
    print(f"Synced {len(copied)} file(s): {copied}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
