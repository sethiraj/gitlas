"""The post-commit hook: append one line, exit.

Gitlas's hook does strictly less than graphify's, on purpose. graphify's post-commit
launches a detached rebuild; ours appends ``{"repo": ..., "sha": ...}`` to the vault
queue and returns. Indexing then happens in the refresher, where nobody is waiting for
it. A hook that rebuilds is a hook that eventually makes ``git commit`` feel slow, and
the moment it does, people uninstall it.

Two rules matter more than the script itself:

* **Chain, never clobber.** graphify writes to the same file. We append a delimited
  block and leave everything else alone, so both tools coexist.
* **Never fail the commit.** Every line exits zero. A broken vault must not stop someone
  committing.
"""

from __future__ import annotations

import stat
from pathlib import Path

from gitlas.config import Settings
from gitlas.git import plumbing

__all__ = ["HookStatus", "install", "status", "uninstall"]

_START = "# >>> gitlas hook >>>"
_END = "# <<< gitlas hook <<<"

_TEMPLATE = """{start}
# Appends one line to the gitlas queue and exits. No indexing happens here -- the
# refresher picks this up out of band, so committing is never slowed down.
# Every command is guarded: this hook must never fail a commit.
if [ "${{GITLAS_SKIP_HOOK:-0}}" != "1" ]; then
  _gitlas_queue='{queue}'
  _gitlas_repo='{repo_id}'
  _gitlas_sha=$(git rev-parse HEAD 2>/dev/null || echo "")
  if [ -n "$_gitlas_sha" ]; then
    mkdir -p "$(dirname "$_gitlas_queue")" 2>/dev/null || true
    printf '{{"repo":"%s","sha":"%s"}}\\n' "$_gitlas_repo" "$_gitlas_sha" \\
      >> "$_gitlas_queue" 2>/dev/null || true
  fi
fi
{end}
"""

#: post-merge and post-checkout matter as much as post-commit: pulling or switching
#: branches changes the tree without creating a commit locally.
HOOK_NAMES = ("post-commit", "post-merge", "post-checkout")


class HookStatus:
    def __init__(self, name: str, path: Path) -> None:
        self.name = name
        self.path = path

    @property
    def exists(self) -> bool:
        return self.path.exists()

    @property
    def installed(self) -> bool:
        return self.exists and _START in self.path.read_text(encoding="utf-8", errors="replace")

    @property
    def has_other_content(self) -> bool:
        """True when something other than our block lives in this hook (e.g. graphify's)."""
        if not self.exists:
            return False
        body = _strip_block(self.path.read_text(encoding="utf-8", errors="replace"))
        meaningful = [
            ln
            for ln in body.splitlines()
            if ln.strip() and not ln.strip().startswith("#") and ln.strip() != "#!/bin/sh"
        ]
        return bool(meaningful)


def _hooks_dir(root: Path) -> Path:
    """Resolve the real hooks directory, honouring core.hooksPath and worktrees."""
    configured = plumbing.run_git(root, "config", "--get", "core.hooksPath", check=False)
    if configured.returncode == 0 and configured.stdout.strip():
        candidate = Path(configured.stdout.strip())
        return candidate if candidate.is_absolute() else root / candidate

    common = plumbing.run_git(root, "rev-parse", "--git-common-dir", check=False)
    git_dir = common.stdout.strip() if common.returncode == 0 and common.stdout.strip() else ".git"
    base = Path(git_dir)
    return (base if base.is_absolute() else root / base) / "hooks"


def _strip_block(text: str) -> str:
    """Remove our delimited block, leaving anyone else's hook content untouched."""
    if _START not in text:
        return text
    before, _, rest = text.partition(_START)
    _, _, after = rest.partition(_END)
    return (before.rstrip("\n") + "\n" + after.lstrip("\n")).strip("\n") + "\n"


def install(settings: Settings, repo_id: str, root: Path) -> list[str]:
    """Install (or refresh) the hooks. Returns the hook names written."""
    hooks_dir = _hooks_dir(root)
    hooks_dir.mkdir(parents=True, exist_ok=True)

    block = _TEMPLATE.format(
        start=_START,
        end=_END,
        queue=str(settings.queue_path).replace("\\", "/"),
        repo_id=repo_id,
    )

    written: list[str] = []
    for name in HOOK_NAMES:
        path = hooks_dir / name
        existing = path.read_text(encoding="utf-8", errors="replace") if path.exists() else ""
        # Replacing our own block keeps install idempotent and lets the queue path change.
        body = _strip_block(existing) if _START in existing else existing
        if not body.strip():
            body = "#!/bin/sh\n"
        elif not body.startswith("#!"):
            body = "#!/bin/sh\n" + body
        path.write_text(body.rstrip("\n") + "\n\n" + block, encoding="utf-8", newline="\n")
        path.chmod(path.stat().st_mode | stat.S_IXUSR | stat.S_IXGRP | stat.S_IXOTH)
        written.append(name)
    return written


def uninstall(root: Path) -> list[str]:
    """Remove only our block. Anything else in the hook survives."""
    hooks_dir = _hooks_dir(root)
    removed: list[str] = []
    for name in HOOK_NAMES:
        path = hooks_dir / name
        if not path.exists():
            continue
        text = path.read_text(encoding="utf-8", errors="replace")
        if _START not in text:
            continue
        stripped = _strip_block(text)
        if stripped.strip() in ("", "#!/bin/sh"):
            path.unlink()
        else:
            path.write_text(stripped, encoding="utf-8", newline="\n")
        removed.append(name)
    return removed


def status(root: Path) -> list[HookStatus]:
    hooks_dir = _hooks_dir(root)
    return [HookStatus(name, hooks_dir / name) for name in HOOK_NAMES]
