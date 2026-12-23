"""Run with python -m scripts.run_agent. Walk the durable queue, never share the Worker role with graph tools."""

import asyncio
import logging

from app.api.jobs import run_job
from app.db.engine import make_engine, make_sessionmaker
from app.db.persistence import SqlPersistence
from app.main import app, lifespan
from app.observability.metrics import worker_exporter
from app.config import get_settings

log = logging.getLogger("agent.worker")


async def monitor(queue):
    while True:
        await queue.heartbeat("agent")
        await asyncio.sleep(10)


async def main():
    async with lifespan(app):
        settings = app.state.deps.settings
        if not app.state.checkpointer.durable or settings.database_url.startswith("memory"):
            raise RuntimeError("Agent worker requires shared Postgres database and checkpoints")
        engine = make_engine(
            settings.model_copy(update={"database_url": settings.effective_worker_database_url})
        )
        queue = SqlPersistence(make_sessionmaker(engine))
        pulse = asyncio.create_task(monitor(queue))
        try:
            while True:
                if pulse.done():
                    pulse.result()
                work = await queue.claim_job(seconds=settings.agent_lease_seconds)
                if not work:
                    await asyncio.sleep(0.5)
                    continue
                try:
                    await run_job(app, work)
                except Exception:
                    log.exception("Job interrupted, recovery via lease expiry run=%s", work["run_id"])
        finally:
            pulse.cancel()
            await asyncio.gather(pulse, return_exceptions=True)
            await engine.dispose()


if __name__ == "__main__":
    with worker_exporter(get_settings()):
        asyncio.run(main())
