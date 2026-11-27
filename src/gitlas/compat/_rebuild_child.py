"""Subprocess entry point for a single graphify rebuild.

Why a subprocess at all: graphify reads ``GRAPHIFY_OUT`` **once, at import time** --
its own ``paths.py`` says so explicitly ("set ``GRAPHIFY_OUT`` before the process
starts"). Mutating ``os.environ`` in-process after graphify is imported therefore does
nothing, and every repo and branch would silently share one output directory.

Running each rebuild in its own process with the env var preset is the mechanism
upstream intends, and it buys isolation per (repo, branch) for free. Rebuilds are slow
background work, so the spawn cost is irrelevant.

Protocol: one JSON object on stdin, one JSON object on stdout.
"""

from __future__ import annotations

import json
import sys
from pathlib import Path


def main() -> int:
    try:
        req = json.load(sys.stdin)
    except Exception as exc:  # pragma: no cover - defensive
        json.dump({"ok": False, "error": f"bad request: {exc}"}, sys.stdout)
        return 2

    root = Path(req["root"])
    changed = [Path(p) for p in req.get("changed") or []] or None

    try:
        # Imported late and inside the guard: this must happen only after the parent
        # has set GRAPHIFY_OUT in our environment.
        from graphify import watch

        from gitlas.compat.probe import call_supported

        changed_flag = call_supported(
            watch._rebuild_code,
            root,
            changed_paths=changed,
            force=bool(req.get("force", False)),
            no_cluster=bool(req.get("no_cluster", False)),
            acquire_lock=True,
            block_on_lock=True,
        )
    except Exception as exc:
        json.dump({"ok": False, "error": f"{type(exc).__name__}: {exc}"}, sys.stdout)
        return 1

    json.dump({"ok": True, "changed": bool(changed_flag)}, sys.stdout)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
