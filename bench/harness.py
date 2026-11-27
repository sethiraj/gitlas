"""Two-arm benchmark harness.

## What this measures, and what it does not

The claim Gitlas has to defend is *quality parity at fewer tokens*. The published number
for this category is 10x fewer tokens at **83% answer quality versus 92%** for a plain
file-reading agent -- nine points of accuracy traded away, with only the token half
reported. So a token number without a correctness number is not a result here, and
``report()`` refuses to print one.

This harness measures the part that is deterministic:

* **Arm B (Gitlas)** is real. It builds an actual context pack and counts its actual
  tokens with a real tokeniser.
* **Recall** is real. A rubric names the files and symbols that must appear for the
  question to be answerable; we check whether the pack contains them. A pack that is
  cheap and missing the answer scores zero, which is the point.
* **Arm A (baseline)** is **modelled, not measured**, and every record says so. The model
  is the *minimum* an unaided agent could spend: the tokens of exactly the files the
  rubric names, with no wrong turns, no greps, and nothing re-read.

That last choice is deliberate and it works against us. Real agents grep first, open the
wrong file, and keep every byte in context for the rest of the session, so the true
baseline is far larger. Modelling the floor means the reported ratio is a floor too.
It is emphatically **not** the "concatenate every file in the vault" counterfactual,
which inflates savings arbitrarily as a vault grows.

**What is still missing before the M1 decision gate can be called:** an actual two-arm
agent replay, where both arms answer the question and a rubric grades the *answer* rather
than the retrieval. Recall is a necessary condition for a correct answer, not a
sufficient one. Until that run exists, `quality` here means retrieval recall and the
report labels it as such.
"""

from __future__ import annotations

import json
import re
from dataclasses import asdict, dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from gitlas import tokens as _tokens
from gitlas.retrieve import pack as _pack
from gitlas.vault import Vault

__all__ = ["Task", "TaskResult", "format_report", "load_tasks", "run_suite"]


@dataclass(frozen=True)
class Task:
    id: str
    bucket: str
    question: str
    #: Repo-relative paths that must appear for the question to be answerable.
    expect_files: list[str] = field(default_factory=list)
    #: Symbol labels that must appear. Matched loosely -- "validate_token" hits
    #: "validate_token()" -- because the rubric is about meaning, not punctuation.
    expect_symbols: list[str] = field(default_factory=list)
    #: True when the question deliberately avoids the vocabulary used in the code.
    #: This split is what gates the embeddings decision.
    paraphrase: bool = False
    budget_tokens: int = 2000
    depth: int = 2


@dataclass
class TaskResult:
    task_id: str
    bucket: str
    paraphrase: bool
    question: str
    gitlas_tokens: int
    gitlas_tokens_exact: bool
    baseline_tokens: int
    baseline_is_estimate: bool
    files_found: list[str]
    files_missing: list[str]
    symbols_found: list[str]
    symbols_missing: list[str]
    nodes: int
    truncated: bool

    @property
    def recall(self) -> float:
        wanted = (
            len(self.files_found)
            + len(self.files_missing)
            + len(self.symbols_found)
            + len(self.symbols_missing)
        )
        if wanted == 0:
            return 1.0
        return (len(self.files_found) + len(self.symbols_found)) / wanted

    @property
    def complete(self) -> bool:
        """Everything the rubric asked for is present. Partial recall is not a pass."""
        return not self.files_missing and not self.symbols_missing

    @property
    def ratio(self) -> float:
        if self.gitlas_tokens == 0:
            return 0.0
        return self.baseline_tokens / self.gitlas_tokens


def load_tasks(path: Path) -> list[Task]:
    """Load tasks from a JSON file (a list of objects)."""
    raw = json.loads(Path(path).read_text(encoding="utf-8"))
    return [Task(**item) for item in raw]


def _normalise(symbol: str) -> str:
    return re.sub(r"[^a-z0-9]", "", symbol.lower())


def _baseline_tokens(repo_root: Path, files: list[str]) -> int:
    """The floor an unaided agent would spend: exactly the answer's files, read once."""
    count = _tokens.counter()
    total = 0
    for rel in files:
        path = Path(repo_root) / rel
        if not path.exists():
            continue
        try:
            total += count(path.read_text(encoding="utf-8", errors="replace"))
        except OSError:
            continue
    return total


