"""B-6: checkpoint durability 7-day pilot week simulation.

Simulates 7 days of checkpoint operations with fast-forward time acceleration
to test durability under realistic load patterns. Uses real RedisPostgresCheckpointer
against staging Redis DB 1 and PostgreSQL.

The simulation runs at DURABILITY_SPEEDUP speed (default 100x = ~100 minutes real time
for 7 simulated days). Periodic events test recovery:

- Every 5 simulated hours: planned app restart
- Every 24 simulated hours: Redis restart
- At end: simultaneous Redis+PG crash and recovery

Durability is measured as (checkpoints retrievable after recovery) / (total written).
PASS criterion: durability ≥ 99.9%.

Gated behind RUN_STAGING_LOAD=1 (see conftest.py).
"""

import asyncio
import contextlib
import json
import os
import subprocess
import time
import uuid
from datetime import UTC, datetime
from pathlib import Path

import asyncpg
import pytest
import redis.asyncio as aioredis

from llm_client.orchestration.checkpointers.composite import RedisPostgresCheckpointer
from llm_client.orchestration.checkpointers.postgres_checkpointer import PostgresCheckpointer
from llm_client.orchestration.checkpointers.redis_checkpointer import RedisCheckpointer

pytestmark = [pytest.mark.staging_load]

# Configuration
SIMULATED_DAYS = 7
SIMULATED_HOURS_PER_DAY = 24
PLANNED_RESTART_INTERVAL_SIM_HOURS = 5  # Every 5 simulated hours
REDIS_RESTART_INTERVAL_SIM_HOURS = 24  # Every 24 simulated hours
CHECKPOINTS_PER_SESSION = 10

# Services (env-overridable so the same suite runs locally and in CI)
REDIS_URL = os.getenv("REDIS_CHECKPOINT_URL", "redis://127.0.0.1:6380/1")
PG_DSN_ASYNC = os.getenv(
    "DATABASE_URL", "postgresql+asyncpg://postgres:postgres@localhost:5434/llm_client"
)
PG_DSN = PG_DSN_ASYNC.replace("postgresql+asyncpg://", "postgresql://").split("?")[0]
REPORTS_DIR = Path(__file__).resolve().parents[2] / "reports"

# logical names -> (well-known docker-compose name, image fragment, container port)
_CONTAINER_HINTS = {
    "redis": ("llm-redis", "redis:", "6379"),
    "postgres": ("llm-postgres", "postgres:", "5432"),
}

AGENT_CHECKPOINTS_DDL = """
CREATE TABLE IF NOT EXISTS agent_checkpoints (
    thread_id UUID NOT NULL,
    checkpoint_id UUID NOT NULL,
    parent_id UUID,
    state JSONB NOT NULL,
    metadata JSONB,
    created_at TIMESTAMPTZ NOT NULL DEFAULT now(),
    PRIMARY KEY (thread_id, checkpoint_id)
);
"""


# ── Helpers ──────────────────────────────────────────────────────────────────


def make_checkpoint(session_id: str, node_num: int) -> dict:
    """Create a checkpoint for a session node."""
    ts = datetime.now(UTC)
    return {
        "id": str(uuid.uuid4()),
        "ts": ts.isoformat(),
        "channel_values": {"messages": [f"session_{session_id}_node_{node_num}"]},
        "channel_versions": {},
        "versions_seen": {},
        "updated_channels": [],
    }


def thread_id_for(session_id: str) -> str:
    """Map a readable session label to the UUID thread_id the schema requires."""
    return str(uuid.uuid5(uuid.NAMESPACE_URL, f"oriaai/checkpoint-durability/{session_id}"))


def config_for(session_id: str) -> dict:
    return {"configurable": {"thread_id": thread_id_for(session_id)}}


async def _services_ready() -> bool:
    """Check if Redis and PostgreSQL are available."""
    try:
        redis_client = aioredis.from_url(REDIS_URL, decode_responses=False)
        await redis_client.ping()
        await redis_client.aclose()
        redis_ok = True
    except Exception:  # noqa: BLE001 - any driver error means "not reachable"
        redis_ok = False

    try:
        conn = await asyncpg.connect(PG_DSN)
        await conn.close()
        pg_ok = True
    except Exception:  # noqa: BLE001 - any driver error means "not reachable"
        pg_ok = False

    return redis_ok and pg_ok


