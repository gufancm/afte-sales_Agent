from types import SimpleNamespace
from unittest.mock import AsyncMock

import httpx
import pytest
from openai import APIStatusError
from pydantic import BaseModel

from app.config import Settings
from app.llm.adapter import OpenAICompatibleLLM, LLMSettings, ModelRefusal
from app.llm.budget import Allowance, ModelLimitExceeded, current_allowance


class Answer(BaseModel):
    value: int


def reply(value, refusal=None):
    message = SimpleNamespace(content=value, refusal=refusal)
    return SimpleNamespace(
        choices=[SimpleNamespace(message=message, finish_reason="stop")],
        usage=SimpleNamespace(model_dump=lambda: {"input_tokens": 3, "output_tokens": 4}),
    )


@pytest.fixture
def model():
    config = Settings(_env_file=None, llm_model="main", llm_fallback_model="backup",
                      llm_max_output_tokens=40, llm_max_retries=0, llm_api_style="chat_completions",
                      llm_supports_json_schema=True)
    adapter = OpenAICompatibleLLM(LLMSettings.from_app(config), count_tokens=lambda _: 5)
    token = current_allowance.set(Allowance(tokens=1000, calls=3))
    try:
        yield adapter
    finally:
        current_allowance.reset(token)


async def invoke(model):
    return await model.structured(messages=[{"role":"user","content":"test"}],
                                  schema_model=Answer, prompt_version="test")


async def test_fallback_and_repair_share_budget(model):
    model._send_once = AsyncMock(side_effect=[TimeoutError(), reply("{}"), reply('{"value":5}')])
    result, audit = await invoke(model)
    assert result.value == 5
    assert [c.kwargs["model"] for c in model._send_once.await_args_list] == ["main", "backup", "main"]
    assert audit["usage"] == {"prompt_tokens": 6, "completion_tokens": 8, "total_tokens": 14}
    assert current_allowance.get() == Allowance(tokens=936, calls=0)
    with pytest.raises(ModelLimitExceeded, match="calls"):
        await invoke(model)
    assert model._send_once.await_count == 3


async def test_insufficient_budget_stops_before_provider(model):
    model._send_once = AsyncMock()
    current_allowance.get().tokens = 49
    with pytest.raises(ModelLimitExceeded, match="tokens"):
        await invoke(model)
    model._send_once.assert_not_awaited()


@pytest.mark.parametrize("status", [401, 403, 429, 503])
async def test_only_transient_errors_switch_model(model, status):
    request = httpx.Request("POST", "https://model.invalid")
    error = APIStatusError("error", response=httpx.Response(status, request=request), body=None)
    model._send_once = AsyncMock(side_effect=[error, reply('{"value":3}')])
    if status in (401, 403):
        with pytest.raises(APIStatusError):
            await invoke(model)
        assert model._send_once.await_count == 1
    else:
        _, audit = await invoke(model)
        assert audit["model"] == "backup" and model._send_once.await_count == 2


async def test_model_refusal_does_not_fall_back(model):
    model._send_once = AsyncMock(return_value=reply("", refusal="refused"))
    with pytest.raises(ModelRefusal):
        await invoke(model)
    assert model._send_once.await_count == 1


def test_worker_registry_is_scrapable_on_private_port(unused_tcp_port):
    from app.observability.metrics import worker_exporter

    settings = Settings(_env_file=None, worker_metrics_host="127.0.0.1", worker_metrics_port=unused_tcp_port)
    with worker_exporter(settings), httpx.Client(trust_env=False, timeout=3) as client:
        metrics = client.get(f"http://127.0.0.1:{unused_tcp_port}/metrics").raise_for_status().text
        assert "aftersale_job_duration_seconds" in metrics
        assert "aftersale_model_fallback_total" in metrics


def test_secrets_are_not_in_settings_repr():
    settings = Settings(_env_file=None, llm_api_key="key-123-private", jwt_secret="jwt-private",
                        database_url="postgresql://db:db-private@localhost/app")
    assert "private" not in repr(settings)
