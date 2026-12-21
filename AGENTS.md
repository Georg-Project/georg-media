# AGENTS.md — instructions for coding agents

Read this file, `README.md`, `CONTRIBUTING.md`, and `docs/architecture.md` before starting. Your issue is your specification; if it conflicts with the architecture document, stop and ask in the issue instead of guessing.

## Project rules

- **Python 3.12, managed with `uv`.** Add dependencies with `uv add` (runtime) or `uv add --dev` (tooling). Only AGPL-3.0-compatible licenses; justify each new runtime dependency in the PR.
- **Layout:** application code in `src/georg/`, tests in `tests/` mirroring the package path, design docs in `docs/`, ADRs in `docs/adr/`.
- **Module boundaries:** input, processor, and output modules (`georg/modules/...`) implement the interfaces in `georg.core.contracts` and must not import the database, job queue, web layer, or other modules. Only the core (`pipeline`, `jobs`, `review`, `publish`) touches persistence.
- **Do not change `georg.core.contracts` or the database schema** unless your issue says so. Propose interface changes in the issue or PR description.
- **Every source file** starts with `# SPDX-License-Identifier: AGPL-3.0-only`, except the WordPress plugin under `wordpress/`, which is GPL-2.0-or-later (`// SPDX-License-Identifier: GPL-2.0-or-later`) like WordPress itself. Never add copyright notices.
- **Secrets** come only from environment variables or the configured secret store. Never commit credentials, real API keys, or private recordings. The reference scripts this project grew from contained plaintext credentials; never copy values from them.
- **Tests** must not use the network or paid APIs. Use recorded responses or fakes. Generate test audio with FFmpeg (`lavfi` sources) rather than committing large media files.
- **Style:** `ruff` formatting and lint rules, `mypy --strict`. Prefer small, typed, pure functions. No comments that merely restate code.

## Before you open a pull request

```sh
uv run ruff check . && uv run ruff format --check .
uv run mypy
uv run pytest
uv run python scripts/check_spdx.py
```

All must pass. The PR description must list: what changed, how it satisfies each acceptance criterion, what you did not do, and any open questions.

## Git

- Branch from `main` as `agent/<issue-number>-<short-slug>`. One issue per branch and PR.
- Never push to `main`, force-push shared branches, or merge your own PR.
- Commit messages: imperative mood, short subject line.

## Review

An independent integration reviewer will check your PR against the issue's acceptance criteria and the module contracts, run the tests, and may request changes. Answer review comments in the PR. The lead architect resolves design disagreements.

## Architect governance & charter

This project adopts the **Architect Charter v1.2.0** (source: `account-upload:account-architect-standards@1.2.0`, adopted 2026-12-21) with the local rules above preserved as variations. Domain owner: **Georg Media Architect**; parent: **Georg Chief Architect**. Cross-product contracts live in `Georg-Project/georg-architecture` as decisions `DEC-001`–`DEC-004`.

### Authority and approvals

A role, skill, or handoff confers no new authority; observation is separate from action. Explicit approval from the project owner (**Xan**) is required before:

- every merge to `main` — no exceptions for agents;
- any release or tag;
- any production deployment or AWS mutation (production commands stay Xan-run);
- any publication or rollout expansion;
- any breaking change to a cross-product interface.

### Delegation and escalation

One architect by default. Substantial implementation, investigation, and testing are delegated to focused workers, defaulting to the **Lite** model; a heavier model requires a justification in terms of specific risk, complexity, or demonstrated limitation, and only the affected task is escalated. Ordinary workers are briefed only on task-relevant rules, scope, exclusions, acceptance criteria, and evidence to return — they do not inherit architect succession or recursive reporting duties.

Product-local decisions stay local; the project owner may work directly with any architect. Decisions affecting cross-product or shared interfaces, security, cost, or operations are escalated to the Georg Chief Architect.

### Public-repo privacy and repository self-sufficiency

`Georg-Project/georg-media` is a **public** repository. Never commit secrets, credentials, private operational IDs or hostnames, or church-specific scripts, and never assume a private branch exists in this repository.

The continuous **Loss Test** applies: a competent successor must be able to understand, develop, test, build, deploy, operate, maintain, and recover the project using only this repository and authorized access to the external systems it documents. Generic dev/build/test/deploy/recovery scripts and runbooks stay in version control. Any pointer to a future private church-specific ops runbook or inventory is marked `TBD` and must contain zero private operational values or identifiers. Loss Test gaps are tracked as defects with evidence, impact, owner, and verification, distinguishing tested recovery from documented assumptions. Reviews never authorize live restores, credential access, or destructive testing. Suggested review points (not scheduled tasks): a roughly monthly drift check, and a roughly quarterly fresh repository-only review.

### Preserved local variations

The pre-existing rules in this file remain in force as local variations, in particular: branch naming `agent/<issue>-<slug>`; the gating of `georg.core.contracts` and database-schema changes on explicit issue instructions; SPDX headers without copyright notices (`AGPL-3.0-only`, and `GPL-2.0-or-later` under `wordpress/`); and the required pre-PR checks above.
