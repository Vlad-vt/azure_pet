from __future__ import annotations

import json

import httpx
import pytest

from skumatch.evaluation.llm_judge import (
    PROMPT_NAME,
    AzureOpenAIChat,
    Completion,
    LangfuseTracer,
    LLMJudge,
    load_prompts,
    parse_verdict,
)


class FakeModel:
    provider = "fake"
    model = "fake-judge"

    def __init__(self, answers: list[str]) -> None:
        self.answers = answers
        self.prompts: list[str] = []

    def complete(self, prompt: str) -> Completion:
        self.prompts.append(prompt)
        return Completion(self.answers.pop(0), input_tokens=100, output_tokens=20, latency_ms=5.0)


def test_prompts_are_versioned_and_render() -> None:
    prompts = load_prompts()
    assert {1, 2} <= set(prompts)
    p = prompts[2]
    assert p.name == PROMPT_NAME and len(p.sha) == 12
    text = p.render("MILSA. QUARK 250G", "Milsani — Speisequark Magerstufe — 250g")
    assert "MILSA. QUARK 250G" in text and "{line}" not in text


@pytest.mark.parametrize(
    ("raw", "match", "conf", "parsed"),
    [
        ('{"match": true, "confidence": 0.9, "reason": "same"}', True, 0.9, True),
        ('```json\n{"match": false, "confidence": 3}\n```', False, 1.0, True),
        ('{"match": true, "confidence": "x"}', True, 0.0, True),
        ("not json", False, 0.0, False),
    ],
)
def test_parse_verdict(raw: str, match: bool, conf: float, parsed: bool) -> None:
    v = parse_verdict(raw)
    assert (v.match, v.confidence, v.parsed) == (match, conf, parsed)


def test_judge_accumulates_usage_and_parses_attributes() -> None:
    model = FakeModel(
        [
            '{"brand":"same","product":"same","variant":"different","pack_size":"same",'
            '"match":false,"confidence":0.8,"reason":"fat differs"}'
        ]
    )
    judge = LLMJudge(model, load_prompts()[2])
    v = judge.judge(
        "MILSA. VOLLM 3,5% 1L", "Milsani — Frische Vollmilch 1,5% — 1 l", expected=False
    )
    assert not v.match and v.attributes["variant"] == "different"
    assert judge.input_tokens == 100 and judge.output_tokens == 20


def test_azure_openai_chat_request_shape() -> None:
    seen: list[httpx.Request] = []

    def handle(req: httpx.Request) -> httpx.Response:
        seen.append(req)
        body = {
            "choices": [{"message": {"content": '{"match": true}'}}],
            "usage": {"prompt_tokens": 7, "completion_tokens": 3},
        }
        return httpx.Response(200, json=body)

    chat = AzureOpenAIChat(
        "https://r.openai.azure.com",
        "gpt-4.1-mini",
        token_provider=lambda: "tok",
        transport=httpx.MockTransport(handle),
    )
    c = chat.complete("hello")
    assert c.text == '{"match": true}' and c.input_tokens == 7
    req = seen[0]
    assert "/openai/deployments/gpt-4.1-mini/chat/completions" in str(req.url)
    assert req.headers["authorization"] == "Bearer tok"
    payload = json.loads(req.content)
    assert payload["temperature"] == 0 and payload["response_format"] == {"type": "json_object"}


def test_langfuse_tracer_batches_trace_generation_and_score() -> None:
    posted: list[dict[str, object]] = []

    def handle(req: httpx.Request) -> httpx.Response:
        if req.url.path == "/api/public/ingestion":
            posted.append(json.loads(req.content))
            return httpx.Response(207, json={"successes": [], "errors": []})
        return httpx.Response(404)

    tracer = LangfuseTracer(
        "pk", "sk", "https://lf.test", session_id="s1", transport=httpx.MockTransport(handle)
    )
    judge = LLMJudge(FakeModel(['{"match": true, "confidence": 1}']), load_prompts()[1], tracer)
    judge.judge("line", "cand", expected=False, metadata={"task": "validation"})
    tracer.flush()
    events = posted[0]["batch"]
    assert isinstance(events, list)
    types = [e["type"] for e in events]
    assert types == ["trace-create", "generation-create", "score-create"]
    gen = events[1]["body"]
    assert gen["promptName"] == PROMPT_NAME and gen["promptVersion"] == 1
    assert gen["usageDetails"] == {"input": 100, "output": 20}
    assert events[0]["body"]["sessionId"] == "s1"
    assert events[2]["body"]["value"] == 0.0  # judged match, expected no match


def test_langfuse_sync_creates_missing_versions_only() -> None:
    created: list[dict[str, object]] = []
    prompts = load_prompts()

    def handle(req: httpx.Request) -> httpx.Response:
        if req.method == "POST":
            body = json.loads(req.content)
            created.append(body)
            return httpx.Response(201, json={"version": len(created)})
        if req.url.params.get("version") == "1":
            return httpx.Response(200, json={"prompt": prompts[1].template})
        return httpx.Response(404)

    tracer = LangfuseTracer("pk", "sk", "https://lf.test", transport=httpx.MockTransport(handle))
    mapping = tracer.sync_prompts(prompts, production=2)
    assert [c["config"]["repo_version"] for c in created] == [v for v in sorted(prompts) if v != 1]
    assert created[-1]["labels"] == ["production"]
    assert mapping[1] == 1
