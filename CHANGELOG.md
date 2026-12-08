# Changelog

All notable changes. The format follows [Keep a Changelog](https://keepachangelog.com/);
versions follow [Semantic Versioning](https://semver.org/). Until 1.0, minor versions may
change public APIs.

## [Unreleased]

### Added

- **MCP over HTTPS** (`/mcp`, Streamable HTTP, stateless, JSON responses): the five
  tools of the local server, for IDEs and agents, authenticated by a Space token and
  scoped to its Space, role and the SCM ceiling exactly as the REST API is. Pack handles
  stay per token. `gitlas_repos(action="sync")` queues a worker job instead of
  re-indexing in the API. Requests from web pages (a foreign `Origin`) are refused.
- `gitlas install claude --server https://... [--token-env NAME]` writes an HTTP entry
  that reads the token from the environment; the token never enters `.mcp.json`.
- `Gitlas.sync_targets()` resolves which repositories a sync would cover.
- **Sign in with GitHub** (github.com and GitHub Enterprise Server), using the OAuth web
  flow with PKCE and a state value bound to the browser. Accounts are linked by GitHub's
  immutable user id. Users are pre-provisioned by an admin, or provisioned on first
  sign-in as members of configured organisations; leaving those organisations disables
  the user.
- **The SCM ceiling is now filled from GitHub.** The worker checks, as each user, which of
  their repositories they can read, and records the answer. Checks run at sign-in, every
  30 minutes for active users, and on permission webhooks. Expiring GitHub App tokens are
  renewed. An outage or rate limit writes nothing, so source is refused, never granted.
- **Signed GitHub webhooks** (`/hooks/github`): pushes queue a sync of the matching
  repository and branch; repository, member, team, organisation and installation events
  clear the affected cached answers and queue fresh checks.
- **Browser sessions** (12 h maximum, 2 h idle, CSRF header and Origin check) used only for
  self-service: `GET /api/session`, and listing, minting and revoking your own tokens.
- **GitLab** (gitlab.com and self-managed, `read_api` only), **Bitbucket Cloud** and
  **Azure DevOps Services** (through Microsoft Entra ID, restricted to one tenant) for
  sign-in, read checks and webhooks, behind one provider interface. Routes are
  `/auth/<provider>/login|callback` and `/hooks/<provider>`.
- On GitLab a visible project is not enough: code access needs Reporter or higher, or a
  public/internal project whose repository is open to everyone who can see it.
- **Connecting a second host** (`/auth/<provider>/login?connect=1` while signed in). The
  same login on two hosts is never assumed to be the same person.
- CLI: `gitlas-server scm configure|status|check <provider>`, `gitlas-server user enable`.
  `user disable` now also ends the user's browser sessions.
- Control-plane migration 0003 (`scm_identities`, `oauth_states`, `web_sessions`).

### Changed

- The `server` extra now requires `mcp>=2.2`. Caddy routes `/mcp` to the API.

## [0.1.0] - 2026-12-04

First public alpha. Published to PyPI as **`gitlas-kg`** (`import gitlas`, command `gitlas`).

### Library (ready to use, alpha)

- **Git-native graphs.** Per-repository, per-branch graphs built by
  [graphify](https://pypi.org/project/graphifyy/) and kept current incrementally from git
  diffs. Node identity survives `git mv`. Every answer carries its freshness (indexed
  commit, commits behind, stale or not).
- **SDLC traceability.** Requirements, ADRs and designs are linked to the code that
  implements them and the tests that cover them, from docstrings, commit messages and test
  structure. Every edge carries a tier, a confidence and its evidence.
- **Multi-repository.** Cross-repo dependencies and symbol links read from manifests and
  import statements. Impact analysis spans repositories.
- **Token-bounded context packs** for a question, with handles to fetch source on demand.
- **Surfaces:** Python SDK (`gitlas.Gitlas`), CLI (`gitlas`), MCP server over stdio
  (`gitlas-mcp`, five tools, ~613 tokens of tool definitions per turn), LangChain adapter,
  and `gitlas install claude` to register the MCP server.
- **Scopes:** every SDK call can be restricted to a set of repositories, with or without
  source access.

### Server (`gitlas_server`): preview, not for production

- FastAPI read-only API, a single-writer worker, a Postgres control plane with a job queue,
  and `docker compose` deployment behind Caddy TLS.
- Envelope-encrypted secret store (write-only, every decryption audited).
- Spaces with developer and viewer roles, per-user tokens bound to one Space, and an
  SCM read-access ceiling on raw source.
- Administration through the `gitlas-server` CLI.

### Not in this release

- SCM sign-in and webhooks (GitHub, GitLab, Azure DevOps, Bitbucket). Until they land, no
  user token can read raw source; only the operator token can. (See Unreleased.)
- MCP over HTTPS, the web UI, and LLM answers with citations.
- Embedding-based retrieval.
- Backup and restore tooling.

### Known limitations

- **Retrieval quality target not yet met.** On the project's own benchmark (29 tasks):
  81% recall overall, 96% on direct questions, **25% on paraphrased questions**; median
  token ratio 3.3x against a modelled baseline, short of the 5x target. No token-saving
  claims are made for this release. See `CONTEXT.md` section 5.
- The PyPI project `gitlas` is unrelated and installs a package also imported as
  `gitlas`; install only one of the two.

[Unreleased]: https://github.com/sethiraj/gitlas/compare/v0.1.0...HEAD
[0.1.0]: https://github.com/sethiraj/gitlas/releases/tag/v0.1.0
