"""LLM-as-a-judge for SKU matches, with versioned prompts and optional Langfuse tracing.

The judge answers one question: *does this catalog SKU denote the product on this invoice
line?* It is used (offline only) to

1. **validate itself** on ambiguous SKUs — ``hard_negatives`` lines paired with their ground
   truth (expected *match*) and with their near-identical sibling (expected *no match*);
2. **audit retrieval misses** — when Hybrid's #1 differs from the label, is the prediction an
   acceptable match (label noise / duplicate SKU) or a real error?

Prompts live in ``prompts/judge/v<N>.txt``; the version is part of every MLflow run and Langfuse
trace, and versions are synced to Langfuse prompt management. Providers: Azure OpenAI (keyless
Entra ID, EU data zone), OpenAI, Gemini. Without a configured provider nothing runs or bills.
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import time
import uuid
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, Protocol

import httpx

PROMPT_NAME = "sku-match-judge"
PROMPT_DIR = Path(__file__).resolve().parents[3] / "prompts" / "judge"
_VERSION_RE = re.compile(r"^v(\d+)\.txt$")


# --------------------------------------------------------------------------- prompts
@dataclass(frozen=True, slots=True)
class PromptVersion:
    name: str
    version: int
    template: str

    @property
    def sha(self) -> str:
        return hashlib.sha256(self.template.encode()).hexdigest()[:12]

    def render(self, line: str, candidate: str) -> str:
        return self.template.format(line=line, candidate=candidate)


def load_prompts(directory: Path = PROMPT_DIR) -> dict[int, PromptVersion]:
    prompts: dict[int, PromptVersion] = {}
    for path in sorted(directory.glob("v*.txt")):
        m = _VERSION_RE.match(path.name)
        if m:
            v = int(m.group(1))
            prompts[v] = PromptVersion(PROMPT_NAME, v, path.read_text(encoding="utf-8"))
    if not prompts:
        raise FileNotFoundError(f"no judge prompts in {directory}")
    return prompts


# --------------------------------------------------------------------------- chat models
@dataclass(slots=True)
class Completion:
    text: str
    input_tokens: int
    output_tokens: int
    latency_ms: float


class ChatModel(Protocol):
    provider: str
    model: str

    def complete(self, prompt: str) -> Completion: ...


def _post_with_retry(
    client: httpx.Client, url: str, *, json_body: dict[str, Any], headers: dict[str, str]
) -> httpx.Response:
    for attempt in range(5):
        resp = client.post(url, json=json_body, headers=headers)
        if resp.status_code == 429 or resp.status_code >= 500:
            time.sleep(min(float(resp.headers.get("retry-after", 2 ** (attempt + 1))), 30))
            continue
        resp.raise_for_status()
        return resp
    raise RuntimeError("chat completion failed after retries")


class AzureOpenAIChat:
    """Keyless Azure OpenAI chat completions (Entra ID token)."""

    provider = "azure_openai"

    def __init__(
        self,
        endpoint: str,
        deployment: str,
        *,
        token_provider: Callable[[], str] | None = None,
        transport: httpx.BaseTransport | None = None,
    ) -> None:
        from skumatch.embeddings.azure_openai import API_VERSION, _entra_token_provider

        self.model = deployment
        self._url = (
            f"{endpoint.rstrip('/')}/openai/deployments/{deployment}/chat/completions"
            f"?api-version={API_VERSION}"
        )
        self._token = token_provider or _entra_token_provider()
        self._client = httpx.Client(timeout=60, transport=transport)

    def complete(self, prompt: str) -> Completion:
        t0 = time.perf_counter()
        resp = _post_with_retry(
            self._client,
            self._url,
            json_body={
                "messages": [{"role": "user", "content": prompt}],
                "temperature": 0,
                "response_format": {"type": "json_object"},
            },
            headers={"Authorization": f"Bearer {self._token()}"},
        )
        data = resp.json()
        usage = data.get("usage", {})
        return Completion(
            text=str(data["choices"][0]["message"]["content"]),
            input_tokens=int(usage.get("prompt_tokens", 0)),
            output_tokens=int(usage.get("completion_tokens", 0)),
            latency_ms=(time.perf_counter() - t0) * 1000,
        )


class OpenAIChat:
    provider = "openai"

    def __init__(self, api_key: str, model: str = "gpt-4.1-mini") -> None:
        self.model = model
        self._key = api_key
        self._client = httpx.Client(timeout=60)

    def complete(self, prompt: str) -> Completion:
        t0 = time.perf_counter()
        resp = _post_with_retry(
            self._client,
            "https://api.openai.com/v1/chat/completions",
            json_body={
                "model": self.model,
                "messages": [{"role": "user", "content": prompt}],
                "temperature": 0,
                "response_format": {"type": "json_object"},
            },
            headers={"Authorization": f"Bearer {self._key}"},
        )
        data = resp.json()
        usage = data.get("usage", {})
        return Completion(
            str(data["choices"][0]["message"]["content"]),
            int(usage.get("prompt_tokens", 0)),
            int(usage.get("completion_tokens", 0)),
            (time.perf_counter() - t0) * 1000,
        )


def chat_model_from_env() -> ChatModel | None:
    if endpoint := os.environ.get("SKUMATCH_AOAI_ENDPOINT"):
        return AzureOpenAIChat(
            endpoint, os.environ.get("SKUMATCH_AOAI_JUDGE_DEPLOYMENT", "gpt-4.1-mini")
        )
    if key := os.environ.get("OPENAI_API_KEY"):
        return OpenAIChat(key, os.environ.get("JUDGE_MODEL", "gpt-4.1-mini"))
    return None


# --------------------------------------------------------------------------- tracing
class Tracer(Protocol):
    def log_judgement(
        self,
        prompt: PromptVersion,
        model: ChatModel,
        rendered: str,
        completion: Completion,
        verdict: JudgeVerdict,
        metadata: dict[str, Any],
    ) -> None: ...

    def flush(self) -> None: ...


class NullTracer:
    def log_judgement(self, *args: Any, **kwargs: Any) -> None:
        return None

    def flush(self) -> None:
        return None


class LangfuseTracer:
    """Langfuse via its public REST API (ingestion + prompt management).

    One trace per judgement with a ``generation`` (model, prompt version, tokens, latency) and a
    ``label_agreement`` score when the expected answer is known.
    """

    def __init__(
        self,
        public_key: str,
        secret_key: str,
        host: str = "https://cloud.langfuse.com",
        *,
        session_id: str | None = None,
        transport: httpx.BaseTransport | None = None,
        batch_size: int = 50,
    ) -> None:
        self._client = httpx.Client(
            base_url=host.rstrip("/"),
            auth=(public_key, secret_key),
            timeout=30,
            transport=transport,
        )
        self.session_id = session_id or f"judge-{uuid.uuid4().hex[:8]}"
        self._events: list[dict[str, Any]] = []
        self._batch_size = batch_size

    @classmethod
    def from_env(cls, session_id: str | None = None) -> LangfuseTracer | None:
        pk, sk = os.environ.get("LANGFUSE_PUBLIC_KEY"), os.environ.get("LANGFUSE_SECRET_KEY")
        if not (pk and sk):
            return None
        host = os.environ.get("LANGFUSE_HOST", "https://cloud.langfuse.com")
        return cls(pk, sk, host, session_id=session_id)

    def sync_prompts(self, prompts: dict[int, PromptVersion], production: int) -> dict[int, int]:
        """Create each local prompt version in Langfuse once; label the active one."""
        mapping: dict[int, int] = {}
        for local_version, p in sorted(prompts.items()):
            labels = ["production"] if local_version == production else []
            body = {
                "name": PROMPT_NAME,
                "type": "text",
                "prompt": p.template,
                "labels": labels,
                "config": {"repo_version": local_version, "sha": p.sha},
                "commitMessage": f"prompts/judge/v{local_version}.txt ({p.sha})",
            }
            current = self._client.get(
                f"/api/public/v2/prompts/{PROMPT_NAME}", params={"version": local_version}
            )
            if current.status_code == 200 and current.json().get("prompt") == p.template:
                mapping[local_version] = local_version
                continue
            created = self._client.post("/api/public/v2/prompts", json=body)
            created.raise_for_status()
            mapping[local_version] = int(created.json().get("version", local_version))
        return mapping

    def log_judgement(
        self,
        prompt: PromptVersion,
        model: ChatModel,
        rendered: str,
        completion: Completion,
        verdict: JudgeVerdict,
        metadata: dict[str, Any],
    ) -> None:
        now = datetime.now(UTC)
        trace_id = uuid.uuid4().hex
        start = datetime.fromtimestamp(now.timestamp() - completion.latency_ms / 1000, UTC)
        ts = now.isoformat().replace("+00:00", "Z")
        self._events += [
            {
                "id": uuid.uuid4().hex,
                "type": "trace-create",
                "timestamp": ts,
                "body": {
                    "id": trace_id,
                    "name": "sku-match-judgement",
                    "sessionId": self.session_id,
                    "input": {"line": metadata.get("line"), "candidate": metadata.get("candidate")},
                    "output": {"match": verdict.match, "confidence": verdict.confidence},
                    "metadata": metadata,
                    "tags": [f"prompt-v{prompt.version}", model.provider],
                },
            },
            {
                "id": uuid.uuid4().hex,
                "type": "generation-create",
                "timestamp": ts,
                "body": {
                    "id": uuid.uuid4().hex,
                    "traceId": trace_id,
                    "name": "judge",
                    "model": model.model,
                    "startTime": start.isoformat().replace("+00:00", "Z"),
                    "endTime": ts,
                    "input": rendered,
                    "output": completion.text,
                    "promptName": PROMPT_NAME,
                    "promptVersion": prompt.version,
                    "usageDetails": {
                        "input": completion.input_tokens,
                        "output": completion.output_tokens,
                    },
                    "metadata": {"prompt_sha": prompt.sha},
                },
            },
        ]
        if "expected" in metadata and metadata["expected"] is not None:
            self._events.append(
                {
                    "id": uuid.uuid4().hex,
                    "type": "score-create",
                    "timestamp": ts,
                    "body": {
                        "id": uuid.uuid4().hex,
                        "traceId": trace_id,
                        "name": "label_agreement",
                        "value": 1.0 if verdict.match == metadata["expected"] else 0.0,
                        "dataType": "NUMERIC",
                    },
                }
            )
        if len(self._events) >= self._batch_size:
            self.flush()

    def flush(self) -> None:
        while self._events:
            batch, self._events = self._events[:100], self._events[100:]
            resp = self._client.post("/api/public/ingestion", json={"batch": batch})
            if resp.status_code not in (200, 207):
                resp.raise_for_status()


# --------------------------------------------------------------------------- judge
@dataclass(frozen=True, slots=True)
class JudgeVerdict:
    match: bool
    confidence: float
    reason: str
    attributes: dict[str, str] = field(default_factory=dict)
    parsed: bool = True


def parse_verdict(text: str) -> JudgeVerdict:
    try:
        data: dict[str, Any] = json.loads(text.strip().strip("`").removeprefix("json"))
    except (json.JSONDecodeError, AttributeError):
        return JudgeVerdict(False, 0.0, "unparseable judge output", parsed=False)
    attrs: dict[str, str] = {
        k: str(data[k]) for k in ("brand", "product", "variant", "pack_size") if k in data
    }
    try:
        confidence = float(data.get("confidence", 0.0))
    except (TypeError, ValueError):
        confidence = 0.0
    return JudgeVerdict(
        match=bool(data.get("match", False)),
        confidence=max(0.0, min(confidence, 1.0)),
        reason=str(data.get("reason", ""))[:120],
        attributes=attrs,
    )


class LLMJudge:
    def __init__(
        self, model: ChatModel, prompt: PromptVersion, tracer: Tracer | None = None
    ) -> None:
        self.model = model
        self.prompt = prompt
        self.tracer: Tracer = tracer or NullTracer()
        self.input_tokens = 0
        self.output_tokens = 0
        self.latencies_ms: list[float] = []

    def judge(
        self,
        line: str,
        candidate: str,
        *,
        expected: bool | None = None,
        metadata: dict[str, Any] | None = None,
    ) -> JudgeVerdict:
        rendered = self.prompt.render(line, candidate)
        completion = self.model.complete(rendered)
        self.input_tokens += completion.input_tokens
        self.output_tokens += completion.output_tokens
        self.latencies_ms.append(completion.latency_ms)
        verdict = parse_verdict(completion.text)
        self.tracer.log_judgement(
            self.prompt,
            self.model,
            rendered,
            completion,
            verdict,
            {"line": line, "candidate": candidate, "expected": expected, **(metadata or {})},
        )
        return verdict


def describe_sku(sku: dict[str, Any]) -> str:
    return f"{sku['brand']} — {sku['name']} — {sku['quantity_raw']}"
