# CLAUDE.md

@CONTEXT.md

## Working agreements

**Layering rule (enforced by `tests/test_layering.py`):**
Only `src/gitlas/compat/` may `import graphify`. Everything else calls `gitlas.compat.adapter`.
If you need a new graphify capability, add it to `adapter.py` with a probe entry — do not
import graphify where you happen to need it.

**Never pin graphify.** The dependency is `graphifyy>=0.9.53`, a floor. Upstream ships every
1–2 days. Version tolerance lives in `compat/probe.py`.

**Deterministic first.** Indexing and edge inference use AST, git plumbing and declarative
joins. LLM-proposed edges are Tier D: written to a review file, never into the graph.

## Model policy

| Role | Model | Scope |
|---|---|---|
| Development | **Sonnet 5** | Implementation, refactoring, docs |
| Validation | **Haiku 4.5** | Running tests, lint, the contract suite, the upstream canary |

Validation runs through the `validator` subagent (`.claude/agents/validator.md`) rather than
inline, so test output does not consume the development context window. Invoke it after each
task. It reports results; it does not fix things.

## Commands

```bash
uv venv --python 3.11 && uv pip install -e ".[dev,mcp,tokens]"
pytest                       # unit + contract
pytest -m contract           # behavioural tests against installed graphify
ruff check src tests
gitlas doctor                # resolved graphify capability table
```
