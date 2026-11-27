"""Capability resolution for a fast-moving upstream.

graphify ships a release every 1-2 days (221 releases; the local install was 45
versions behind latest when this project was planned). Binding to import paths and
signatures at author time therefore breaks on a timescale of weeks.

So we do not pin and we do not assume. Each operation Gitlas needs is declared as an
ordered list of `Candidate`s -- public API first, private second, subprocess last --
and resolved once at import. What actually got used is recorded in a `Capability` and
printed by `gitlas doctor`, so upstream drift is a one-command diagnosis rather than a
stack trace in production.

Nothing here imports graphify at module scope; `adapter` drives resolution.
"""

from __future__ import annotations

import importlib
import inspect
from collections.abc import Callable, Iterable
from dataclasses import dataclass
from typing import Any, Literal

Kind = Literal["public", "private", "subprocess", "vendored", "missing"]


class CapabilityMissing(RuntimeError):
    """A required capability could not be resolved against the installed graphify."""


@dataclass(frozen=True)
class Candidate:
    """One way to satisfy a capability.

    `target` is either ``"module.path:attribute"`` or a callable (for subprocess and
    vendored fallbacks, which we own and which cannot drift).

    `requires_params` names parameters the resolved callable MUST accept. This is the
    check that matters: an upstream rename of ``changed_paths`` would silently turn our
    incremental rebuild into a full one, which is a correctness bug that no import check
    would catch. A candidate failing this test is skipped, not used.
    """

    kind: Kind
    target: str | Callable[..., Any]
    requires_params: frozenset[str] = frozenset()

    @property
    def label(self) -> str:
        if isinstance(self.target, str):
            return self.target
        return getattr(self.target, "__qualname__", repr(self.target))


@dataclass(frozen=True)
class Capability:
    name: str
    impl: Callable[..., Any] | None
    kind: Kind
    detail: str
    required: bool

    @property
    def ok(self) -> bool:
        return self.impl is not None

    def __call__(self, *args: Any, **kwargs: Any) -> Any:
        if self.impl is None:
            raise CapabilityMissing(
                f"capability {self.name!r} is unavailable against the installed graphify "
                f"({self.detail}). Run `gitlas doctor` for the full table."
            )
        return call_supported(self.impl, *args, **kwargs)


def _import_attr(dotted: str) -> Any:
    """Resolve ``"module.path:attribute"``. Returns None if either half is absent."""
    module_name, _, attr = dotted.partition(":")
    if not attr:
        raise ValueError(f"candidate target must be 'module:attr', got {dotted!r}")
    try:
        module = importlib.import_module(module_name)
    except Exception:
        return None
    return getattr(module, attr, None)


def _accepts(fn: Callable[..., Any], params: Iterable[str]) -> bool:
    """True if `fn` accepts every named parameter (directly or via **kwargs)."""
    wanted = set(params)
    if not wanted:
        return True
    try:
        sig = inspect.signature(fn)
    except (TypeError, ValueError):
        # Builtins and some C callables have no introspectable signature. Assume the
        # best rather than discarding an otherwise-good candidate.
        return True
    if any(p.kind is inspect.Parameter.VAR_KEYWORD for p in sig.parameters.values()):
        return True
    return wanted.issubset(sig.parameters)


def resolve(name: str, candidates: Iterable[Candidate], *, required: bool = False) -> Capability:
    """Return the first candidate that both resolves and accepts its required params."""
    tried: list[str] = []
    for cand in candidates:
        impl = cand.target if callable(cand.target) else _import_attr(cand.target)
        if impl is None or not callable(impl):
            tried.append(f"{cand.label} (absent)")
            continue
        if not _accepts(impl, cand.requires_params):
            missing = sorted(set(cand.requires_params) - set(_param_names(impl)))
            tried.append(f"{cand.label} (missing params: {', '.join(missing)})")
            continue
        return Capability(
            name=name, impl=impl, kind=cand.kind, detail=cand.label, required=required
        )

    detail = "; ".join(tried) if tried else "no candidates declared"
    if required:
        raise CapabilityMissing(
            f"required capability {name!r} could not be resolved. Tried: {detail}. "
            f"This usually means an incompatible graphify release -- see CONTEXT.md "
            f"section 2 and the upstream drift log."
        )
    return Capability(name=name, impl=None, kind="missing", detail=detail, required=False)


def _param_names(fn: Callable[..., Any]) -> set[str]:
    try:
        return set(inspect.signature(fn).parameters)
    except (TypeError, ValueError):
        return set()


def call_supported(fn: Callable[..., Any], /, *args: Any, **kwargs: Any) -> Any:
    """Call `fn`, dropping keyword arguments its signature does not accept.

    This is what makes an upstream release that *removes* an optional parameter a no-op
    for us instead of a TypeError. It deliberately does not invent values for new
    required parameters -- that is a real incompatibility and should surface loudly.
    """
    try:
        sig = inspect.signature(fn)
    except (TypeError, ValueError):
        return fn(*args, **kwargs)

    if any(p.kind is inspect.Parameter.VAR_KEYWORD for p in sig.parameters.values()):
        return fn(*args, **kwargs)

    accepted = {
        n
        for n, p in sig.parameters.items()
        if p.kind
        in (
            inspect.Parameter.POSITIONAL_OR_KEYWORD,
            inspect.Parameter.KEYWORD_ONLY,
        )
    }
    return fn(*args, **{k: v for k, v in kwargs.items() if k in accepted})