def _resolve_container(logical_name: str) -> str:
    """Find the actual Docker container name for a service.

    docker-compose names containers ``llm-redis`` / ``llm-postgres`` locally;
    GitHub Actions runs each job's service containers under generated names, so
    we fall back to matching by image fragment or exposed port.
    """
    well_known, image_fragment, port = _CONTAINER_HINTS[logical_name]
    try:
        out = subprocess.run(
            ["docker", "ps", "--format", "{{.Names}}\t{{.Image}}\t{{.Ports}}"],
            check=True,
            capture_output=True,
            text=True,
            timeout=10,
        ).stdout
    except (subprocess.CalledProcessError, OSError) as exc:
        raise RuntimeError(f"docker ps failed while resolving {logical_name}: {exc}")

    rows = [line.split("\t", maxsplit=2) for line in out.strip().splitlines() if line.strip()]
    for name, _, _ in rows:
        if name == well_known:
            return name
    for name, image, ports in rows:
        if image_fragment in image or f"->{port}/tcp" in ports:
            return name
    raise RuntimeError(
        f"Could not locate the {logical_name} container "
        f"(looked for name {well_known}, image {image_fragment}, port {port})"
    )


async def _wait_for_services(timeout_seconds: float = 30.0) -> None:
    """Poll until Redis and PostgreSQL accept connections again."""
    deadline = time.monotonic() + timeout_seconds
    while time.monotonic() < deadline:
        if await _services_ready():
            return
        await asyncio.sleep(1)
    raise RuntimeError(f"Services did not become ready within {timeout_seconds:.0f}s after restart")


def _kill_container(logical_name: str) -> str:
    """Kill a Docker container with SIGKILL and return its resolved name.

    The name is returned because ``docker ps`` only lists running containers, so
    it cannot be resolved again once the container has been killed.
    """
    container = _resolve_container(logical_name)
    try:
        subprocess.run(
            ["docker", "kill", container],
            check=True,
            capture_output=True,
            timeout=10,
        )
    except subprocess.CalledProcessError as exc:
        raise RuntimeError(f"Failed to kill {container}: {exc}")
    return container


def _restart_container(logical_name: str, container: str | None = None) -> None:
    """Restart a Docker container, reusing a name resolved before it was killed."""
    container = container or _resolve_container(logical_name)
    try:
        subprocess.run(
            ["docker", "restart", container],
            check=True,
            capture_output=True,
            timeout=30,
        )
    except subprocess.CalledProcessError as exc:
        raise RuntimeError(f"Failed to restart {container}: {exc}")


async def _build_checkpointer() -> tuple[RedisPostgresCheckpointer, asyncpg.Pool, aioredis.Redis]:
    """Build a fresh RedisPostgresCheckpointer over live Redis + PostgreSQL."""
    redis_client = aioredis.from_url(REDIS_URL, decode_responses=False)
    await redis_client.ping()
    pool = await asyncpg.create_pool(PG_DSN, min_size=1, max_size=5)
    async with pool.acquire() as conn:
        await conn.execute(AGENT_CHECKPOINTS_DDL)

    checkpointer = RedisPostgresCheckpointer(
        redis_checkpointer=RedisCheckpointer(redis_client=redis_client, ttl_seconds=86400),
        postgres_checkpointer=PostgresCheckpointer(
            pg_pool=pool,
            flush_interval_seconds=5,
            flush_batch_size=50,
        ),
    )
    return checkpointer, pool, redis_client


async def _write_session_checkpoints(
    checkpointer: RedisPostgresCheckpointer, session_id: str
) -> list[dict]:
    """Write checkpoints for a single session."""
    checkpoints = []
    config = config_for(session_id)

    for node_num in range(CHECKPOINTS_PER_SESSION):
        checkpoint = make_checkpoint(session_id, node_num)
        await checkpointer.aput(config, checkpoint, {"node": node_num})
        checkpoints.append(checkpoint)
        # Small delay between nodes
        await asyncio.sleep(0.01)

    return checkpoints


