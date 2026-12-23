"""Run synthetic multi-turn API scenarios. Only --live-model permits model network calls.
The database, policy retrieval and all operational tools always stay local.
"""

import argparse
import asyncio
import json
import logging
import math
import os
import time

import httpx


# Each expected step must match both response and ticket facts.
CASES = [
    (
        "fill",
        [("查一下物流", "NEED_INFO", "STATUS_QUERY", None), ("o_1002", "ANSWER", "STATUS_QUERY", "o_1002")],
    ),
    (
        "change",
        [
            ("我要退款", "NEED_INFO", "REFUND_ONLY", None),
            ("不退款了，改查物流", "NEED_INFO", "STATUS_QUERY", None),
            ("订单 o_1001", "ANSWER", "STATUS_QUERY", "o_1001"),
        ],
    ),
    (
        "correct",
        [
            ("请查订单 o_1001 的物流", "ANSWER", "STATUS_QUERY", "o_1001"),
            ("订单号错了，改查订单 o_1002 的物流", "ANSWER", "STATUS_QUERY", "o_1002"),
        ],
    ),
    (
        "eligibility",
        [
            ("买错了，能退款吗？", "NEED_INFO", "REFUND_ONLY", None),
            ("o_1001", "ANSWER", "REFUND_ONLY", "o_1001"),
        ],
    ),
    (
        "withdraw",
        [("我要退款", "NEED_INFO", "REFUND_ONLY", None), ("不用退款了", "NEED_INFO", "UNKNOWN", None)],
    ),
]


class Stub:
    async def structured(self, *, schema_model, **kw):
        from app.domain.schemas import IntentResult, unknown_intent

        if schema_model is not IntentResult:
            raise ValueError("unexpected decision")
        return unknown_intent(), {}


async def evaluate(args):
    os.environ.update(
        APP_ENV="test",
        DATABASE_URL="memory://",
        RAG_BACKEND="memory",
        EMBEDDING_MODEL="",
        CHECKPOINT_BACKEND="memory",
        WORKFLOW_V4_ENABLED="true",
        FINANCE_REAL_WRITES_ENABLED="false",
        AGENT_ASYNC_ENABLED="false",
        # Single fixture owner, isolated in-process evaluation.
        API_USER_PER_MINUTE="10000",
        API_TENANT_PER_MINUTE="10000",
        LLM_MODEL_SMALL="",
        READONLY_LLM_REPHRASE_ENABLED="false",
    )
    if not args.live_model:
        os.environ["LLM_MODEL"] = ""
    from app.main import app, lifespan
    from app.config import get_settings

    get_settings.cache_clear()
    logging.disable(logging.WARNING)
    sem = asyncio.Semaphore(args.concurrency)
    timings, failed = [], []
    async with (
        lifespan(app),
        httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app),
            base_url="http://test",
            headers={"x-tenant-id": "tenant_demo", "x-user-id": "u_demo"},
        ) as client,
    ):
        deps = app.state.deps
        # Use a supported category for the unshipped-cancellation policy fixture.
        deps.tools.orders.orders["o_1001"].category = "APPAREL"
        if args.live_model and not deps.llm:
            raise SystemExit("Configure the LLM before requesting --live-model")
        if not args.live_model:
            deps.llm = Stub()

        async def scenario(name, turns, n):
            async with sem:
                r = await client.post("/api/v1/tickets", json={})
                path = "/api/v1/tickets/" + r.raise_for_status().json()["ticket_id"]
                for idx, (text, response, intent, order) in enumerate(turns):
                    started = time.perf_counter()
                    result = await client.post(
                        path + "/messages", json={"text": text, "message_id": str(idx)}
                    )
                    timings.append(time.perf_counter() - started)
                    ticket = (await client.get(path)).json()
                    actual = [result.json().get("response_type"), ticket["intent"], ticket["order_id"]]
                    if result.status_code != 200 or actual != [response, intent, order]:
                        failed.append(dict(scenario=name, iteration=n, turn=idx + 1, actual=actual))
                        break

        started = time.perf_counter()
        await asyncio.gather(*(scenario(name, turns, n) for n in range(args.repeat) for name, turns in CASES))
        elapsed = time.perf_counter() - started
        db = deps.persistence
        times = sorted(timings)
        count = args.repeat * len(CASES)
        report = dict(
            mode="live-model" if args.live_model else "stub",
            sessions=count,
            passed=count - len(failed),
            messages=len(times),
            concurrency=args.concurrency,
            seconds=round(elapsed, 3),
            p95_ms=round(1000 * times[math.ceil(len(times) * 0.95) - 1], 1),
            unexpected_commands=len(db.commands),
            unexpected_quotes=len(db.quotes),
            unexpected_approvals=len(db.approvals),
            failures=failed[:10],
        )
        print(json.dumps(report, ensure_ascii=False))
        return int(bool(failed or db.commands or db.quotes or db.approvals))


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("--live-model", action="store_true")
    parser.add_argument("--repeat", type=int, default=1)
    parser.add_argument("--concurrency", type=int, default=1)
    args = parser.parse_args()
    if not 1 <= args.concurrency <= 64 or not 1 <= args.repeat <= 200:
        parser.error("Use concurrency 1..64 and repeat 1..200")
    raise SystemExit(asyncio.run(evaluate(args)))
