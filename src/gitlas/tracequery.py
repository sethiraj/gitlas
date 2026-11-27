"""Reading the traceability graph back out.

Two directions and one coverage report, which between them are the questions no code
graph in this space can answer:

* forward -- "REQ-142: what implements it, what covers it?"
* backward -- "this function: what requirement is it here for?"
* coverage -- "which requirements have no implementation, or no test?"

That last one is the query the requirements-traceability literature keeps naming as the
point of the exercise, and it falls straight out of the edge table.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import TYPE_CHECKING

if TYPE_CHECKING:  # pragma: no cover
    import sqlite3

__all__ = ["Coverage", "Hop", "TraceView", "backward", "coverage", "forward"]


@dataclass(frozen=True)
class Hop:
    uid: str
    label: str
    kind: str  # "artifact" | "code" | "test"
    relation: str
    tier: str
    confidence: float
    evidence: str
    source_file: str | None = None
    source_location: str | None = None

    def render(self) -> str:
        where = f" [{self.source_file}{':' + self.source_location if self.source_location else ''}]"
        return (
            f"{self.relation.upper()} {self.label}{where if self.source_file else ''} "
            f"(tier {self.tier}, confidence {self.confidence:.2f})"
        )


@dataclass
class TraceView:
    target: str
    resolved: str | None
    implementations: list[Hop] = field(default_factory=list)
    tests: list[Hop] = field(default_factory=list)
    requirements: list[Hop] = field(default_factory=list)
    decisions: list[Hop] = field(default_factory=list)

    @property
    def empty(self) -> bool:
        return not (self.implementations or self.tests or self.requirements or self.decisions)

    def render(self, *, show_evidence: bool = True) -> str:
        if self.resolved is None:
            return f"# no artifact or symbol matched '{self.target}'"
        lines = [f"# trace: {self.target}"]
        sections = (
            ("IMPLEMENTED BY", self.implementations),
            ("COVERED BY", self.tests),
            ("IMPLEMENTS", self.requirements),
            ("DECIDED BY", self.decisions),
        )
        for heading, hops in sections:
            if not hops:
                continue
            lines.append(f"\n{heading}:")
            for hop in hops:
                lines.append(f"  {hop.render()}")
                if show_evidence and hop.evidence:
                    # Evidence is the whole contract: an edge you cannot check is a bug.
                    lines.append(f"      evidence: {hop.evidence[:160]}")
        if self.empty:
            lines.append("\n  (no traceability edges - see `gitlas trace --coverage`)")
        return "\n".join(lines)


def _artifact_row(conn: sqlite3.Connection, repo_id: str, artifact_id: str):
    return conn.execute(
        "SELECT * FROM artifacts WHERE repo_id = ? AND artifact_id = ?",
        (repo_id, artifact_id.upper()),
    ).fetchone()


def _node_rows(conn: sqlite3.Connection, repo_id: str, needle: str):
    """Resolve a symbol by exact label first, then by prefix. Live rows only."""
    exact = conn.execute(
        """
        SELECT * FROM node_identity
        WHERE repo_id = ? AND removed_at_sha IS NULL
          AND (label = ? OR label = ? || '()')
        """,
        (repo_id, needle, needle),
    ).fetchall()
    if exact:
        return exact
    return conn.execute(
        """
        SELECT * FROM node_identity
        WHERE repo_id = ? AND removed_at_sha IS NULL AND label LIKE ? || '%'
        LIMIT 10
        """,
        (repo_id, needle),
    ).fetchall()


def _describe(
    conn: sqlite3.Connection, repo_id: str, uid: str
) -> tuple[str, str, str | None, str | None]:
    """(label, kind, source_file, source_location) for either kind of uid."""
    if uid.startswith("art:"):
        artifact_id = uid.rsplit(":", 1)[-1]
        row = _artifact_row(conn, repo_id, artifact_id)
        if row:
            title = row["title"] or ""
            label = f"{row['artifact_id']}{' - ' + title if title else ''}"
            return label, "artifact", row["source_file"], row["source_location"]
        return artifact_id, "artifact", None, None

    row = conn.execute(
        "SELECT label, source_file FROM node_identity WHERE stable_uid = ?", (uid,)
    ).fetchone()
    if row is None:
        return uid, "code", None, None
    from gitlas.artifacts.classify import is_test_path

    source = row["source_file"]
    return row["label"], ("test" if source and is_test_path(source) else "code"), source, None


def _hops(conn: sqlite3.Connection, repo_id: str, uid: str, *, outgoing: bool) -> list[Hop]:
    column, other = ("src_uid", "dst_uid") if outgoing else ("dst_uid", "src_uid")
    rows = conn.execute(
        f"SELECT * FROM trace_edges WHERE {column} = ? ORDER BY confidence DESC", (uid,)
    ).fetchall()
    hops = []
    for row in rows:
        label, kind, source_file, source_location = _describe(conn, repo_id, row[other])
        hops.append(
            Hop(
                uid=row[other],
                label=label,
                kind=kind,
                relation=row["relation"],
                tier=row["tier"],
                confidence=row["confidence"],
                evidence=row["evidence"] or "",
                source_file=source_file,
                source_location=source_location,
            )
        )
    return hops


def forward(conn: sqlite3.Connection, repo_id: str, artifact_id: str) -> TraceView:
    """From a requirement to the code that implements it and the tests that cover it."""
    from gitlas.artifacts.trace import artifact_uid

    normalised = artifact_id.upper().replace("_", "-")
    row = _artifact_row(conn, repo_id, normalised)
    uid = artifact_uid(repo_id, normalised)

    incoming = _hops(conn, repo_id, uid, outgoing=False)
    if row is None and not incoming:
        return TraceView(target=artifact_id, resolved=None)

    view = TraceView(target=normalised, resolved=uid)
    for hop in incoming:
        if hop.relation == "covers" or hop.kind == "test":
            view.tests.append(hop)
        else:
            view.implementations.append(hop)
    view.decisions = [
        h for h in _hops(conn, repo_id, uid, outgoing=True) if h.relation == "decides"
    ]
    return view


def backward(conn: sqlite3.Connection, repo_id: str, symbol: str) -> TraceView:
    """From a symbol back to the requirements and decisions it exists for."""
    rows = _node_rows(conn, repo_id, symbol)
    if not rows:
        return TraceView(target=symbol, resolved=None)

    view = TraceView(target=symbol, resolved=rows[0]["stable_uid"])
    for row in rows:
        uid = row["stable_uid"]
        for hop in _hops(conn, repo_id, uid, outgoing=True):
            if hop.kind == "artifact":
                (view.decisions if hop.relation == "decides" else view.requirements).append(hop)
            elif hop.relation == "covers":
                view.tests.append(hop)
        for hop in _hops(conn, repo_id, uid, outgoing=False):
            if hop.relation == "covers":
                view.tests.append(hop)
            elif hop.relation == "decides":
                view.decisions.append(hop)
    return view


@dataclass
class Coverage:
    total: int
    implemented: int
    tested: int
    unimplemented: list[tuple[str, str]] = field(default_factory=list)
    untested: list[tuple[str, str]] = field(default_factory=list)

    def render(self) -> str:
        if self.total == 0:
            return (
                "no artifacts found.\n"
                "  Gitlas identifies requirements by id (REQ-1, ADR-7, US-12) in a document's\n"
                "  front-matter, filename or heading. A repo without that convention has\n"
                "  nothing to trace -- this is a finding about the repo, not an error."
            )
        lines = [
            f"{self.total} artifact(s): "
            f"{self.implemented} implemented ({self.implemented / self.total:.0%}), "
            f"{self.tested} covered by tests ({self.tested / self.total:.0%})"
        ]
        if self.unimplemented:
            lines.append("\nNO IMPLEMENTATION:")
            lines += [f"  {aid}  {title or ''}".rstrip() for aid, title in self.unimplemented]
        if self.untested:
            lines.append("\nNO TEST COVERAGE:")
            lines += [f"  {aid}  {title or ''}".rstrip() for aid, title in self.untested]
        return "\n".join(lines)


def coverage(conn: sqlite3.Connection, repo_id: str, kind: str | None = None) -> Coverage:
    """Which artifacts have no implementation, and which have no test.

    The query the traceability literature holds up as the reason to build one of these
    graphs at all, and it is three joins once the edges exist.
    """
    query = "SELECT artifact_id, title FROM artifacts WHERE repo_id = ?"
    params: list[str] = [repo_id]
    if kind:
        query += " AND kind = ?"
        params.append(kind)
    rows = conn.execute(query + " ORDER BY artifact_id", params).fetchall()

    from gitlas.artifacts.trace import artifact_uid

    unimplemented: list[tuple[str, str]] = []
    untested: list[tuple[str, str]] = []
    implemented = tested = 0

    for row in rows:
        uid = artifact_uid(repo_id, row["artifact_id"])
        relations = {
            r["relation"]
            for r in conn.execute(
                "SELECT DISTINCT relation FROM trace_edges WHERE dst_uid = ?", (uid,)
            ).fetchall()
        }
        if "implements" in relations:
            implemented += 1
        else:
            unimplemented.append((row["artifact_id"], row["title"]))
        if "covers" in relations:
            tested += 1
        else:
            untested.append((row["artifact_id"], row["title"]))

    return Coverage(
        total=len(rows),
        implemented=implemented,
        tested=tested,
        unimplemented=unimplemented,
        untested=untested,
    )
