# CONTEXT.md — Gitlas architecture of record

Living document. **Update it in the same commit as any change that invalidates it.**
`CLAUDE.md` imports this file; agents read it before touching code.

---

## 1. What Gitlas is / is not

**Is:** a git-native knowledge graph of the whole SDLC — requirements, ADRs, designs, code,
tests, PRs, incidents — spanning many repos, aligned to commit SHAs, served to agents as
token-bounded context packs over MCP and a Python SDK.

**Is not:**
- **Not another code graph.** [codegraph](https://github.com/colbymchenry/codegraph),
  [Codebase-Memory](https://arxiv.org/html/2603.27277v1) and
  [code-graph-rag](https://github.com/vitali87/code-graph-rag) already own that ground, and
  they are good. We do not compete on AST extraction, language coverage, or symbol search.
- **Not an extraction engine.** graphify does extraction. We orchestrate it.
- **Not a server.** No daemon to deploy, no Memgraph/Neo4j to run. SQLite + files.
- **Not an LLM pipeline.** Indexing is deterministic. LLM-proposed edges never enter the
  graph without a human accepting them (Tier D, §4).

The "is not" list exists because every one of those is a tempting place to drift, and each
would put us in a fight we would lose.

---

## 2. The graphify contract

- **Dependency is a floor, never a ceiling:** `graphifyy>=0.9.53`. Upstream ships every 1–2
  days (221 releases; the local install was 0.9.8 while latest was 0.9.53 — a 45-release
  drift discovered during planning). Pinning guarantees staleness.
- **Only `src/gitlas/compat/` may `import graphify`.** Enforced by
  `tests/test_layering.py`. Everything else calls `compat.adapter`.
- **Exactly one private-API dependency:** `graphify.watch._rebuild_code`. Its signature is
  byte-identical between 0.9.8 and 0.9.53, and `graphify update <path>` is a public
  subprocess fallback if it ever moves. Three other private deps were designed out rather
  than adapted (see the drift log).
- **Everything else is public API:** `build.build_merge`, `build.prefix_graph_for_global`,
  `affected.affected_nodes`, `analyze.god_nodes`, `analyze.find_import_cycles`,
  `file_slice`, `security.sanitize_label`, `cross_repo_types.link_shared_type_declarations`,
  `paths.GRAPHIFY_OUT`.
- **`gitlas doctor`** prints the resolved capability table. It is the first thing to run when
  anything upstream-related breaks.

---

## 3. Decisions

Format: **Decision / Because / Would change if.**

| Decision | Because | Would change if |
|---|---|---|
| Layer on graphify; never fork | Extraction for 90+ file types is solved; re-deriving it is months of work we would maintain forever | graphify became unmaintained or hostile to our use |
| One graph per (repo, branch) via `GRAPHIFY_OUT` | The env override is honoured package-wide and unchanged across 45 releases — a supported seam needing zero graphify changes | Upstream removed the override |
| SQLite + FTS5 over per-repo `graph.json` | Every reused primitive takes an `nx.Graph`; Cypher rewrites would abandon the reuse. SQLite ships with CPython; needing a server is exactly the weakness we position against | p95 pack latency > 500 ms **or** RSS > 4 GB → implement `KuzuGraphStore` behind the existing `GraphStore` Protocol |
| 5 MCP tools, not 10 | Tool definitions are re-sent every turn. Measured on live servers (2026-09-15): Gitlas's five cost **613 tokens**; graphify-mcp's ten cost **1,296** plus 6 resources. A token-reduction tool with a bloated surface defeats itself | A tool proves load-bearing in benchmarks |
| `structured_output=False` on every MCP tool | mcp 2.x auto-generates an output schema per tool: **157 tokens per turn** (~20% of the surface) to describe a plain string | Tools start returning structured data an agent consumes as JSON |
| One tool definition feeds MCP and LangChain (`surfaces/tools.py`) | Both generate schemas from the same type hints and docstrings, so the surfaces cannot drift | A client needs a schema the shared hints cannot express |
| LangChain adapter only; CrewAI goes through MCP | CrewAI consumes MCP servers natively, and an untested wrapper over a fast-moving framework API is worse than none | CrewAI users report the MCP route failing |
| **No** progressive disclosure (Weir's 3-meta-tool pattern) | It pays off proxying 36+ tools. At 5 it costs a round-trip to save ~600 tokens | The surface grew past ~15 tools |
| `lines` output format by default, not JSON | JSON spends ~40% of its tokens on braces, quotes and repeated keys | Agents proved unable to parse the line grammar |
| Tier D (LLM-proposed edges) never auto-written | In the [AST-vs-LLM-KG study](https://arxiv.org/pdf/2601.08773) bad relationship modelling caused **123 of 164 wrong answers (75%)** | Never. This one is not negotiable |
| Server control plane in Postgres; graph stays in the SQLite vault | The queue, secrets, settings and audit need real write concurrency; the graph needs one writer and many readers, which WAL already gives. Moving the graph would abandon every core module for no gain | Multi-tenant SaaS needs a vault per tenant on shared storage (G7) |
| Job queue in Postgres (`FOR UPDATE SKIP LOCKED`), no Redis or broker | One less service to run; claims are exclusive and never block each other. The same code is correct on SQLite because the claiming UPDATE re-checks `status` | Throughput beyond what one worker per vault can use |
| One managed clone per (repo, branch), hard-reset on fetch | The vault then indexes it exactly like a developer checkout, so sync, seeding and identity are reused unchanged. A hard reset follows force-pushes; nobody edits a managed clone | Disk use across many branches justifies bare mirrors plus worktrees |
| Admin writes stay in the `gitlas-server` CLI; a browser session manages only its owner's tokens | Sign-in (G2-B) made HTTP writes possible, but the only one anybody needs before a GUI is minting an MCP token. Each admin route added over HTTP is attack surface with no user yet | The web GUI (G4) needs admin screens |
| MCP over HTTPS is stateless with JSON responses; only POST is routed | Nothing about an MCP session needs to live on the server: pack handles are already kept per token. Stateless survives restarts and replicas, and a held-open GET stream would tie up a worker for messages a read-only server never sends | Tools need server-initiated messages (progress, sampling) |
| MCP authenticates by bearer Space token only, never the browser session cookie | An agent holds a token it was given, scoped and revocable on its own; a person's sign-in is not a credential to hand to a tool. A foreign `Origin` is refused, so a web page cannot drive the tools from someone's browser | OAuth for MCP (G7) replaces pasted tokens |
| `gitlas_repos(sync)` over MCP queues a worker job; `wait=true` is refused on a server | The API must not write the vault (invariant 8), and a request must not wait on a rebuild (invariant 1) | Never |
| The SDK's DNS-rebinding guard is off; Gitlas checks `Origin` itself | The guard allow-lists `localhost` by default and would refuse everything behind the TLS proxy. Rebinding attacks need a browser, which the bearer token and Origin check already stop | Never |
| GitHub sign-in through a **GitHub App**, not an OAuth App | To see private repositories an OAuth App needs the `repo` scope, which grants write access to all of them. An App's user token is limited to Metadata and Members read, expires in 8 h, and is renewed | Never for the read check; an OAuth App stays supported for hosts without Apps |
| SCM identities are matched on the host's immutable user id; the login is used only once, to link a pre-provisioned user | Logins are renamed and re-registered. Matching on login would let whoever registers a freed name inherit an account | Never |
| SCM read checks run in the worker, never on a request | A request must not wait on GitHub (invariant 1), and a check per request would exhaust the user's rate limit. Answers are re-checked every 30 min inside a 1 h TTL, and at once on permission webhooks | Hosts offer a bulk "repositories this user can read" call cheap enough to make per request |
| A login links a pre-provisioned user only if that user has no SCM account at all; a second host is linked by an explicit *connect* while signed in | "alice" on GitHub and "alice" on GitLab can be two people. Matching names across hosts would hand one the other's Gitlas account | Never |
| Azure DevOps sign-in through Microsoft Entra ID, single tenant only | Azure DevOps OAuth apps are deprecated. A specific tenant is the organisation boundary; `common`/`organizations` would let any Microsoft work account reach the sign-in | Never for the tenant rule |
| GitLab code access needs Reporter+ (or a public/internal project with an open repository) | GitLab lets a project be visible while restricting its repository to members, and Guests of private projects cannot read code. "The project is visible" would over-grant | GitLab exposed a direct "can read repository" check |
| Webhooks are authenticated per host's own mechanism: HMAC (GitHub, Bitbucket), secret token (GitLab), Basic-auth password (Azure DevOps) | Each host offers exactly one; GitLab and Azure DevOps cannot sign a body. All are compared in constant time over TLS, and a missing secret refuses every delivery | A host adds body signing |
| `allowed_orgs` gates every sign-in, and losing membership disables the user | It turns the organisation into the offboarding switch: nobody has to remember to remove a person from Gitlas as well | Organisations need guests who are not org members |
| Admin is an organisation role; Spaces grant only developer or viewer | Per-Space admins add a delegation layer nobody asked for yet, and every extra role multiplies the policy matrix | Large organisations need Space owners who manage their own grants |
| The SCM ceiling applies to administrators too | Gitlas must never be a way to read code the SCM would refuse, and an admin account is the most valuable one to steal. Only the bootstrap operator token is exempt: whoever holds the server's environment already holds the clones | Never for user accounts |
| Token role re-read from the membership on every request | Revoking a grant must take effect at once, not when a 90-day token expires. One indexed lookup per request is the price | Never |
| Distribution name `gitlas-kg`; import name and command stay `gitlas` | `gitlas` on PyPI is an unrelated 2020 git-log statistics library. Renaming the import would break every user and doc for no gain | The PyPI name became available |
| PyPI publishing by Trusted Publishing from a tag, no API token | A long-lived upload token in repository secrets is exactly the credential a supply-chain attack steals. OIDC from the release workflow needs none | Never |
| Quality parity is a gate, not a metric | The incumbent trades 9 points of accuracy (83% vs 92%) for tokens and reports only the token half | Never |

---

## 4. Invariants

1. **A query never blocks on a reindex.** The read path triggers no work; only the background
   refresher swaps graphs. `sync(wait=true)` is the sole blocking path and never a default.
2. **Per-repo graphs stay pure graphify artefacts** — rebuildable and disposable. Our
   traceability and cross-repo edges live in SQLite, never inside a `graph.json`.
3. **Every response carries `freshness`** (`indexed_sha`, `head_sha`, `commits_behind`,
   `stale`) so an agent can judge what it is looking at.
4. **Every inferred edge carries `tier`, `confidence` and `evidence`.** An edge a reader
   cannot check is a bug.
5. **Root credentials come from the environment only; everything else is encrypted under
   them.** Never read from config files. The library reads nothing secret at all. The
   server reads exactly three values from the environment -- the database URL, the root
   key (`GITLAS_SECRET_KEY`) and the bootstrap token -- and stores every other credential
   (SCM tokens, LLM keys) envelope-encrypted in the control plane, write-only from every
   API, with each decryption audited (`gitlas_server/secrets.py`). All
   extracted text passes `security.sanitize_label` so a secret in a scanned repo cannot reach
   a context pack.
   *Deliberate exception:* `gitlas_source` returns file content unmodified. It is exactly what an agent's own file-read tool would return, so it adds no exposure, and sanitising source code would corrupt it. What it must never do is read outside the repository, so every ref passes a path guard that rejects `..`, absolute paths and `.git/`.
6. **A repository outside the caller's `Scope` does not exist for that caller.** Every
   SDK entry point takes a `Scope` (`gitlas/scope.py`). Composites are built from in-scope
   repos only, so a cross-repo edge cannot reveal a hidden repo; dependencies, traces,
   impact, source refs and pack handles are filtered the same way. Enforced in the core,
   not the UI. `Scope()` (unrestricted) is the local default.
7. **Pack handles belong to a session.** `n3` resolves only in the session that minted
   it; the table is bounded (LRU, 1024 sessions).
8. **The vault has exactly one writer.** On a server that is the worker, which holds an
   OS lock on `<vault>/.writer.lock` for its life; a second worker refuses to start. The
   API only reads, and picks up rebuilt graphs by build epoch, off the read path.

9. **An SCM outage can only deny.** A read check that gets no usable answer (outage, rate
   limit, unexpected status) writes nothing; the cached answer ages out and source is
   refused. Webhooks only *delete* answers. Nothing an administrator types creates one.

---

## 5. Benchmark state

**Run 3 - 2026-09-09, Gitlas's own source (649 nodes), 29 tasks.**

| Bucket | N | Complete | Recall | Gitlas (median tok) | Modelled floor | Ratio |
|---|---|---|---|---|---|---|
| symbol | 8 | 8/8 | 100% | 290 | 2163 | **7.5x** |
| traceability | 5 | 4/5 | 80% | 323 | 2370 | **7.3x** |
| architecture | 13 | 8/13 | 65% | 402 | 1393 | 3.5x |
| impact | 3 | 3/3 | 100% | 1006 | 964 | 1.0x |
| **overall** | 29 | 23/29 | **81%** | - | - | **3.3x** |

**Direct questions: 96%. Paraphrased: 25%** (was 8% at M1; M2's prose-heavy modules gave
the doc-text scorer more to match, which is a side effect, not a fix).

**Verdict against the success criterion (parity at >=5x): still NOT MET overall**, though
symbol and traceability both clear it. Paraphrase remains the binding constraint.

Caveats: Arm A is a **modelled floor**, not a measured agent run, so the ratio is a lower
bound; "quality" is retrieval recall, not answer correctness. Constants in
`retrieve/pack.py` are tuned on one small suite - provisional.

### What the runs established

*A token budget is a cap, not a target.* (Run 1) Filling the budget bought 8 points of
recall for 5x the tokens. Selecting before budgeting moved the ratio 1.1x -> 3.6x.

*Indexing the prose developers already wrote was worth more than expected.* (Run 2)
Scoring saw only labels and paths. Adding doc text took direct recall 97% -> 100%.

*Ratio and recall trade against each other, and recall wins.* Measured knee on
`_FAR_SCORE_FRACTION`: 0.00 -> 79% @ 1.2x; **0.02 -> 77% @ 3.1x**; 0.25 -> 69% @ 4.8x.
Taking 4.8x would mean buying the ratio with accuracy - the trade this project refuses.

*Doc-text indexing was the honest thing to try before embeddings, and it was not enough.*
It fixed direct retrieval and moved paraphrase 0% -> 8%. "Out of date" -> stale, "busy
nodes" -> hub and "moves a file" -> rename are semantic relations no lexical method
reaches. Embeddings remain justified by evidence.

## 6. Upstream drift log

**2026-09-07 — baseline survey.**
- Local install 0.9.8; latest on PyPI **0.9.53**. 221 releases, cadence ~1–2 days.
- `watch._rebuild_code` signature and `paths.GRAPHIFY_OUT` (line 26): **unchanged** across
  the 45-release gap. Both are load-bearing for us.
- `build.build_merge`: `directed` default changed `False` → `None`. Harmless; we pass it
  explicitly.
- `merge-graphs` now **preserves hyperedges and offsets communities** (it did not at 0.9.8),
  but still flattens to an undirected graph via `_to_simple`. Direction loss is the only
  remaining reason we compose ourselves.
- **New upstream module `cross_repo_types.py`** links `same_type_as` across repos on
  namespace+name. This is strictly better than the label-matching heuristic we had planned,
  so that plan item was **dropped** and we call upstream instead.
- New upstream `install.py` + 15 `skill-*.md` harness bundles: graphify's integration
  strategy is breadth via per-harness markdown skills. Ours is depth via a small typed tool
  surface. Complementary — do not duplicate.
**2026-09-07 - M0 build findings (verified against graphify 0.9.55).**
- The installed version moved from 0.9.53 to **0.9.55 during this session**. Nothing we
  depend on changed. The capability probe resolved all ten entries unchanged.
- **`GRAPHIFY_OUT` cannot be set in-process.** graphify's `paths.py` reads it once at
  import time and says so in its own docstring. Setting `os.environ` after importing
  graphify silently sends every repo and branch to the same output directory. Rebuilds
  therefore run in a subprocess (`compat/_rebuild_child.py`) with the variable preset.
  `tests/contract/test_rebuild.py::test_graphify_out_isolates_branches` guards this.
- **graphify returns cleanly for a non-existent repo root.** A typo'd path would look
  like a permanently fresh, permanently empty graph. `adapter.rebuild` now validates the
  root before spawning.
- **`executescript` implicitly commits**, so schema migration cannot run inside our
  explicit transaction. See the comment in `db.migrate`.

**2026-09-07 - two retrieval bugs worth remembering.**
- *No stemming meant prose never matched code.* "how are tokens validated" scored **zero**
  nodes against a graph containing `validate_token()`. Questions are asked in prose and
  code is named in stems. `_stems()` also restores the silent `e` ("charging" -> `charg`,
  `charge`), without which the query misses the very symbol it names.
- *Directed traversal answered only half the question.* `DiGraph.neighbors()` yields
  successors, so "who calls this?" returned nothing. Traversal now walks both directions
  while the recorded edge keeps its true orientation. This is the single largest quality
  difference measured so far: the auth pack went from 2 nodes to 6, surfacing every caller.
- Heuristic token counting under-read the real count by ~15% (39 vs 45) on the first real
  pack. This is why `Count.exact` exists and why the benchmark reports it.

**2026-09-08 - M1.** graphify 0.9.55 still current; no drift.
- Schema v2 adds `node_docs`. The migration path was exercised for real, which is
  the first confirmation that forward-only migration works on an existing vault.
- `bfs` now returns `{node: hop_distance}` rather than a set, because the packer needs
  distance to tell context from filler. Ours, so no upstream risk.
- `GRAPHIFY_OUT` per-branch confirmed working end to end: a one-file feature branch costs
  one file of extraction, seeded by copying the previous branch's dir including the
  content-addressed AST cache.
- Verified by contract test that a query issued during a rebuild never blocks and reports
  `stale: true` throughout.

**2026-09-09 - M2 (SDLC traceability).** graphify 0.9.55; no upstream drift.
- Schema v3 adds `artifacts`. Migration from an existing v2 vault exercised for real.
- **graphify emits nodes whose label is docstring prose.** Unfiltered, the traceability
  layer reported "Session handling. Implements REQ-1." as a thing that *implements*
  REQ-1. Identifiers never contain whitespace and sentences almost always do, so a single
  whitespace test removes the whole class. See `trace._is_code_symbol`.
- **A requirement document was implementing itself.** REQ-1.md mentions REQ-1, so an
  unguarded scan made the document its own implementation. Nodes inside artifact
  documents are now excluded from `implements`/`covers`. Both bugs cut the demo repo from
  17 edges to 6, all of them correct.
- Transitive coverage (test covers code, code implements requirement => test covers
  requirement) added at confidence 0.75. Without it a thoroughly tested requirement reads
  as untested, because teams tag the implementation and rarely the test - a false alarm
  in the one report people act on.

**2026-09-15 - M3-A (SDK, MCP server, install).** graphify 0.9.55; no graphify drift.
- **The MCP Python SDK has its own major break.** `mcp>=1.2` resolved to **2.2.0**, where
  `FastMCP` became `MCPServer` and `Tool.inputSchema` became `input_schema`. MCP clients
  speak the protocol, not the SDK, so `mcp_server.server_class()` supports both majors and
  the dependency stays a floor - the same stance as for graphify.
- **Plan correction:** graphify's `file_slice` chunks oversized files for extraction; it is
  not a "lines around L42" reader. `gitlas_source` reads line windows itself (with a path
  guard), which also removes an upstream dependency. The `slice_file` capability is unused.
- **A long-lived server would have served stale graphs while reporting them fresh.** The
  refresher ran on its own vault with its own graph store, so its rebuilds never reached
  the server's store, and builds by another process (`gitlas sync` in a terminal) were
  invisible to both - while freshness, read from the database, said "fresh". Fixed: the
  server and refresher share one store, which records each graph's build epoch; the
  refresher reloads any resident graph whose epoch moved, off the read path.
  `tests/test_sdk_unit.py::test_refresher_reloads_a_graph_rebuilt_by_another_process`.
- **The plan overestimated the tool-surface saving.** It assumed graphify's ten tools cost
  2,000-3,500 tokens per turn; measured, they cost 1,296. Gitlas's five cost 613 - a real
  2.1x reduction of ~680 tokens per turn, but smaller than the plan argued.
- `claude` is not on PATH on this machine, so `gitlas install claude` writes `.mcp.json`
  directly (merging, never clobbering, refusing to rewrite invalid JSON).

**2026-09-15 - M3-B (multi-repo).** graphify 0.9.55; no graphify drift.
- **graphify drops Python imports it cannot resolve.** Measured on 0.9.55: in billing,
  `from acme_auth.session import validate_token` - where `acme_auth` lives in another
  repo - produced **no edge at all**. JS imports survive as `ref_*` concept nodes, Python
  ones do not. Cross-repo linking therefore reads imports itself (`crossrepo/imports.py`:
  `ast` for Python, anchored regexes for JS/TS and Go) instead of depending on
  ecosystem-specific upstream behaviour.
- Cross-repo links are **Tier 1 only**: both ends are declared (a manifest name, an import
  statement). Python symbol links resolve the provider file from the module path
  (confidence 1.0); npm resolves by name inside the package (0.9); re-exports through a
  package `__init__` resolve by name (0.8).
- **Two repos publishing the same import root are not linked**; the root is reported as
  ambiguous. A guessed cross-repo edge would send an impact report to the wrong codebase.
- The composite is built from `prefix_graph_for_global` plus our edges, so direction is
  kept (the reason we do not use `merge-graphs`). `source_file` becomes `<repo>/<path>` in
  the composite only; per-repo graphs are untouched (invariant 2). It is cached on member
  build epochs plus the `xrepo_edges` rowid, so a stable vault reuses one object.
- A call with no `repo=` spans every repo once more than one is registered. Commit ranges
  are the exception: a range belongs to one repository, so they still require `repo=`.
- Links are recomputed for the whole vault after any sync that changed something. Simple
  and correct, O(files in the vault) - the cost to revisit if vaults get large.

**2026-09-15 - two traceability bugs M2's tests missed**, found by the M3-B walkthrough,
where a requirement produced zero trace edges:
- **A declaration on line 1 lost its docstring.** `doctext.for_node` treated any node at
  `L1` as the file node, so `def validate_token` on the first line had its
  "Implements REQ-1" docstring discarded. The M2 fixture opened with a module docstring,
  which hid it. Now only genuine file nodes are described by the module header, and
  graphify's own `rationale_for` edges fold each docstring into its declaration, so
  attribution no longer depends on our line arithmetic.
- **A root commit contributed no evidence.** `git diff-tree` prints nothing for a commit
  without a parent unless given `--root`, so the first commit of every repository - in a
  young repo, often *every* commit - was silently skipped. Fixed; paths are now also split
  per line rather than on whitespace.
- Both are guarded in `tests/test_trace_regressions.py`. Lesson recorded: an empty result
  from an evidence tier must be investigated, not assumed to mean "no evidence exists".

- Private deps designed out rather than adapted: `serve._score_nodes` (→ our BM25),
  `serve._subgraph_to_text` (→ our token-accurate renderer), `serve._bfs` (→ vendored).

**2026-10-15 - G0 (core server-readiness).** graphify 0.9.55; no graphify drift.
- **Every tunable now lives in `gitlas/settings.py` (`GitlasConfig`).** Defaults are
  byte-for-byte the benchmarked constants; the module-level names remain as aliases.
  Overlays reject unknown keys, because a mistyped setting that silently does nothing is
  a security setting that silently is not applied.
- **Configured artifact prefixes were never used.** `trace.build` accepted `prefixes`, but
  `sync.apply_sync` never passed them, so only `DEFAULT_PREFIXES` could ever be matched.
  Now threaded through, along with commit fanout and commits scanned.
- **`gitlas_source` could resolve a uid from another repo** against the current repo's
  root (the uid lookup had no `repo_id` filter). Wrong file at best, a way round access
  control at worst. Fixed and guarded in `tests/contract/test_g0_scope.py`.
- **Pack handles were process-global**: one caller's `n3` resolved against another
  caller's pack. Harmless single-user, a leak multi-user. Now per session.
- **`remove_repo` left trace edges, doc text, artifacts, cross-repo edges and graph dirs
  behind**, so a removed repo kept answering questions. It now removes all of them.
  Trace-edge deletion is chunked; the old single `IN (...)` failed above ~16k nodes.
- Schema v4: `trace_edges.repo_id`, backfilled from `node_identity` and `art:<repo>:` uids.
- `CompositeCache` is an LRU keyed by membership, so alternating Spaces do not rebuild.
- `server_mode`: no worktree impact, no pending-change counts (a managed clone has none).
- Branch retention: all but the 3 most recent branch graphs per repo are pruned on sync;
  the indexed branch is never pruned. `branch_retention: 0` restores keep-everything.

**2026-10-15 - G1 (server skeleton).** graphify 0.9.55; no graphify drift.
- New package `gitlas_server` (FastAPI API, worker, Postgres control plane via SQLAlchemy 2
  + Alembic, envelope-encrypted secrets, `gitlas-server` CLI) and `deploy/` (compose,
  Caddy TLS, hardened containers). Layering test: the core never imports the server, the
  server never imports graphify.
- Verified end to end on Docker: `/api/health` over HTTPS through Caddy (internal CA,
  verified, not `-k`); a push reached the running API via worker sync and epoch reload;
  a stored secret appeared in no API response and nowhere in Postgres in plaintext.
- The whole server suite runs on SQLite by default and on Postgres with
  `GITLAS_TEST_DATABASE_URL` (verified against postgres:17).
- **`rmtree(ignore_errors=True)` "removed" a clone without removing it.** git marks object
  files read-only, so on Windows every delete failed silently and the code stayed on
  disk. `mirrors.remove_tree` clears the bit and raises on failure.
- **Adding a repository is a code-execution surface.** git's `ext::` transport runs a
  command. All managed git calls run with `GIT_ALLOW_PROTOCOL=https:ssh:file:git`, no
  terminal prompt, no user or system git config; URLs carrying credentials are refused
  because git would write them into the clone's config in clear text.
- Migrations run in a one-shot `migrate` service before the API and worker start, so two
  processes never race through the same Alembic revision.
- Environment finding: this site's proxy refuses Debian package downloads (`.deb` 503,
  HTTPS MITM). The image therefore takes `GITLAS_BASE_IMAGE`; `python:3.12` ships git and
  needs no apt. Slim plus apt stays the default.

**2026-11-26 - G2-A (Spaces, roles, policy).** graphify 0.9.55; no graphify drift.
- `gitlas_server/policy.py` is the only place access is decided: the role x capability
  matrix, token authentication, and the translation to a core `Scope`. REST uses it now;
  MCP (G3) and answers (G5) will.
- Schema 0002: users, spaces, space_repos, memberships, scm_access, api_tokens.
- **Core `Scope` gained `source_repos`.** Seeing a repo's graph is decided per Space, but
  reading its source is decided per repository by the SCM ceiling, so one boolean could
  not express it. `source` now refuses per snippet ("not available for this repository").
- `scm_access` is written only by SCM providers (G2-B); nothing an admin types creates a
  row. Until providers land, nobody but the bootstrap operator gets raw source. That is
  the ceiling working as designed, not a gap.
- Tokens: `gls_<id>_<secret>`, SHA-256 of a 256-bit secret stored, `max_role` can only
  narrow, revocation and disabling are immediate. Handles are per token.
- Verified by `tests/server/test_rbac.py`: role x route matrix, two-Space isolation across
  a real cross-repo edge (with a control assertion that the edge exists), the ceiling for
  developers, admins and widened viewers, stale SCM answers, token lifecycle.

**2026-12-04 - 0.1.0 release prep.** graphify **0.9.55 -> 0.9.126** (71 releases) on a
clean install; the dev venv was still on 0.9.55.
- The capability probe resolved all ten entries unchanged, including the one private
  dependency, `watch._rebuild_code`.
- The full suite, contract tests included, passed against the **installed wheel** with
  0.9.126 (285 passed, 1 skipped). The floor stance held across the largest gap yet.
- CI installs fresh on every run, so it is now the upstream canary; a local venv drifts
  silently and is not.
- Packaging: `[project.urls]` placed before `dependencies` swallowed the dependency list
  into the URL table (hatchling refused to build). Keep the URL table after it.

**2026-12-04 - G2-B (GitHub sign-in, SCM ceiling, webhooks).** graphify unchanged.
- New: `scm/` (provider interface plus GitHub and GitHub Enterprise Server), `signin.py`
  (OAuth with PKCE, linking, sessions), `scmaccess.py` (worker read checks, webhook
  invalidation), `api/signin_routes.py`. Migration 0003. Job kind `scm_check`.
- **The `state` value is bound to the browser** by a `__Host-` cookie and is single use.
  Checking it against the database alone would let an attacker finish a sign-in in a
  victim's browser (login CSRF); the test signs in from a second client to prove it fails.
- **A user's GitHub login is not an identity.** The test renames alice, then registers the
  freed name as a new account: the rename keeps alice, the newcomer is refused.
- **Read checks are tri-state.** Mapping GitHub 403/404 to "not readable" is right, since
  SAML enforcement and App installation scope answer that way. But a 403 *rate limit*
  answer would have recorded "not readable" for every repository at once, so rate limits
  (`x-ratelimit-remaining: 0`, `retry-after`) read as UNKNOWN and write nothing.
- **Every secret decryption is audited**, so the webhook secret is held in memory for 60 s
  (one audit row per burst, not per delivery), and the OAuth client secret is fetched
  only when a token request needs it. A *missing* webhook secret is never cached, or a
  server configured a moment ago would refuse deliveries for a minute.
- Caddy now routes `/auth/*` and `/hooks/*` to the API, not only `/api/*`.
- Not done yet: GitLab, Azure DevOps and Bitbucket providers (same interface); deleting a
  user's stored GitHub token when the user is removed; clone credentials for private
  repositories from an App installation token.

**2026-12-04 - G2-C (GitLab, Bitbucket Cloud, Azure DevOps).** graphify unchanged.
- One provider interface (`scm/base.py`: `ProviderSettings`, `HttpProvider`) and a
  registry (`scm/__init__.py`). GitHub was rebased onto it with its tests unchanged;
  the routes became `/auth/{provider}/...` and `/hooks/{provider}`.
- **Two hosts made login matching unsafe.** G2-B linked a GitHub login to a same-named
  pre-provisioned user if that user had no *GitHub* account. With GitLab added, GitLab's
  "alice" would have been linked to GitHub's alice. Now a login links only a user with
  no SCM account anywhere; further hosts are connected explicitly while signed in. The
  test signs in as a different GitLab "alice" and is refused.
- **Writing the connect flow exposed a bug before it shipped:** the new identity was only
  created inside the not-yet-linked branch, so a connect would have "succeeded" while
  linking nothing. Identity creation now follows every branch.
- **Azure DevOps answers 401 for "not your project"**, the same code as a dead token.
  Taken at face value it would mark the identity `reauth` and close every repository; a
  401 is now settled by fetching the user's own profile.
- `RepoRef.owner` is now the whole path above the repository (GitLab subgroups, Azure
  DevOps `org/project`), and owner-level webhook invalidation covers subgroups.
- Bitbucket Server / Data Center is not covered (different API). Bitbucket and Azure
  DevOps send no permission-change webhooks; their changes arrive with the 30-minute
  re-check.
- **Verified against fakes built from documented host behaviour, not live hosts.** The
  first real sign-in on each host should be treated as part of the acceptance test.

**2026-12-08 - G3 (MCP over HTTPS).** graphify unchanged; mcp 2.2.0.
- `/mcp` mounts the shared tool definitions (`surfaces/tools.py`) on the API through
  `MCPServer.streamable_http_app`, so stdio, LangChain and HTTPS cannot drift. The caller
  reaches the tools through a context variable set by the endpoint before dispatch.
  `tests/server/test_mcp_http.py` hammers it with two tokens from eight threads to prove
  the variable follows each request into the SDK task and the tool's worker thread.
- **A sync over MCP would have broken the single-writer rule.** The shared
  `gitlas_repos` called `Gitlas.sync`, which on a server would have rebuilt graphs inside
  the API process. `make_tools` now takes a `sync` hook; the server's queues a job.
- **The GET event stream hung the request** in stateless mode: there is never anything to
  send, so it stays open. Only POST is routed; GET and DELETE answer 405, which the
  protocol defines as "not offered".
- The SDK enables a localhost-only Host allow-list unless told otherwise, which would have
  refused every request through Caddy. Disabled deliberately (see decisions).
- `gitlas install claude --server` writes `${GITLAS_TOKEN}`, never a token: `.mcp.json`
  is meant to be committed.
