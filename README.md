# AI Radar V1.0

An autonomous AI research agent that runs entirely on free cloud tiers. It
collects from 24 official sources across seven categories, verifies each candidate
against real evidence, analyses it with free-tier models, stores what qualifies in
PostgreSQL, alerts Telegram only for evidence-confirmed discoveries, sends a daily
digest, recovers missed runs, monitors its own heartbeat and backs itself up to
Google Drive — with the development PC switched off.

## Status

Read this before trusting anything else in the repo.

| Area | State |
|---|---|
| Source code, migrations, workflows, tests | **Implemented** |
| Unit + failure + end-to-end + workflow suites | **Tested locally** — 326 passed, 20 skipped (Python 3.12.10, 2026-11-24) |
| Collectors against real endpoints | **Tested against real services** (24/24 responded, 436 entries on 2026-11-24) |
| PostgreSQL migrations + non-destructive verifier | **Executed against Supabase** (2026-11-24) — 3 migrations, 13 tables, 14/14 checks, 0 leftover rows |
| Destructive PostgreSQL integration suite | **Blocked** — needs a disposable test database; 16 tests skipped |
| free.ai live contract | **PASSED** — one authenticated call, HTTP 200, validated payload, 571 tokens |
| Gemini / Groq live contracts | **Not configured** — no keys; skipped |
| Telegram | **PARTIAL** — token present; `getMe` timed out from this PC, so authentication is UNVERIFIED; no chat id configured, so nothing was sent |
| Google Drive backup / restore | **Not configured** — no OAuth grant; skipped |
| Cloud deployment | **Not deployed** — no Git remote and no `gh` CLI on this PC; needs the owner's account |
| PC-independence acceptance test | **NOT VERIFIED** — cannot be claimed until run with the PC off |

The full evidence table is in [`docs/final-report.md`](docs/final-report.md).

`PC_INDEPENDENCE_STATUS = NOT_VERIFIED` — set to `VERIFIED` only after the
PC-off acceptance test in [docs/FINAL_PRE_DEPLOYMENT_AUDIT.md](docs/FINAL_PRE_DEPLOYMENT_AUDIT.md) §14 passes.

## Pipeline

```
COLLECT → NORMALIZE → FILTER → CANONICALIZE → DEDUPLICATE → VERIFY
        → AI ANALYSIS → CONFIDENCE CHECK → PRIORITY SCORING → PERSIST → NOTIFY
```

Hard rules enforced in code, not by convention:

- A collector never notifies anything; only the dispatcher talks to Telegram, and
  only about rows already committed.
- Low-confidence discoveries are discarded **completely** — no row, no alert, no
  digest entry, only a counter.
- A source checkpoint advances only after its records are durably persisted.
- Alerts require a CONFIRMED verdict, priority ≥ 3/5, a calibrated confidence
  threshold and Tier A evidence. PARTIAL discoveries are stored as a watchlist and
  never alerted.
- Pricing is `UNVERIFIED` unless the collected text states it. A free trial is
  never reported as free; open weights are never reported as open source.

## Quick start (development PC)

```powershell
python -m venv .venv
.\.venv\Scripts\Activate.ps1
python -m pip install --upgrade pip setuptools wheel
pip install -r requirements.lock
pip install -e .
Copy-Item .env.example .env      # then fill in what you have
ai-radar doctor                  # PASS/FAIL/WARN per integration
ai-radar migrate                 # create the schema
ai-radar research --dry-run      # full pipeline, never sends Telegram
ai-radar collect --source openai_news   # inspect one source without persisting
```

`python -m pytest tests` runs the offline suite. `-m postgres` and `-m live` need a
database and real credentials respectively.

A documented placeholder such as `<github-read-only-pat>` is treated as **not
configured**, never as a credential: copying `.env.example` to `.env` cannot make
the app authenticate with a placeholder.

## Commands

| Command | Purpose |
|---|---|
| `ai-radar research` | full pipeline (what `research.yml` runs) |
| `ai-radar digest` | build/send the daily digest |
| `ai-radar backup` | export → upload → re-download → verify |
| `ai-radar restore` | restore or `--verify-only` a backup into an isolated DB |
| `ai-radar maintenance` | staleness, queue review, pruning, quota report |
| `ai-radar heartbeat` | evaluate staleness from stored state |
| `ai-radar migrate` | apply SQL migrations (checksum-guarded) |
| `ai-radar doctor` | verify config and every live integration |
| `ai-radar sources --validate` | check the registry contract |
| `ai-radar notify --check` | validate the bot token and chat id read-only (`getMe`/`getChat`; sends nothing) |
| `ai-radar notify --test` | one Telegram test message (requires explicit approval) |
| `ai-radar collect` | collect without persisting (diagnostics) |

Exit codes: `0` success, `1` runtime failure, `2` configuration problem.

## Layout

```
.github/workflows/   research, digest, backup, maintenance, tests
config/              sources, scoring, categories, schedule policy, calibration
database/migrations/ idempotent SQL schema
src/ai_radar/        the monolith (see docs/architecture.md)
scripts/             evaluation, source probe, lock generation
tests/               unit, integration, failure, evaluation
docs/                architecture, setup, deployment, security, recovery, cost
```

## Documentation

- [**Final V1 acceptance report**](FINAL_V1_ACCEPTANCE_REPORT.md)
- [**Staging validation before production**](docs/staging-validation.md)
- [Pre-deployment audit checklist](docs/pre_deployment_audit.md)
- [Cloud integration checklist](docs/cloud_integration_checklist.md)
- [Final pre-deployment audit](docs/FINAL_PRE_DEPLOYMENT_AUDIT.md)
- [Repository audit and engineering plan](docs/project-audit.md)
- [Architecture](docs/architecture.md)
- [Source registry](docs/sources.md)
- [Windows setup](docs/setup-windows.md) · [Android management](docs/setup-android.md)
- [Cloud deployment](docs/deployment.md) · [Security](docs/security.md)
- [Backup and restore](docs/backup-restore.md) · [Recovery](docs/recovery.md)
- [Cost model](docs/cost-model.md) · [Final verification report](docs/final-report.md)

## Deliberate non-goals in V1

No LangChain or multi-agent framework, no vector search, no JavaScript-rendered
scraping, no paid APIs, no local scheduler, no exactly-once Telegram delivery
claim. Each of these is either unnecessary for the requirements or impossible to
honour honestly.

## Cost

Target ₹0/month: GitHub Actions free minutes, Supabase free database, Gemini and
Groq free tiers, Google Drive free storage, healthchecks.io free checks. See
[docs/cost-model.md](docs/cost-model.md) for limits and what breaks first.
