"""Every tunable in one place.

Until now each module owned its own constants, which made them impossible to change
without editing code and, in one case, impossible to change at all: artifact ID prefixes
were accepted by ``trace.build`` but never passed to it by ``sync``. A server needs these
editable per organisation, through a settings screen, without a deploy.

The defaults are exactly the values the benchmark runs were measured with (CONTEXT.md
section 5). Changing a default is a behaviour change, not a refactor, and must be
re-benchmarked before it ships.

Plain frozen dataclasses on purpose: they can be validated, stored as JSON, compared,
and passed across threads without anyone mutating a shared copy underneath a request.
"""

from __future__ import annotations

import re
from dataclasses import asdict, dataclass, field, fields, is_dataclass, replace
from typing import Any

from gitlas.artifacts.ids import DEFAULT_PREFIXES

__all__ = [
    "ConfigError",
    "GitlasConfig",
    "LimitsConfig",
    "RetrievalConfig",
    "SyncConfig",
    "TraceConfig",
]

_PREFIX_SHAPE = re.compile(r"^[A-Z][A-Z0-9]{0,9}$")


class ConfigError(ValueError):
    """A setting is unknown or out of range. The message names the field."""


@dataclass(frozen=True)
class RetrievalConfig:
    """How a question is matched to nodes. See ``retrieve/pack.py`` for the reasoning."""

    #: Field weights: label > path > doc text. Inverting them lets a chatty docstring
    #: outrank the function actually named in the question.
    w_label: float = 10.0
    w_path: float = 2.0
    w_doc: float = 1.5
    #: How relevant a two-hop node must be, relative to the best match, to earn tokens.
    #: Picked at the measured knee where direct-question recall still held at 100%.
    far_score_fraction: float = 0.02
    max_seeds: int = 3
    #: A seed must score at least this fraction of the best match.
    seed_cliff: float = 0.2


@dataclass(frozen=True)
class TraceConfig:
    """Which identifiers count as SDLC artifacts, and how commit evidence is weighed."""

    #: Allowlist, never an open pattern: ``[A-Z]+-\\d+`` also matches UTF-8 and SHA-1.
    prefixes: tuple[str, ...] = DEFAULT_PREFIXES
    #: A commit touching more files than this is a refactor that mentions a ticket, not
    #: evidence that every file implements it.
    max_commit_fanout: int = 25
    #: Most recent commits examined for artifact references on each sync.
    commits_scanned: int = 200


@dataclass(frozen=True)
class SyncConfig:
    """When an incremental sync gives up and rebuilds, and how many branches are kept."""

    #: Past this share of the tree changed, a clean rebuild beats an incremental merge.
    escalate_ratio: float = 0.4
    escalate_floor: int = 2000
    #: Branch graphs kept per repository (the indexed branch always survives). 0 keeps
    #: every branch ever indexed, which is how the library behaved before servers.
    branch_retention: int = 3


@dataclass(frozen=True)
class LimitsConfig:
    """Bounds on what a caller may ask for. One bad call must not flood its own context."""

    min_budget: int = 100
    max_budget: int = 20_000
    max_depth: int = 4
    max_source_lines: int = 400
    max_refs: int = 20