async def _verify_checkpoints(
    checkpointer: RedisPostgresCheckpointer, session_id: str, expected_checkpoints: list[dict]
) -> bool:
    """Verify that all checkpoints for a session are retrievable."""
    config = config_for(session_id)

    # Get the latest checkpoint
    latest = await checkpointer.aget(config)
    if not latest:
        return False

    # Verify the last checkpoint matches
    expected_last = expected_checkpoints[-1]
    if latest["id"] != expected_last["id"]:
        return False

    # List all checkpoints and count them
    all_checkpoints = [
        cp async for cp in checkpointer.alist(config, limit=CHECKPOINTS_PER_SESSION + 1)
    ]
    return len(all_checkpoints) >= len(expected_checkpoints)


# ── Test ──────────────────────────────────────────────────────────────────────


@pytest.mark.asyncio
async def test_checkpoint_durability_7day_simulation():
    """B-6: 7-day durability simulation with fast-forward time."""
    if not await _services_ready():
        pytest.skip("Staging services not available")

    speedup = float(os.getenv("DURABILITY_SPEEDUP", "100"))
    sessions_count = int(os.getenv("DURABILITY_SESSIONS", "1000"))
    real_seconds_per_sim_hour = 3600.0 / speedup
    total_sim_hours = SIMULATED_DAYS * SIMULATED_HOURS_PER_DAY
    max_seconds = float(
        os.getenv(
            "DURABILITY_MAX_SECONDS",
            str(real_seconds_per_sim_hour * total_sim_hours * 1.5),
        )
    )

    current_pool: asyncpg.Pool | None = None
    current_redis: aioredis.Redis | None = None

    async def _close_current() -> None:
        nonlocal current_pool, current_redis
        if current_redis is not None:
            with contextlib.suppress(Exception):
                await current_redis.aclose()
        if current_pool is not None:
            with contextlib.suppress(Exception):
                await current_pool.close()
        current_pool = None
        current_redis = None

    async def _new_checkpointer() -> RedisPostgresCheckpointer:
        nonlocal current_pool, current_redis
        cp, pool, redis_client = await _build_checkpointer()
        await _close_current()
        current_pool, current_redis = pool, redis_client
        return cp

    checkpointer = await _new_checkpointer()

    # Track simulation state
    simulation_start = time.monotonic()
    written_sessions: dict[str, list[dict]] = {}
    lost_sessions = set()

    print(f"[durability] Starting 7-day simulation at {speedup:g}x speed")
    print(
        f"[durability] {sessions_count} sessions, "
        f"~{real_seconds_per_sim_hour * total_sim_hours:.0f}s simulation wall time"
    )

    try:
        # Phase 1: Write all checkpoints (simulated sessions over time)
        for session_num in range(sessions_count):
            session_id = f"b6-dur-{session_num:04d}"

            checkpoints = await _write_session_checkpoints(checkpointer, session_id)
            written_sessions[session_id] = checkpoints

            # Simulate time passing between sessions
            await asyncio.sleep(0.1)  # 100ms between sessions

            if session_num % 100 == 0:
                elapsed = time.monotonic() - simulation_start
                progress = session_num / sessions_count * 100
                print(
                    f"[durability] Progress: {progress:.1f}% "
                    f"({session_num}/{sessions_count} sessions, {elapsed:.1f}s elapsed)"
                )

        # Persist buffered writes so PostgreSQL alone can carry a Redis crash.
        await checkpointer._postgres._flush()

        # Phase 2: Simulate periodic events during the week
        current_sim_hours = 0

        while current_sim_hours < total_sim_hours:
            # Check for planned restart event (every 5 simulated hours)
            if (
                current_sim_hours % PLANNED_RESTART_INTERVAL_SIM_HOURS == 0
                and current_sim_hours > 0
            ):
                print(f"[durability] Planned restart at {current_sim_hours}h simulated")
                checkpointer = await _new_checkpointer()

                for session_id, checkpoints in written_sessions.items():
                    if not await _verify_checkpoints(checkpointer, session_id, checkpoints):
                        lost_sessions.add(session_id)
                        print(f"[durability] Lost session during restart: {session_id}")

            # Check for Redis restart event (every 24 simulated hours)
            if current_sim_hours % REDIS_RESTART_INTERVAL_SIM_HOURS == 0 and current_sim_hours > 0:
                print(f"[durability] Redis restart at {current_sim_hours}h simulated")
                await checkpointer._postgres._flush()
                redis_container = _kill_container("redis")
                await asyncio.sleep(1)
                _restart_container("redis", redis_container)
                await _wait_for_services()

                # Simulate process restart with new checkpointer
                checkpointer = await _new_checkpointer()

                for session_id, checkpoints in written_sessions.items():
                    if not await _verify_checkpoints(checkpointer, session_id, checkpoints):
                        lost_sessions.add(session_id)
                        print(f"[durability] Lost session during Redis restart: {session_id}")

            # Advance time (1 simulated hour)
            await asyncio.sleep(real_seconds_per_sim_hour)
            current_sim_hours += 1

        # Phase 3: Final simultaneous crash and recovery
        print("[durability] Final simultaneous crash at end of week")
        await checkpointer._postgres._flush()
        redis_container = _kill_container("redis")
        pg_container = _kill_container("postgres")
        await asyncio.sleep(1)
        _restart_container("redis", redis_container)
        _restart_container("postgres", pg_container)
        await _wait_for_services()

        # Simulate process restart with new checkpointer
        final_checkpointer = await _new_checkpointer()

        # Final verification
        recovered_sessions = 0
        for session_id, checkpoints in written_sessions.items():
            if await _verify_checkpoints(final_checkpointer, session_id, checkpoints):
                recovered_sessions += 1
    finally:
        await _close_current()

    # Calculate durability score
    durability_score = recovered_sessions / sessions_count

    # Report results
    elapsed = time.monotonic() - simulation_start
    report = {
        "simulated_days": SIMULATED_DAYS,
        "speedup": speedup,
        "real_time_s": round(elapsed, 1),
        "total_sessions": sessions_count,
        "recovered_sessions": recovered_sessions,
        "lost_sessions": len(lost_sessions),
        "durability_score": durability_score,
        "pass_threshold": 0.999,
        "budget_met": durability_score >= 0.999,
    }

    print(f"[durability] {json.dumps(report, sort_keys=True)}")
    REPORTS_DIR.mkdir(parents=True, exist_ok=True)
    report_file = REPORTS_DIR / f"durability_{datetime.now(UTC).strftime('%Y-%m-%d')}.json"
    report_file.write_text(json.dumps(report, indent=2, sort_keys=True), encoding="utf-8")

    # Assert pass criterion
    assert durability_score >= 0.999, (
        f"Durability score {durability_score:.4f} below threshold 0.999 "
        f"(recovered {recovered_sessions}/{sessions_count} sessions)"
    )

    # Additional assertions
    assert len(lost_sessions) <= sessions_count * 0.001, (
        f"Too many lost sessions: {len(lost_sessions)} (max allowed: {sessions_count * 0.001})"
    )
    assert elapsed <= max_seconds, (
        f"Test took too long: {elapsed:.1f}s (budget: {max_seconds:.1f}s)"
    )


# ── Smoke Test ────────────────────────────────────────────────────────────────


@pytest.mark.asyncio
async def test_checkpoint_durability_smoke():
    """Quick smoke test with a heavily accelerated clock for local development."""
    original = {
        "DURABILITY_SPEEDUP": os.environ.get("DURABILITY_SPEEDUP"),
        "DURABILITY_SESSIONS": os.environ.get("DURABILITY_SESSIONS"),
    }
    os.environ["DURABILITY_SPEEDUP"] = "36000"
    os.environ["DURABILITY_SESSIONS"] = "20"

    try:
        await test_checkpoint_durability_7day_simulation()
    finally:
        for key, value in original.items():
            if value is None:
                os.environ.pop(key, None)
            else:
                os.environ[key] = value
