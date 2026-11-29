"""One complete autonomous research run on real PostgreSQL.

This is the acceptance test for the mission's objectives 1-12, exercised through
the production code path: the real collectors, normalizer, deduplicator, evidence
verifier, confidence gate, scoring, provider router (deterministic floor), the real
repository SQL, the delivery state machine and the digest builder. Only HTTP and
Telegram are stubbed, so nothing leaves the machine.

The database must be disposable: the suite truncates every table.
"""

from __future__ import annotations

import os

import pytest

from ai_radar.intelligence import IntelligenceEngine
from ai_radar.models.core import RunStatus
from ai_radar.models.source import SourceRegistry, SourceSpec
from ai_radar.notifications import DeliveryDispatcher
from ai_radar.operations import ResearchPipeline
from ai_radar.operations.digest_job import DigestService
from ai_radar.operations.heartbeat import HeartbeatReporter
from ai_radar.reporting import DigestBuilder
from ai_radar.storage import Database, Repository, apply_migrations
from ai_radar.storage.db import is_disposable_database
from ai_radar.verification import EvidenceVerifier
from support.fakes import FakeTelegram
from support.helpers import mock_client
from support.pipeline import feed, make_handler

DSN = os.environ.get("TEST_DATABASE_URL", "")
ELIGIBLE = bool(DSN) and (
    is_disposable_database(DSN)
    or os.environ.get("AI_RADAR_ALLOW_DESTRUCTIVE_TESTS") == "1"
)

pytestmark = [
    pytest.mark.postgres,
    pytest.mark.skipif(not DSN, reason="TEST_DATABASE_URL is not set"),
    pytest.mark.skipif(
        bool(DSN) and not ELIGIBLE,
        reason="refusing to truncate a database whose name is not test/ci/scratch/sandbox",
    ),
]

TABLES = (
    "deliveries, discovery_sources, analysis_results, pricing_history, discoveries, "
    "workflow_runs, daily_digests, backup_manifests, system_state, analysis_cache, "
    "provider_usage, sources"
)

SPEC = SourceSpec(
    id="test_feed",
    name="Test Feed",
    category="ai_models",
    tier="A",
    method="rss",
    url="https://example.com/feed.xml",
    max_items=10,
)

TITLE = "Introducing Model X, a new model"


class State:
    def __init__(self, *, db, repo, cfg, telegram, http, pipeline) -> None:
        self.db = db
        self.repo = repo
        self.cfg = cfg
        self.telegram = telegram
        self.http = http
        self.pipeline = pipeline
        self.engine = pipeline.engine


@pytest.fixture
async def state(config):
    db = Database(DSN, min_size=1, max_size=3)
    await db.connect()
    await apply_migrations(db)
    async with db.transaction() as cursor:
        await cursor.execute(f"truncate table {TABLES} restart identity cascade")

    repo = Repository(db)
    cfg = config.model_copy(deep=True)
    cfg.sources = SourceRegistry(sources=[SPEC])

    telegram = FakeTelegram()
    http = mock_client(make_handler(feed()))
    engine = IntelligenceEngine(
        settings=cfg.settings,
        signals=cfg.scoring.signals,
        client=http,
        cache=repo,
        metrics=repo,
        providers=[],  # stub AI: the deterministic floor is the configured provider
    )
    dispatcher = DeliveryDispatcher(
        repo,
        telegram,
        worker_id="e2e-worker",
        category_names={"ai_models": "AI Models"},
        max_per_run=5,
    )
    pipeline = ResearchPipeline(
        config=cfg,
        repository=repo,
        http=http,
        engine=engine,
        verifier=EvidenceVerifier(http, cfg.scoring.signals),
        dispatcher=dispatcher,
        heartbeat=HeartbeatReporter(repo, http),
    )
    holder = State(db=db, repo=repo, cfg=cfg, telegram=telegram, http=http, pipeline=pipeline)
    try:
        yield holder
    finally:
        await http.aclose()
        await db.close()


async def rows(db, sql: str, params: tuple = ()) -> list[dict]:
    async with db.transaction() as cursor:
        await cursor.execute(sql, params)
        return list(await cursor.fetchall())