@dataclass(frozen=True)
class GitlasConfig:
    retrieval: RetrievalConfig = field(default_factory=RetrievalConfig)
    trace: TraceConfig = field(default_factory=TraceConfig)
    sync: SyncConfig = field(default_factory=SyncConfig)
    limits: LimitsConfig = field(default_factory=LimitsConfig)
    #: Repo graphs kept resident in memory at once.
    graph_capacity: int = 8
    #: True when serving many users from managed clones. Disables anything that reads a
    #: working tree as if it were the caller's: on a server it is the server's checkout.
    server_mode: bool = False

    def __post_init__(self) -> None:
        self.validate()

    # ---------------------------------------------------------------- validation

    def validate(self) -> None:
        r, t, s, lim = self.retrieval, self.trace, self.sync, self.limits
        checks: list[tuple[bool, str]] = [
            (r.w_label > 0 and r.w_path > 0 and r.w_doc > 0, "retrieval weights must be > 0"),
            (0 <= r.far_score_fraction < 1, "retrieval.far_score_fraction must be in [0, 1)"),
            (r.max_seeds >= 1, "retrieval.max_seeds must be >= 1"),
            (0 < r.seed_cliff <= 1, "retrieval.seed_cliff must be in (0, 1]"),
            (bool(t.prefixes), "trace.prefixes must not be empty"),
            (t.max_commit_fanout >= 1, "trace.max_commit_fanout must be >= 1"),
            (t.commits_scanned >= 1, "trace.commits_scanned must be >= 1"),
            (0 < s.escalate_ratio <= 1, "sync.escalate_ratio must be in (0, 1]"),
            (s.escalate_floor >= 0, "sync.escalate_floor must be >= 0"),
            (s.branch_retention >= 0, "sync.branch_retention must be >= 0"),
            (lim.min_budget >= 1, "limits.min_budget must be >= 1"),
            (lim.max_budget >= lim.min_budget, "limits.max_budget must be >= min_budget"),
            (1 <= lim.max_depth <= 8, "limits.max_depth must be in [1, 8]"),
            (lim.max_source_lines >= 1, "limits.max_source_lines must be >= 1"),
            (lim.max_refs >= 1, "limits.max_refs must be >= 1"),
            (self.graph_capacity >= 1, "graph_capacity must be >= 1"),
        ]
        for ok, message in checks:
            if not ok:
                raise ConfigError(message)
        for prefix in t.prefixes:
            if not isinstance(prefix, str) or not _PREFIX_SHAPE.match(prefix):
                raise ConfigError(
                    f"trace.prefixes: {prefix!r} must be 1-10 upper-case letters/digits, "
                    "starting with a letter"
                )

    # --------------------------------------------------------------- persistence

    def to_dict(self) -> dict[str, Any]:
        data = asdict(self)
        data["trace"]["prefixes"] = list(self.trace.prefixes)
        return data

    @classmethod
    def from_dict(cls, data: dict[str, Any] | None, *, base: GitlasConfig | None = None):
        """Overlay `data` on `base` (or the defaults). Unknown keys are an error.

        Rejecting unknown keys matters more than it looks: a typo in a settings payload
        that silently does nothing is a security setting that silently is not applied.
        """
        return _overlay(base or cls(), data or {}, path="")


def _overlay(obj: Any, data: dict[str, Any], *, path: str) -> Any:
    if not isinstance(data, dict):
        raise ConfigError(f"{path or 'config'} must be an object")
    known = {f.name: f for f in fields(obj)}
    changes: dict[str, Any] = {}
    for key, value in data.items():
        where = f"{path}.{key}" if path else key
        if key not in known:
            raise ConfigError(f"unknown setting: {where}")
        current = getattr(obj, key)
        if is_dataclass(current):
            changes[key] = _overlay(current, value, path=where)
        else:
            changes[key] = _coerce(current, value, where)
    try:
        return replace(obj, **changes)
    except ConfigError:
        raise
    except (TypeError, ValueError) as exc:
        raise ConfigError(f"{path or 'config'}: {exc}") from exc


def _coerce(current: Any, value: Any, where: str) -> Any:
    """Accept JSON-shaped values; refuse anything that would change the type."""
    if isinstance(current, bool):
        if not isinstance(value, bool):
            raise ConfigError(f"{where} must be true or false")
        return value
    if isinstance(current, int):
        if isinstance(value, bool) or not isinstance(value, int):
            raise ConfigError(f"{where} must be an integer")
        return value
    if isinstance(current, float):
        if isinstance(value, bool) or not isinstance(value, int | float):
            raise ConfigError(f"{where} must be a number")
        return float(value)
    if isinstance(current, tuple):
        if not isinstance(value, list | tuple):
            raise ConfigError(f"{where} must be a list")
        return tuple(str(v).strip().upper() for v in value)
    return value
