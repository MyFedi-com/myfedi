# pyfedi/

A fork of PieFed: a Flask + Postgres + Redis + Celery fediverse link aggregator / forum, federating over ActivityPub.

## Deployment agnostic

This repo is application code only and must stay deployment agnostic:

- Never name, hard-code or describe any specific instance, domain, host, server path or user that this software is
  deployed to: not in code, tests, fixtures, comments, docs, specs, plans, commit messages or this file. Use
  configuration (env vars, settings, admin UI) and generic examples (`example.com`, `piefed.example`) instead.
- No server-management tooling here (units, host config, deploy/backup scripts). `deploy/` is in `.gitignore`; keep it
  there and never recreate or commit it.

## Remotes and branches

- `origin` is upstream PieFed (codeberg.org/rimu/pyfedi); `github` is our fork (github.com/MyFedi-com/myfedi; blentz/myfedi until 2026-12-22, blentz/pyfedi until 2026-12-17).
- Day-to-day work is on the deployment branch the workspace CLAUDE.md names (if present); feature branches as
  `feat/...`.
- Keep upstream mergeable: prefer additive changes over rewriting upstream code.
- Push only when the user asks; some branches are deployed automatically (see the workspace CLAUDE.md, if present).

## Docs

- `docs/ARCHITECTURE.md`, `docs/KEY_TERMS.md`, `docs/developer_docs/`: how PieFed works.
- `dev_notes.md`: upstream's conventions; `FEDERATION.md`; `SECURITY.md`.
- `docs/CHANGES-since-v1.9.6.md`: what the fork changes relative to upstream.
- `docs/superpowers/specs/` and `docs/superpowers/plans/`: design specs and implementation plans for fork features.

## Quality bar: zero tolerance for bugs

- Testing is as comprehensive as possible: every change ships with tests for its behaviour, its edge cases and its
  failure paths, and a bug fix starts with a test that fails without it.
- Coverage stays at 100%. A run passes only with 0 errors and 0 warnings: test failures, lint findings and the
  warnings pytest reports all count.
- Libraries and tooling stay as up to date as possible: take new releases of dependencies and tools promptly,
  rather than pinning to old versions.

## Code comments

Comments must follow these patterns:

1. A **file header** describes the file's role in the application.
2. A **class header** documents the class's usage and architecture.
3. A **function header** documents how, why and when to use the function.
4. **In-code comments** are avoided, unless one explains why an unusual technical decision was made.

## Tests and lint

- `./scripts/run_tests.sh [pytest args]`: runs the suite in disposable podman-compose containers (`compose.test.yaml`); also
  runs the JS tests if `node` is installed. `./scripts/run_tests.sh --down` cleans up after a killed run.
- `./scripts/run_tests.sh --affected [BASE] [pytest args]`: only the test modules a change affects, chosen from the map
  that every local run updates (tests/README.md). For the time while you work; CI still runs everything.
- `./scripts/run_tests_remote.sh [pytest args]`: the same on another podman connection (`REMOTE_PODMAN`, default
  `remote-gpu`). Prefer it for full-suite or coverage runs so the laptop isn't loaded.
- CI (`.github/workflows/tests.yml`) splits the suite over four machines (`--shard=I/4`, tests/README.md) and
  combines their coverage in its final `tests` job.
- `coverage_floors.ini` sets per-module coverage floors. Floors only ever rise: never lower one to make a run pass.
  The target is 100% for every module (see "Quality bar" above); raise floors as coverage reaches them.
- Lint with `ruff` (`ruff.toml`).

## Notes

- `compose.*.yaml`, `Dockerfile`, and in `scripts/` the `entrypoint*.sh` and the `*.sh` job scripts (`daily.sh`,
  `send_queue.sh`, …) are the app's generic packaging. Every shell script lives in `scripts/` (moved from the repo
  root on 2026-12-17) and runs from the repo root. Deployments invoke the job scripts by path, so treat their names and arguments as an
  interface: don't rename or change them casually, and call out such changes to the user.
- `pgdata/`, `media/`, `logs/`, `tmp/` are local runtime data: don't read through or commit them.
- Git worktrees live under `.claude/worktrees/`.