# --------------------------------------------------------------------- the run
async def test_one_run_persists_every_stage_and_alerts_with_required_output(state):
    report = await state.pipeline.run(trigger="e2e")

    assert report.status is RunStatus.COMPLETED, report.errors
    assert report.entries_collected == 1
    assert report.persisted_new == 1
    assert report.alerts_sent == 1
    assert len(state.telegram.sent) == 1

    # --- objective 9: the alert carries what the mission promises --------------
    alert = state.telegram.sent[0]
    for needle in (
        TITLE,
        "What is new",
        "Why it matters",
        "Practical use case",
        "Pricing / licence",
        "Free tier",
        "Availability",
        "Available",
        "Licence",
        "https://example.com/model-x",
        "CONFIRMED",
    ):
        assert needle in alert, f"{needle!r} missing from alert:\n{alert}"

    # --- objectives 1-8 + 11: the persistent record ----------------------------
    discovery = (
        await rows(
            state.db,
            "select id, verdict, pricing_status, confidence, priority_score, status, "
            "verification, analysis_results_count from ("
            "  select d.*, (select count(*) from analysis_results a "
            "               where a.discovery_id = d.id) as analysis_results_count "
            "    from discoveries d) t",
        )
    )[0]
    assert discovery["verdict"] == "CONFIRMED"
    assert discovery["pricing_status"] == "FREE_TIER"
    assert discovery["priority_score"] >= 60
    assert discovery["confidence"] >= state.cfg.confidence_threshold
    assert discovery["status"] == "notified"
    assert discovery["analysis_results_count"] == 1
    assert discovery["verification"]["availability_check"] == "CONFIRMED"

    analysis = (await rows(state.db, "select provider, payload from analysis_results"))[0]
    assert analysis["provider"] == "deterministic"
    assert analysis["payload"]["what_is_new"]
    assert analysis["payload"]["license_note"]

    assert len(await rows(state.db, "select 1 from discovery_sources")) >= 1
    assert len(await rows(state.db, "select 1 from pricing_history")) >= 1

    # --- objective 11: execution state -----------------------------------------
    run_row = (
        await rows(
            state.db,
            "select status, finished_at, recovered_missed_runs from workflow_runs "
            "where run_id = %s",
            (report.run_id,),
        )
    )[0]
    assert run_row["status"] == "completed"
    assert run_row["finished_at"] is not None

    source_row = (
        await rows(
            state.db,
            "select health_status, last_checkpoint, records_collected from sources "
            "where source_id = 'test_feed'",
        )
    )[0]
    assert source_row["health_status"] == "healthy"
    assert source_row["last_checkpoint"] is not None
    assert source_row["records_collected"] == 1

    assert await rows(state.db, "select 1 from system_state where key = 'heartbeat'")

    delivery = (await rows(state.db, "select status, telegram_message_id, attempts from deliveries"))[0]
    assert delivery["status"] == "SENT"
    assert delivery["telegram_message_id"] is not None
    assert delivery["attempts"] == 1

    assert report.ai_provider_counts == {"deterministic": 1}


async def test_an_identical_second_run_never_alerts_twice(state):
    first = await state.pipeline.run(trigger="e2e")
    second = await state.pipeline.run(trigger="e2e")

    assert first.alerts_sent == 1
    assert second.persisted_new == 0
    assert second.alerts_sent == 0
    assert len(state.telegram.sent) == 1
    assert len(await rows(state.db, "select 1 from deliveries")) == 1
    assert len(await rows(state.db, "select 1 from discoveries")) == 1


async def test_digest_reads_stored_history_and_carries_required_output(state):
    await state.pipeline.run(trigger="e2e")

    service = DigestService(
        repository=state.repo,
        telegram=state.telegram,
        builder=DigestBuilder(category_names={"ai_models": "AI Models"}),
        min_confidence=state.cfg.confidence_threshold,
    )
    result = await service.run()

    assert result["status"] == "sent"
    text = result["text"]
    assert len(state.telegram.sent) == 2  # alert + digest

    for needle in (
        TITLE,
        "Free tier",
        "Available",
        "A new model can change which capability",
        "https://example.com/model-x",
    ):
        assert needle in text, f"{needle!r} missing from digest:\n{text}"

    stored = (
        await rows(state.db, "select digest_text, telegram_message_id, discovery_count from daily_digests")
    )[0]
    assert stored["digest_text"] == text
    assert stored["telegram_message_id"] is not None
    assert stored["discovery_count"] == 1


async def test_a_crashed_run_is_closed_and_recovered(state):
    await state.pipeline.run(trigger="e2e")

    # Move the successful run into the past, then leave a run that was killed
    # mid-flight: no finished_at, status 'running'.
    async with state.db.transaction() as cursor:
        await cursor.execute(
            "update workflow_runs set started_at = now() - interval '6 hours', "
            "finished_at = now() - interval '6 hours'"
        )
        await cursor.execute(
            "insert into workflow_runs (run_id, started_at, status, trigger) "
            "values ('crashed-run', now() - interval '3 hours', 'running', 'schedule')"
        )

    report = await state.pipeline.run(trigger="e2e")

    assert report.recovered_missed_runs > 0
    crashed = (
        await rows(state.db, "select status, finished_at from workflow_runs where run_id = 'crashed-run'")
    )[0]
    assert crashed["status"] == "failed"
    assert crashed["finished_at"] is not None
    assert report.status is RunStatus.COMPLETED