def run_task(vault: Vault, repo_id: str, task: Task) -> TaskResult:
    record = vault.get_repo(repo_id)
    graph_path = vault.graph_dir(record, record.indexed_branch) / "graph.json"
    graph = _pack.load_graph(graph_path)

    result = _pack.build_pack(
        graph,
        task.question,
        budget_tokens=task.budget_tokens,
        depth=task.depth,
        freshness=vault.freshness(repo_id, count_pending=False).as_dict(),
        docs=vault.node_docs(repo_id),
    )

    packed_files = {r.source_file for r in result.refs if r.source_file}
    packed_symbols = {_normalise(r.label) for r in result.refs}

    files_found, files_missing = [], []
    for wanted in task.expect_files:
        target = wanted.replace("\\", "/")
        if any(p and p.replace("\\", "/").endswith(target) for p in packed_files):
            files_found.append(wanted)
        else:
            files_missing.append(wanted)

    symbols_found, symbols_missing = [], []
    for wanted in task.expect_symbols:
        needle = _normalise(wanted)
        if any(needle == got or needle in got for got in packed_symbols):
            symbols_found.append(wanted)
        else:
            symbols_missing.append(wanted)

    return TaskResult(
        task_id=task.id,
        bucket=task.bucket,
        paraphrase=task.paraphrase,
        question=task.question,
        gitlas_tokens=result.token_count,
        gitlas_tokens_exact=result.token_exact,
        baseline_tokens=_baseline_tokens(record.root, task.expect_files),
        baseline_is_estimate=True,  # modelled floor, never a measured agent run
        files_found=files_found,
        files_missing=files_missing,
        symbols_found=symbols_found,
        symbols_missing=symbols_missing,
        nodes=len(result.refs),
        truncated=result.truncated,
    )


def run_suite(vault: Vault, repo_id: str, tasks: list[Task], out_dir: Path | None = None):
    results = [run_task(vault, repo_id, task) for task in tasks]
    if out_dir is not None:
        out_dir = Path(out_dir) / datetime.now(UTC).strftime("%Y%m%dT%H%M%SZ")
        out_dir.mkdir(parents=True, exist_ok=True)
        with (out_dir / "results.jsonl").open("w", encoding="utf-8") as handle:
            for result in results:
                handle.write(json.dumps(asdict(result)) + "\n")
    return results


def _bucket_rows(results: list[TaskResult]) -> dict[str, dict[str, Any]]:
    buckets: dict[str, list[TaskResult]] = {}
    for result in results:
        buckets.setdefault(result.bucket, []).append(result)

    rows = {}
    for name, group in sorted(buckets.items()):
        rows[name] = {
            "n": len(group),
            "complete": sum(1 for r in group if r.complete),
            "recall": sum(r.recall for r in group) / len(group),
            "median_tokens": sorted(r.gitlas_tokens for r in group)[len(group) // 2],
            "baseline": sorted(r.baseline_tokens for r in group)[len(group) // 2],
        }
    return rows


def format_report(results: list[TaskResult]) -> str:
    """Render the result table. Token numbers never appear without their recall."""
    if not results:
        return "no tasks run"

    lines = [
        "Gitlas benchmark",
        "",
        "  Arm B (Gitlas) is measured. Arm A is a MODELLED FLOOR: the tokens of exactly",
        "  the files the rubric names, read once, with no wrong turns. A real agent",
        "  spends more, so the ratio below is a lower bound.",
        "  'quality' here is RETRIEVAL RECALL, not end-to-end answer correctness --",
        "  that needs a two-arm agent replay, which has not been run yet.",
        "",
        f"  {'BUCKET':<16} {'N':>3} {'COMPLETE':>9} {'RECALL':>7} "
        f"{'GITLAS':>8} {'BASELINE':>9} {'RATIO':>7}",
    ]
    for name, row in _bucket_rows(results).items():
        ratio = row["baseline"] / row["median_tokens"] if row["median_tokens"] else 0.0
        lines.append(
            f"  {name:<16} {row['n']:>3} {row['complete']:>4}/{row['n']:<4} "
            f"{row['recall']:>6.0%} {row['median_tokens']:>8} {row['baseline']:>9} "
            f"{ratio:>6.1f}x"
        )

    total = len(results)
    complete = sum(1 for r in results if r.complete)
    overall_recall = sum(r.recall for r in results) / total
    gitlas_total = sum(r.gitlas_tokens for r in results)
    baseline_total = sum(r.baseline_tokens for r in results)
    ratio = baseline_total / gitlas_total if gitlas_total else 0.0

    lines += [
        "",
        f"  overall: {complete}/{total} complete, {overall_recall:.0%} recall, "
        f"{ratio:.1f}x fewer tokens than the modelled floor",
    ]

    paraphrase = [r for r in results if r.paraphrase]
    if paraphrase:
        para_recall = sum(r.recall for r in paraphrase) / len(paraphrase)
        direct = [r for r in results if not r.paraphrase]
        direct_recall = sum(r.recall for r in direct) / len(direct) if direct else 0.0
        lines += [
            "",
            f"  paraphrase split: {para_recall:.0%} recall on {len(paraphrase)} reworded "
            f"question(s) vs {direct_recall:.0%} on {len(direct)} direct",
            "    (this gap is what gates the embeddings decision -- see CONTEXT.md section 4)",
        ]

    misses = [r for r in results if not r.complete]
    if misses:
        lines += ["", "  misses:"]
        for r in misses[:12]:
            gaps = ", ".join(r.files_missing + r.symbols_missing)
            lines.append(f"    {r.task_id:<22} missing: {gaps}")

    if any(r.truncated for r in results):
        n = sum(1 for r in results if r.truncated)
        lines.append(f"\n  {n} pack(s) hit their token budget and were truncated")

    return "\n".join(lines)
