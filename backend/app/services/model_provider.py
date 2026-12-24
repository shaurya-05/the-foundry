"""
Model provider layer — Phase 1 of the agentic refactor.

Every model call in the app goes through this interface. Downstream code
does not know or care whether it's talking to Claude, GPT, Perplexity,
Gemini, or a self-hosted open model — the caller sees the same shape
(ModelProvider.complete(...) yielding ModelResponse chunks).

Why this exists:
    Today ai_router.py has four hand-written adapter functions
    (stream_strategic, stream_factual, stream_research, stream_document)
    each calling a different SDK. Swapping one for an open-model backend
    would require a rewrite in each caller. With this layer, swapping
    is a config change in MODEL_REGISTRY — same shape, different
    base_url + model.

Provider taxonomy:
    OpenAICompatibleProvider — handles anything on the OpenAI wire
        format: OpenAI itself, Perplexity, Gemini (via their
        OpenAI-compat endpoint), Together AI, Fireworks, and self-hosted
        vLLM. One class, N deployments.
    AnthropicProvider — Claude's SDK is not OpenAI-wire-compatible.

Interface (all providers implement this):
    async complete(messages, *, tools=None, stream=True, max_tokens,
                   timeout_s) -> AsyncIterator[ModelResponse]
        - Streams deltas as ModelResponse(content=<piece>).
        - Terminal yield has is_final=True and populated latency_ms
          (and tokens_in/out where the provider reports them).
        - On error, terminal yield has error=<str> and no content.

    async health_check() -> bool
        - Fast credential check. Does not hit the network in v1;
          admin dashboard in Phase 2 will add optional network probe.

Phase 3: tool-calling is now wired for OpenAICompatibleProvider (used by
the RESEARCH tier's real web-search loop, see ai_router.py). Only the
non-streaming path populates ModelResponse.tool_calls -- the tool-calling
orchestration always uses stream=False for the "decide whether to call a
tool" turn, then a separate normal (optionally streaming) call for the
final synthesized answer, so streaming tool-call delta accumulation was
never needed.
"""
from __future__ import annotations

import asyncio
import os
import time
from abc import ABC, abstractmethod
from dataclasses import dataclass, field
from typing import Any, AsyncIterator, Optional
from urllib.parse import urlparse

import structlog
from anthropic import AsyncAnthropic
from openai import AsyncOpenAI

log = structlog.get_logger()


# ─── Outbound allowlist ──────────────────────────────────────────────────────
# Before any provider call fires, we check the target base_url's host
# against this allowlist. Cheap now; becomes critical once the Phase 3
# agent loop is making autonomous model calls without a human triggering
# each one.
#
# Set MODEL_PROVIDER_ALLOWLIST env to override (comma-separated). Default
# covers every host currently referenced by MODEL_REGISTRY plus the
# implicit "no base_url" cases (Anthropic SDK, plain OpenAI).

_DEFAULT_ALLOWLIST = (
    "api.anthropic.com",
    "api.openai.com",
    "api.perplexity.ai",
    "generativelanguage.googleapis.com",
    "api.together.xyz",
    "api.fireworks.ai",
    # Local Ollama for dev — Stage 1 of the local-model migration.
    # Localhost hosts are safe to allow because they're only reachable
    # from inside the backend process anyway.
    "localhost",
    "127.0.0.1",
    "::1",
)


def _allowlist() -> tuple[str, ...]:
    env = os.getenv("MODEL_PROVIDER_ALLOWLIST", "").strip()
    if not env:
        return _DEFAULT_ALLOWLIST
    return tuple(h.strip() for h in env.split(",") if h.strip())


def _host_of(url: Optional[str]) -> Optional[str]:
    if not url:
        return None
    try:
        return urlparse(url).hostname
    except Exception:
        return None


def _check_allowlisted(base_url: Optional[str], provider_name: str, model: str) -> Optional[str]:
    """Returns None if allowed; error string if not."""
    if base_url is None:
        # SDKs that connect to their own default endpoint (Anthropic, plain
        # OpenAI) — those defaults are api.anthropic.com and api.openai.com
        # respectively, both allowlisted by default.
        return None
    host = _host_of(base_url)
    if not host:
        return f"unparseable base_url: {base_url!r}"
    allowed = _allowlist()
    # Match exact host or any suffix (so `*.googleapis.com` covers
    # `generativelanguage.googleapis.com`, etc.)
    if any(host == a or host.endswith("." + a) for a in allowed):
        return None
    log.warning(
        "provider_call_blocked_by_allowlist",
        host=host, provider=provider_name, model=model,
    )
    return f"host {host!r} not in MODEL_PROVIDER_ALLOWLIST"


# ─── Model-specific quirks ───────────────────────────────────────────────────
# Some model IDs need special parameter handling. Centralized here so
# call sites don't need to remember which knob applies to which model.
#
# Keys are model-id prefixes (matched with startswith); values are dicts:
#   use_max_completion_tokens: bool  (OpenAI o1/o3 family requires this
#     instead of max_tokens)
#   no_temperature: bool             (some reasoning models reject
#     temperature)
#   no_streaming: bool               (rare; forces stream=False even if
#     caller asked for streaming)

_MODEL_QUIRKS: dict[str, dict[str, bool]] = {
    # OpenAI reasoning models — different token param, no temperature
    "o1":  {"use_max_completion_tokens": True, "no_temperature": True},
    "o3":  {"use_max_completion_tokens": True, "no_temperature": True},
    "o4":  {"use_max_completion_tokens": True, "no_temperature": True},
    # Perplexity sonar doesn't respect temperature the same way; harmless
    # to skip
    "sonar": {"no_temperature": True},
}


def _quirks_for(model: str) -> dict[str, bool]:
    out: dict[str, bool] = {}
    for prefix, q in _MODEL_QUIRKS.items():
        if model.startswith(prefix):
            out.update(q)
    return out


# ─── Response shape ──────────────────────────────────────────────────────────


@dataclass
class ModelResponse:
    """
    One yielded chunk from a provider. Streamed responses yield many of
    these; the final one has is_final=True and populated metadata.
    """
    content: str = ""
    model_used: str = ""
    provider: str = ""
    is_final: bool = False
    tokens_in: Optional[int] = None
    tokens_out: Optional[int] = None
    latency_ms: Optional[float] = None
    tool_calls: Optional[list[dict[str, Any]]] = None
    error: Optional[str] = None


# ─── Provider ABC ────────────────────────────────────────────────────────────


class ModelProvider(ABC):
    """
    Abstract provider. Concrete implementations must fill:
        - provider_name  (e.g. "anthropic", "openai", "perplexity")
        - model          (the specific model id passed on the wire)
        - complete(...)  the streaming call
        - health_check() a fast readiness probe
    """

    provider_name: str = ""
    model: str = ""

    @abstractmethod
    async def complete(
        self,
        messages: list[dict[str, str]],
        *,
        tools: Optional[list[dict[str, Any]]] = None,
        stream: bool = True,
        max_tokens: int = 1200,
        timeout_s: float = 30.0,
    ) -> AsyncIterator[ModelResponse]:
        ...

    @abstractmethod
    async def health_check(self) -> bool:
        ...


# ─── OpenAI-wire-compatible provider ─────────────────────────────────────────


class OpenAICompatibleProvider(ModelProvider):
    """
    Speaks OpenAI Chat Completions wire format. Works with:
        - OpenAI itself             (base_url=None)
        - Perplexity                (base_url=https://api.perplexity.ai)
        - Gemini via OpenAI compat  (base_url=…/generativelanguage.googleapis.com/v1beta/openai/)
        - Together AI               (base_url=https://api.together.xyz/v1)
        - Fireworks                 (base_url=https://api.fireworks.ai/inference/v1)
        - Self-hosted vLLM          (base_url=http://host:port/v1)
    """

    def __init__(
        self,
        *,
        api_key_env: str,
        model: str,
        provider_name: str,
        base_url: Optional[str] = None,
    ):
        self._api_key_env = api_key_env
        self.model = model
        self.provider_name = provider_name
        self._base_url = base_url
        self._client: Optional[AsyncOpenAI] = None

    def _client_or_none(self) -> Optional[AsyncOpenAI]:
        if self._client is not None:
            return self._client
        api_key = os.getenv(self._api_key_env)
        if not api_key:
            return None
        # base_url can also be resolved at call time for slots whose
        # config isn't finalized (e.g. the OSS classifier).
        base_url = self._base_url or None
        self._client = AsyncOpenAI(api_key=api_key, base_url=base_url, timeout=30.0)
        return self._client

    def is_configured(self) -> bool:
        return bool(os.getenv(self._api_key_env))

    async def complete(
        self,
        messages: list[dict[str, str]],
        *,
        tools: Optional[list[dict[str, Any]]] = None,
        stream: bool = True,
        max_tokens: int = 1200,
        timeout_s: float = 30.0,
    ) -> AsyncIterator[ModelResponse]:
        start = time.time()

        # Allowlist guard — reject calls to non-allowlisted hosts before
        # opening a connection.
        blocked = _check_allowlisted(self._base_url, self.provider_name, self.model)
        if blocked:
            yield ModelResponse(
                model_used=self.model, provider=self.provider_name,
                is_final=True, error=blocked,
                latency_ms=(time.time() - start) * 1000,
            )
            return

        client = self._client_or_none()
        if client is None:
            yield ModelResponse(
                model_used=self.model, provider=self.provider_name,
                is_final=True, error=f"{self._api_key_env} not set",
                latency_ms=(time.time() - start) * 1000,
            )
            return

        # Apply per-model quirks. Anything not in the quirks table
        # passes through with the standard OpenAI wire params.
        quirks = _quirks_for(self.model)
        token_kw = "max_completion_tokens" if quirks.get("use_max_completion_tokens") else "max_tokens"
        if quirks.get("no_streaming"):
            stream = False
        request_kwargs: dict[str, Any] = {
            "model": self.model,
            token_kw: max_tokens,
            "messages": messages,
            "timeout": timeout_s,
        }
        if tools:
            request_kwargs["tools"] = tools

        try:
            if stream:
                response = await client.chat.completions.create(
                    stream=True,
                    **request_kwargs,
                )
                async for chunk in response:
                    if not chunk.choices:
                        continue
                    delta = chunk.choices[0].delta.content
                    if delta:
                        yield ModelResponse(
                            content=delta,
                            model_used=self.model,
                            provider=self.provider_name,
                        )
                yield ModelResponse(
                    model_used=self.model,
                    provider=self.provider_name,
                    is_final=True,
                    latency_ms=(time.time() - start) * 1000,
                )
            else:
                response = await client.chat.completions.create(
                    stream=False,
                    **request_kwargs,
                )
                message = response.choices[0].message
                text = message.content or ""
                raw_tool_calls = getattr(message, "tool_calls", None)
                parsed_tool_calls = [
                    {
                        "id": tc.id,
                        "name": tc.function.name,
                        "arguments": tc.function.arguments,
                    }
                    for tc in raw_tool_calls
                ] if raw_tool_calls else None
                usage = getattr(response, "usage", None)
                yield ModelResponse(
                    content=text,
                    model_used=self.model,
                    provider=self.provider_name,
                    is_final=True,
                    tokens_in=getattr(usage, "prompt_tokens", None) if usage else None,
                    tokens_out=getattr(usage, "completion_tokens", None) if usage else None,
                    latency_ms=(time.time() - start) * 1000,
                    tool_calls=parsed_tool_calls,
                )
        except asyncio.TimeoutError:
            yield ModelResponse(
                model_used=self.model, provider=self.provider_name,
                is_final=True, error="timeout",
                latency_ms=(time.time() - start) * 1000,
            )
        except Exception as e:
            log.warning(
                "provider_error",
                provider=self.provider_name, model=self.model, error=str(e)[:200],
            )
            yield ModelResponse(
                model_used=self.model, provider=self.provider_name,
                is_final=True, error=f"{type(e).__name__}: {str(e)[:200]}",
                latency_ms=(time.time() - start) * 1000,
            )

    async def health_check(self) -> bool:
        # Credential-only check for now; a real network probe is added
        # by the admin health endpoint in Phase 2.
        return self.is_configured() and bool(self.model)


# ─── Anthropic provider ──────────────────────────────────────────────────────


class AnthropicProvider(ModelProvider):
    """
    Claude via the native Anthropic SDK. Not OpenAI-wire-compatible
    (system prompt is a separate field, tool-call schema differs), so
    it gets its own class. Same ModelResponse output as everyone else.
    """

    def __init__(self, *, model: str, provider_name: str = "anthropic"):
        self.model = model
        self.provider_name = provider_name
        self._client: Optional[AsyncAnthropic] = None

    def _client_or_none(self) -> Optional[AsyncAnthropic]:
        if self._client is not None:
            return self._client
        api_key = os.getenv("ANTHROPIC_API_KEY")
        if not api_key:
            return None
        self._client = AsyncAnthropic(api_key=api_key, timeout=30.0)
        return self._client

    def is_configured(self) -> bool:
        return bool(os.getenv("ANTHROPIC_API_KEY"))

    @staticmethod
    def _split_system(messages: list[dict[str, str]]) -> tuple[str, list[dict[str, str]]]:
        """Anthropic takes `system` separately; extract it from messages."""
        system_parts: list[str] = []
        user_msgs: list[dict[str, str]] = []
        for m in messages:
            if m.get("role") == "system":
                system_parts.append(m.get("content", ""))
            else:
                user_msgs.append(m)
        return "\n\n".join(p for p in system_parts if p), user_msgs

    async def complete(
        self,
        messages: list[dict[str, str]],
        *,
        tools: Optional[list[dict[str, Any]]] = None,
        stream: bool = True,
        max_tokens: int = 1200,
        timeout_s: float = 30.0,
    ) -> AsyncIterator[ModelResponse]:
        start = time.time()

        # Allowlist guard — Anthropic SDK defaults to api.anthropic.com,
        # which _check_allowlisted treats as allowed via base_url=None.
        blocked = _check_allowlisted(None, self.provider_name, self.model)
        if blocked:
            yield ModelResponse(
                model_used=self.model, provider=self.provider_name,
                is_final=True, error=blocked,
                latency_ms=(time.time() - start) * 1000,
            )
            return

        client = self._client_or_none()
        if client is None:
            yield ModelResponse(
                model_used=self.model, provider=self.provider_name,
                is_final=True, error="ANTHROPIC_API_KEY not set",
                latency_ms=(time.time() - start) * 1000,
            )
            return

        system, user_msgs = self._split_system(messages)

        try:
            if stream:
                async with client.messages.stream(
                    model=self.model,
                    max_tokens=max_tokens,
                    system=system,
                    messages=user_msgs,
                ) as stream_ctx:
                    async for text in stream_ctx.text_stream:
                        if text:
                            yield ModelResponse(
                                content=text,
                                model_used=self.model,
                                provider=self.provider_name,
                            )
                yield ModelResponse(
                    model_used=self.model,
                    provider=self.provider_name,
                    is_final=True,
                    latency_ms=(time.time() - start) * 1000,
                )
            else:
                response = await client.messages.create(
                    model=self.model,
                    max_tokens=max_tokens,
                    system=system,
                    messages=user_msgs,
                )
                text = response.content[0].text if response.content else ""
                usage = getattr(response, "usage", None)
                yield ModelResponse(
                    content=text,
                    model_used=self.model,
                    provider=self.provider_name,
                    is_final=True,
                    tokens_in=getattr(usage, "input_tokens", None) if usage else None,
                    tokens_out=getattr(usage, "output_tokens", None) if usage else None,
                    latency_ms=(time.time() - start) * 1000,
                )
        except asyncio.TimeoutError:
            yield ModelResponse(
                model_used=self.model, provider=self.provider_name,
                is_final=True, error="timeout",
                latency_ms=(time.time() - start) * 1000,
            )
        except Exception as e:
            log.warning(
                "provider_error",
                provider=self.provider_name, model=self.model, error=str(e)[:200],
            )
            yield ModelResponse(
                model_used=self.model, provider=self.provider_name,
                is_final=True, error=f"{type(e).__name__}: {str(e)[:200]}",
                latency_ms=(time.time() - start) * 1000,
            )

    async def health_check(self) -> bool:
        return self.is_configured() and bool(self.model)


# ─── Registry ────────────────────────────────────────────────────────────────
# Config, not code. Swap a provider by swapping the value; downstream
# callers see no change.
#
# CLASSIFIER_OSS is a placeholder slot for Phase 4 (open-model track).
# Set OSS_CLASSIFIER_BASE_URL / OSS_CLASSIFIER_API_KEY / OSS_CLASSIFIER_MODEL
# when the fine-tuned open model is provisioned. Until then it stays
# unconfigured; is_configured() returns False so the A/B mechanism in
# Phase 4 won't route to it.

# ─── Fallback registry (used until load_registry_from_db populates) ─────────
# Kept in code so the app boots and serves requests even before migration
# 014 has been applied, and so tests can run offline. Once the DB is
# populated and loaded, these values are overridden.

_FALLBACK_REGISTRY: dict[str, ModelProvider] = {
    "STRATEGIC": AnthropicProvider(model="claude-sonnet-4-6"),
    "FACTUAL": OpenAICompatibleProvider(
        api_key_env="OPENAI_API_KEY",
        model="gpt-4o-mini",
        provider_name="openai",
    ),
    "RESEARCH": OpenAICompatibleProvider(
        api_key_env="PERPLEXITY_API_KEY",
        model="sonar",
        provider_name="perplexity",
        base_url="https://api.perplexity.ai",
    ),
    "DOCUMENT": OpenAICompatibleProvider(
        api_key_env="GEMINI_API_KEY",
        model="gemini-1.5-flash",
        provider_name="gemini",
        base_url="https://generativelanguage.googleapis.com/v1beta/openai/",
    ),
    "CLASSIFIER": AnthropicProvider(model="claude-haiku-4-5-20251001"),
    "CLASSIFIER_OSS": OpenAICompatibleProvider(
        api_key_env="OSS_CLASSIFIER_API_KEY",
        model=os.getenv("OSS_CLASSIFIER_MODEL", "unset-oss-model"),
        provider_name="oss",
        base_url=os.getenv("OSS_CLASSIFIER_BASE_URL"),
    ),
}

# ─── Local Ollama override (Stage 1 of local-model migration) ────────────────
# When USE_LOCAL_CLASSIFIER=1, the CLASSIFIER slot in the fallback registry
# is swapped to an OpenAICompatibleProvider pointed at Ollama. This is
# strictly a dev-time override — the Railway `model_registry` table is not
# touched by this flag, and load_registry_from_db (when it succeeds) will
# still overwrite the fallback with DB values.
#
# Env knobs:
#     USE_LOCAL_CLASSIFIER    "1" to activate the swap (default off)
#     OLLAMA_BASE_URL         defaults to http://localhost:11434/v1
#     OLLAMA_API_KEY          defaults to "ollama-local" (Ollama ignores it)
#     OLLAMA_CLASSIFIER_MODEL defaults to qwen2.5:3b-instruct

if os.getenv("USE_LOCAL_CLASSIFIER") == "1":
    _ollama_base = os.getenv("OLLAMA_BASE_URL", "http://localhost:11434/v1")
    _ollama_model = os.getenv("OLLAMA_CLASSIFIER_MODEL", "qwen2.5:3b-instruct")
    os.environ.setdefault("OLLAMA_API_KEY", "ollama-local")
    _FALLBACK_REGISTRY["CLASSIFIER"] = OpenAICompatibleProvider(
        api_key_env="OLLAMA_API_KEY",
        model=_ollama_model,
        provider_name="ollama",
        base_url=_ollama_base,
    )
    log.info(
        "local_classifier_enabled",
        base_url=_ollama_base, model=_ollama_model,
    )

# ─── Local Ollama override (Stage 9 of local-model migration) ────────────────
# Same pattern as USE_LOCAL_CLASSIFIER above, for the FACTUAL tier.
# qwen2.5:7b-instruct chosen over llama3.1:8b via a real benchmark
# (scripts/benchmark_factual_candidates.py) — both scored 5/5 on
# correctness, qwen won decisively on latency (677ms vs 2250ms avg).
#
# Env knobs:
#     USE_LOCAL_FACTUAL    "1" to activate the swap (default off)
#     OLLAMA_BASE_URL      defaults to http://localhost:11434/v1 (shared)
#     OLLAMA_API_KEY       defaults to "ollama-local" (shared)
#     OLLAMA_FACTUAL_MODEL defaults to qwen2.5:7b-instruct

if os.getenv("USE_LOCAL_FACTUAL") == "1":
    _ollama_base = os.getenv("OLLAMA_BASE_URL", "http://localhost:11434/v1")
    _ollama_model = os.getenv("H3RO_PLANNER_MODEL") or os.getenv("OLLAMA_FACTUAL_MODEL", "qwen2.5:7b-instruct")
    os.environ.setdefault("OLLAMA_API_KEY", "ollama-local")
    _FALLBACK_REGISTRY["FACTUAL"] = OpenAICompatibleProvider(
        api_key_env="OLLAMA_API_KEY",
        model=_ollama_model,
        provider_name="ollama",
        base_url=_ollama_base,
    )
    log.info(
        "local_factual_enabled",
        base_url=_ollama_base, model=_ollama_model,
    )

# ─── Local Ollama override (Stage 10 of local-model migration) ───────────────
# Same pattern as USE_LOCAL_CLASSIFIER/USE_LOCAL_FACTUAL above, for the
# STRATEGIC tier (hardest-reasoning: multi-step reasoning, business-model
# critique, ambiguous judgment calls).
#
# qwen2.5:14b-instruct, not deepseek-r1:8b, despite both tying at 4.25/5 on
# correctness in the first pass (scripts/benchmark_strategic_candidates.py).
# deepseek-r1:8b looked like the safer pick on paper (5.5GB vs ~9GB, so a
# smaller worst-case VRAM footprint alongside CLASSIFIER+FACTUAL) but it
# proved genuinely unreliable on this hardware/Ollama build (0.32.5):
# degenerate "@@@@@@" output on one run, then a full hang (GPU pinned at
# 100%, zero tokens back within 30s) on a later run with it as the ONLY
# loaded model — i.e. not a VRAM-contention symptom, an intrinsic fault.
# qwen2.5:14b-instruct never failed once run in isolation; its only
# observed crash was during the earlier mixed-residency test (both models
# loaded at once), which is a coexistence problem, not an intrinsic one —
# and coexistence is mitigated below by capping Ollama to one resident
# model. An intrinsically-flaky small model is worse than a heavy-but-
# reliable one: the latter's risk can be managed operationally, the
# former's can't.
#
# Mitigation for the ~9GB footprint: this host's Ollama is run with
# OLLAMA_MAX_LOADED_MODELS=2 (set as a user env var + at process launch;
# raised from 1 after measuring the real cost -- see
# scripts/measure_tier_switch_latency.py). At =1, CLASSIFIER pays a full
# swap on EVERY request regardless of destination tier, because it always
# evicts whatever answered last and gets evicted right back -- there's no
# such thing as a free repeat. At =2, CLASSIFIER effectively never gets
# evicted (it's touched on every request, so it's never Ollama's LRU
# victim), which cut FACTUAL-tier latency from ~6.5-7s flat to ~0.9s on
# back-to-back same-tier calls (worst-case alternating traffic still
# averaged 3.8s, down from 6.5s). STRATEGIC got ~1-2s *slower* on average
# (extra overhead managing 2 resident slots instead of 1) since it's
# always the one competing for the 2nd slot against CLASSIFIER+FACTUAL --
# an acceptable trade since STRATEGIC's baseline latency (~10-12s) is
# already the tier where users expect deliberation, unlike FACTUAL's
# quick-lookup use case. Verified stable (0 crashes, 0 GPU corruption)
# across a 25-request run that repeatedly hits the CLASSIFIER+STRATEGIC
# coexistence point (~2.16GB + ~9GB ≈ 11.16GB, close to this card's
# 12.28GB ceiling).
#
# Env knobs:
#     USE_LOCAL_STRATEGIC    "1" to activate the swap (default off)
#     OLLAMA_BASE_URL        defaults to http://localhost:11434/v1 (shared)
#     OLLAMA_API_KEY         defaults to "ollama-local" (shared)
#     OLLAMA_STRATEGIC_MODEL defaults to qwen2.5:14b-instruct

if os.getenv("USE_LOCAL_STRATEGIC") == "1":
    _ollama_base = os.getenv("OLLAMA_BASE_URL", "http://localhost:11434/v1")
    _ollama_model = os.getenv("OLLAMA_STRATEGIC_MODEL", "qwen2.5:14b-instruct")
    os.environ.setdefault("OLLAMA_API_KEY", "ollama-local")
    _FALLBACK_REGISTRY["STRATEGIC"] = OpenAICompatibleProvider(
        api_key_env="OLLAMA_API_KEY",
        model=_ollama_model,
        provider_name="ollama",
        base_url=_ollama_base,
    )
    log.info(
        "local_strategic_enabled",
        base_url=_ollama_base, model=_ollama_model,
    )

# ─── Local Ollama override (Stage 11 of local-model migration) ───────────────
# RESEARCH and DOCUMENT, unlike the previous four tiers, are not a plain
# "swap the model" migration -- neither tier's actual VALUE (live web
# access for RESEARCH, huge context window for DOCUMENT) exists in a
# local model by default. Real capability comes from tool-calling +
# scripts/services/web_search.py (Tavily) for RESEARCH, and pgvector
# retrieval over knowledge_items for DOCUMENT -- both orchestrated in
# ai_router.py, not here. This block only wires which LOCAL model does
# the tool-decision/synthesis work; it defaults to STRATEGIC's already-
# pulled qwen2.5:14b-instruct rather than adding a new model to the
# Ollama rotation (more distinct models = more OLLAMA_MAX_LOADED_MODELS=2
# contention). If TAVILY_API_KEY/VOYAGE_API_KEY are unset, the
# tool-calling/retrieval paths degrade gracefully to the existing
# _UNCONFIGURED_TIER_CAVEATS behavior -- is_configured() being True here
# does NOT by itself guarantee real capability, only that a local model
# is available to attempt it.
#
# Env knobs:
#     USE_LOCAL_RESEARCH     "1" to activate the swap (default off)
#     USE_LOCAL_DOCUMENT     "1" to activate the swap (default off)
#     OLLAMA_BASE_URL        defaults to http://localhost:11434/v1 (shared)
#     OLLAMA_API_KEY         defaults to "ollama-local" (shared)
#     OLLAMA_RESEARCH_MODEL  defaults to qwen2.5:14b-instruct
#     OLLAMA_DOCUMENT_MODEL  defaults to qwen2.5:14b-instruct

if os.getenv("USE_LOCAL_RESEARCH") == "1":
    _ollama_base = os.getenv("OLLAMA_BASE_URL", "http://localhost:11434/v1")
    _ollama_model = os.getenv("OLLAMA_RESEARCH_MODEL", "qwen2.5:14b-instruct")
    os.environ.setdefault("OLLAMA_API_KEY", "ollama-local")
    _FALLBACK_REGISTRY["RESEARCH"] = OpenAICompatibleProvider(
        api_key_env="OLLAMA_API_KEY",
        model=_ollama_model,
        provider_name="ollama",
        base_url=_ollama_base,
    )
    log.info(
        "local_research_enabled",
        base_url=_ollama_base, model=_ollama_model,
    )

if os.getenv("USE_LOCAL_DOCUMENT") == "1":
    _ollama_base = os.getenv("OLLAMA_BASE_URL", "http://localhost:11434/v1")
    _ollama_model = os.getenv("OLLAMA_DOCUMENT_MODEL", "qwen2.5:14b-instruct")
    os.environ.setdefault("OLLAMA_API_KEY", "ollama-local")
    _FALLBACK_REGISTRY["DOCUMENT"] = OpenAICompatibleProvider(
        api_key_env="OLLAMA_API_KEY",
        model=_ollama_model,
        provider_name="ollama",
        base_url=_ollama_base,
    )
    log.info(
        "local_document_enabled",
        base_url=_ollama_base, model=_ollama_model,
    )

# ─── Cloud BYOK override (desktop Phase 4) ───────────────────────────────────
# Bring-your-own-key path for machines that can't run local Ollama models.
# Fully inert unless CLOUD_BYOK_PROVIDER is explicitly set (found3ry.com
# leaves it unset — zero behavior change). Desktop mutually excludes this
# from USE_LOCAL_*=1 by writing USE_LOCAL_*=0 when the user picks cloud.
#
# Only "anthropic" is wired today. The tier→model map is structured so a
# second provider can be added later without redesigning this block.
# AnthropicProvider reads ANTHROPIC_API_KEY directly (no api_key_env param).

_CLOUD_BYOK_TIER_MODELS: dict[str, dict[str, str]] = {
    "anthropic": {
        # Haiku: cheap/fast for routing + quick facts (one key that works
        # everywhere; not per-tier optimality).
        "CLASSIFIER": "claude-haiku-4-5-20251001",
        "FACTUAL": "claude-haiku-4-5-20251001",
        # Sonnet: reasoning / synthesis for the heavy tiers.
        "STRATEGIC": "claude-sonnet-4-6",
        "RESEARCH": "claude-sonnet-4-6",
        "DOCUMENT": "claude-sonnet-4-6",
    },
}


def _apply_cloud_byok_override(registry: dict) -> bool:
    """Overwrite CLASSIFIER/FACTUAL/STRATEGIC/RESEARCH/DOCUMENT for BYOK.

    Returns True if an override was applied. No-op when CLOUD_BYOK_PROVIDER
    is unset/empty — production default.
    """
    provider = (os.getenv("CLOUD_BYOK_PROVIDER") or "").strip().lower()
    if not provider:
        return False
    tier_map = _CLOUD_BYOK_TIER_MODELS.get(provider)
    if not tier_map:
        log.warning("cloud_byok_unknown_provider", provider=provider)
        return False
    if provider == "anthropic":
        if not os.getenv("ANTHROPIC_API_KEY"):
            log.warning("cloud_byok_missing_anthropic_key")
            return False
        for tier, model in tier_map.items():
            registry[tier] = AnthropicProvider(model=model)
        log.info(
            "cloud_byok_enabled",
            provider=provider,
            tiers=sorted(tier_map.keys()),
            models=tier_map,
        )
        return True
    return False


_apply_cloud_byok_override(_FALLBACK_REGISTRY)

# Live registry — starts as the fallback, replaced in-place when
# load_registry_from_db() succeeds. Callers reference MODEL_REGISTRY[label]
# and always get the current value.
MODEL_REGISTRY: dict[str, ModelProvider] = dict(_FALLBACK_REGISTRY)

# Cached raw registry rows (for admin dashboard + measured_fitness writes).
_registry_rows: list[dict[str, Any]] = []
_registry_last_loaded: Optional[float] = None
_registry_lock = asyncio.Lock()


def _provider_from_row(row: dict[str, Any]) -> Optional[ModelProvider]:
    """Instantiate the correct ModelProvider subclass from a DB row."""
    try:
        cls = row.get("provider_class")
        model = row.get("model_name")
        api_key_env = row.get("api_key_env_var")
        base_url = row.get("base_url") or None
        provider_name = row.get("provider_name") or "unknown"
        if not model or not api_key_env:
            return None
        if cls == "anthropic":
            return AnthropicProvider(model=model, provider_name=provider_name)
        if cls == "openai_compatible":
            return OpenAICompatibleProvider(
                api_key_env=api_key_env,
                model=model,
                provider_name=provider_name,
                base_url=base_url,
            )
        log.warning("registry_unknown_provider_class", provider_class=cls, label=row.get("label"))
        return None
    except Exception as e:
        log.warning("registry_row_instantiation_failed", error=str(e)[:200], row=row)
        return None


async def load_registry_from_db() -> dict[str, ModelProvider]:
    """
    Load active rows from model_registry and rebuild MODEL_REGISTRY.

    Called on startup and on manual refresh. Silently falls back to the
    hard-coded _FALLBACK_REGISTRY if the DB table doesn't exist yet
    (migration 014 not applied) or if any error occurs — so the app is
    always callable even in a partial-deploy state.
    """
    global MODEL_REGISTRY, _registry_rows, _registry_last_loaded
    try:
        # Local import to avoid a circular dep at module load (postgres
        # depends on env, which loads before this module in dev).
        from app.db.postgres import get_pool
        pool = await get_pool()
        async with pool.acquire() as conn:
            rows = await conn.fetch(
                """
                SELECT label, provider_name, provider_class, base_url, api_key_env_var,
                       model_name, capability_tags, priority, is_active,
                       measured_fitness, notes
                FROM model_registry
                WHERE is_active
                ORDER BY label, priority DESC
                """
            )
    except Exception as e:
        # Table missing, DB unavailable, etc. — keep the fallback registry.
        async with _registry_lock:
            if not _registry_rows:
                _registry_rows = []
        log.info(
            "model_registry_using_fallback",
            reason=f"{type(e).__name__}: {str(e)[:120]}",
        )
        return MODEL_REGISTRY

    new_registry: dict[str, ModelProvider] = {}
    raw_rows: list[dict[str, Any]] = []
    for r in rows:
        row = dict(r)
        raw_rows.append(row)
        # Prefer higher priority within a label; the unique-active index
        # already ensures only one active row per label, but ordering is
        # cheap insurance.
        if row["label"] in new_registry:
            continue
        provider = _provider_from_row(row)
        if provider is not None:
            new_registry[row["label"]] = provider

    if not new_registry:
        log.warning("model_registry_empty_after_load; keeping fallback")
        return MODEL_REGISTRY

    async with _registry_lock:
        MODEL_REGISTRY.clear()
        MODEL_REGISTRY.update(new_registry)
        # Re-apply local Ollama override (Stage 1 flag) AFTER the DB load,
        # so a Railway-hosted classifier row can't quietly overwrite the
        # dev-time swap. When USE_LOCAL_CLASSIFIER is unset this is a no-op.
        if os.getenv("USE_LOCAL_CLASSIFIER") == "1" and "CLASSIFIER" in _FALLBACK_REGISTRY:
            override = _FALLBACK_REGISTRY["CLASSIFIER"]
            if isinstance(override, OpenAICompatibleProvider) and override.provider_name == "ollama":
                MODEL_REGISTRY["CLASSIFIER"] = override
                log.info(
                    "classifier_override_applied_post_load",
                    model=override.model, base_url=override._base_url,
                )
        if os.getenv("USE_LOCAL_FACTUAL") == "1" and "FACTUAL" in _FALLBACK_REGISTRY:
            override = _FALLBACK_REGISTRY["FACTUAL"]
            if isinstance(override, OpenAICompatibleProvider) and override.provider_name == "ollama":
                MODEL_REGISTRY["FACTUAL"] = override
                log.info(
                    "factual_override_applied_post_load",
                    model=override.model, base_url=override._base_url,
                )
        if os.getenv("USE_LOCAL_STRATEGIC") == "1" and "STRATEGIC" in _FALLBACK_REGISTRY:
            override = _FALLBACK_REGISTRY["STRATEGIC"]
            if isinstance(override, OpenAICompatibleProvider) and override.provider_name == "ollama":
                MODEL_REGISTRY["STRATEGIC"] = override
                log.info(
                    "strategic_override_applied_post_load",
                    model=override.model, base_url=override._base_url,
                )
        if os.getenv("USE_LOCAL_RESEARCH") == "1" and "RESEARCH" in _FALLBACK_REGISTRY:
            override = _FALLBACK_REGISTRY["RESEARCH"]
            if isinstance(override, OpenAICompatibleProvider) and override.provider_name == "ollama":
                MODEL_REGISTRY["RESEARCH"] = override
                log.info(
                    "research_override_applied_post_load",
                    model=override.model, base_url=override._base_url,
                )
        if os.getenv("USE_LOCAL_DOCUMENT") == "1" and "DOCUMENT" in _FALLBACK_REGISTRY:
            override = _FALLBACK_REGISTRY["DOCUMENT"]
            if isinstance(override, OpenAICompatibleProvider) and override.provider_name == "ollama":
                MODEL_REGISTRY["DOCUMENT"] = override
                log.info(
                    "document_override_applied_post_load",
                    model=override.model, base_url=override._base_url,
                )
        # Re-apply cloud BYOK AFTER DB load + local Ollama reapply, so neither
        # a Railway registry row nor a stale local override can undo it.
        # No-op when CLOUD_BYOK_PROVIDER is unset (production).
        if _apply_cloud_byok_override(MODEL_REGISTRY):
            log.info("cloud_byok_override_applied_post_load")
        _registry_rows = raw_rows
        _registry_last_loaded = time.time()

    log.info(
        "model_registry_loaded",
        rows=len(raw_rows), labels=sorted(new_registry.keys()),
    )
    return MODEL_REGISTRY


async def registry_rows() -> list[dict[str, Any]]:
    """Snapshot of the raw registry rows (for admin dashboard)."""
    if not _registry_rows:
        await load_registry_from_db()
    return list(_registry_rows)


async def registry_last_loaded_iso() -> Optional[str]:
    if _registry_last_loaded is None:
        return None
    import datetime as _dt
    return _dt.datetime.fromtimestamp(_registry_last_loaded, tz=_dt.timezone.utc).isoformat()


# ─── measured_fitness (P1.5.e) ───────────────────────────────────────────────
#
# Compute rolling-window aggregates from model_usage_log and write them
# back to model_registry.measured_fitness (JSONB). Routing decisions can
# reference this via load_registry_from_db() — vendor benchmarks stay
# out of the decision loop.
#
# Metrics per model_name (aggregated across query_types):
#     calls_7d        — call count in the last 7 days
#     avg_latency_ms  — mean per-call latency
#     p95_latency_ms  — 95th percentile latency
#     avg_cost_usd    — mean cost per call
#     avg_tps         — mean tokens/sec (throughput proxy)
#     efficiency      — mean tokens per USD
#     last_seen       — timestamp of most recent call
# Plus a nested per-query-type breakdown.

async def refresh_measured_fitness(window_days: int = 7) -> dict[str, Any]:
    """
    Recompute measured_fitness for every model_name that has activity in
    the last `window_days`, and write it to the model_registry row that
    matches (label happens to be the query_type in current usage, but we
    match by model_name — the label→model mapping is what the registry
    owns).

    Returns a summary of what was updated.
    """
    from app.db.postgres import get_pool
    import json as _json

    updates: dict[str, dict[str, Any]] = {}

    try:
        pool = await get_pool()
        async with pool.acquire() as conn:
            rows = await conn.fetch(
                """
                SELECT
                    model,
                    query_type,
                    COUNT(*)                                        AS calls,
                    AVG(latency_ms)                                 AS avg_latency_ms,
                    percentile_disc(0.95) WITHIN GROUP (ORDER BY latency_ms) AS p95_latency_ms,
                    AVG(cost_usd)                                   AS avg_cost_usd,
                    AVG(tokens_per_second)                          AS avg_tps,
                    AVG(efficiency_score)                           AS avg_efficiency,
                    MAX(created_at)                                 AS last_seen
                FROM model_usage_log
                WHERE created_at > NOW() - ($1 || ' days')::interval
                GROUP BY model, query_type
                """,
                str(window_days),
            )

            # Aggregate rows grouped by model_name (union across query_types)
            per_model: dict[str, dict[str, Any]] = {}
            for r in rows:
                m = r["model"]
                per_type = per_model.setdefault(m, {
                    "window_days": window_days,
                    "calls_total": 0,
                    "by_query_type": {},
                    "avg_latency_ms": 0.0,
                    "p95_latency_ms": 0.0,
                    "avg_cost_usd": 0.0,
                    "avg_tps": 0.0,
                    "avg_efficiency": 0.0,
                    "last_seen": None,
                })
                per_type["calls_total"] += int(r["calls"])
                per_type["by_query_type"][r["query_type"]] = {
                    "calls": int(r["calls"]),
                    "avg_latency_ms": round(float(r["avg_latency_ms"] or 0), 1),
                    "p95_latency_ms": round(float(r["p95_latency_ms"] or 0), 1),
                    "avg_cost_usd": round(float(r["avg_cost_usd"] or 0), 6),
                    "avg_tps": round(float(r["avg_tps"] or 0), 1),
                    "avg_efficiency": round(float(r["avg_efficiency"] or 0), 0),
                }
                # Take last-seen and running max over per-type maxima
                if r["last_seen"] and (per_type["last_seen"] is None or r["last_seen"] > per_type["last_seen"]):
                    per_type["last_seen"] = r["last_seen"]

            # Compute unweighted means across query_types (simple; can be
            # weighted by call count in a follow-up if needed)
            for m, agg in per_model.items():
                by_qt = agg["by_query_type"]
                if not by_qt:
                    continue
                n = len(by_qt)
                agg["avg_latency_ms"] = round(sum(v["avg_latency_ms"] for v in by_qt.values()) / n, 1)
                agg["p95_latency_ms"] = round(max(v["p95_latency_ms"] for v in by_qt.values()), 1)
                agg["avg_cost_usd"] = round(sum(v["avg_cost_usd"] for v in by_qt.values()) / n, 6)
                agg["avg_tps"] = round(sum(v["avg_tps"] for v in by_qt.values()) / n, 1)
                agg["avg_efficiency"] = round(sum(v["avg_efficiency"] for v in by_qt.values()) / n, 0)
                if agg["last_seen"] is not None:
                    agg["last_seen"] = agg["last_seen"].isoformat()

            # Write back to model_registry.measured_fitness for matching rows
            for model_name, fitness in per_model.items():
                await conn.execute(
                    """
                    UPDATE model_registry
                    SET measured_fitness = $2::jsonb
                    WHERE model_name = $1
                    """,
                    model_name, _json.dumps(fitness),
                )
                updates[model_name] = {
                    "calls": fitness["calls_total"],
                    "p95_latency_ms": fitness["p95_latency_ms"],
                }
    except Exception as e:
        log.warning("refresh_measured_fitness_failed", error=str(e)[:200])
        return {"error": str(e)[:200], "updates": {}}

    # Refresh in-memory registry so new callers see updated fitness
    await load_registry_from_db()

    log.info(
        "measured_fitness_refreshed",
        models=len(updates), window_days=window_days,
    )
    return {"updates": updates, "window_days": window_days}


def get_provider(label: str) -> ModelProvider:
    """Fetch a provider by registry label. Raises KeyError on unknown label."""
    return MODEL_REGISTRY[label]


# ─── Resilience wrapper ──────────────────────────────────────────────────────
#
# One call site for "route this through the model layer with proper failure
# handling." Same-provider retry once on transient errors, then walk
# FALLBACK_ORDER for the next configured provider. Caller only sees the
# stream from the first provider that actually delivers content.

FALLBACK_ORDER = ["STRATEGIC", "FACTUAL", "RESEARCH", "DOCUMENT"]

# Substrings that suggest a transient error worth retrying same-provider once.
# Everything else (auth, quota, bad request) skips retry and falls through
# to the next provider immediately.
_TRANSIENT_MARKERS = (
    "timeout",
    "TimeoutError",
    "readtimeout",
    "connecttimeout",
    "connection reset",
    "ConnectionError",
    "ServerDisconnected",
    "503",
    "502",
    "504",
    "overloaded",
    "rate_limit",
    "RateLimitError",
    "Try again",
)


def _is_transient(error: str) -> bool:
    if not error:
        return False
    e = error.lower()
    return any(m.lower() in e for m in _TRANSIENT_MARKERS)


def _next_configured_label(exclude: set[str]) -> Optional[str]:
    """Pick the next label to try, skipping already-tried + unconfigured."""
    for candidate in FALLBACK_ORDER:
        if candidate in exclude:
            continue
        p = MODEL_REGISTRY.get(candidate)
        if p is None:
            continue
        is_conf = getattr(p, "is_configured", None)
        if callable(is_conf) and not is_conf():
            continue
        return candidate
    return None


async def call_with_resilience(
    label: str,
    messages: list[dict[str, str]],
    *,
    max_tokens: int = 1200,
    stream: bool = True,
    per_call_timeout_s: float = 45.0,
    on_status=None,   # Optional[Callable[[str], Awaitable[None]]]
) -> AsyncIterator[ModelResponse]:
    """
    Streaming call with same-provider transient retry + cross-provider
    fallback. Every yielded ModelResponse's `.model_used` and `.provider`
    reflect the provider that ACTUALLY delivered that chunk (so the
    caller can label the response correctly even if fallback fired).

    Contract with the caller:
        - Yields content chunks from the FIRST provider that streams
          any content (retry-then-fallback under the hood is invisible).
        - Terminal yield has is_final=True.
        - If every provider fails, terminal yield has .error set.

    on_status: optional async callback invoked when we retry or fall
        back, with a short human-readable message. Copilot forwards
        these into the SSE stream as `{"type": "status", ...}`.
    """
    if label not in MODEL_REGISTRY:
        yield ModelResponse(
            is_final=True,
            error=f"unknown label: {label}",
        )
        return

    tried: set[str] = set()
    current_label = label
    last_error: Optional[str] = None
    attempted_same_provider_retry = False

    async def _emit_status(text: str) -> None:
        if on_status is not None:
            try:
                await on_status(text)
            except Exception:
                pass

    while True:
        provider = MODEL_REGISTRY[current_label]
        tried.add(current_label)

        streamed_any = False
        this_error: Optional[str] = None
        stats = {"tokens_in": None, "tokens_out": None, "latency_ms": None}

        try:
            provider_iter = provider.complete(
                messages,
                stream=stream,
                max_tokens=max_tokens,
                timeout_s=per_call_timeout_s,
            )
            async for chunk in provider_iter:
                if chunk.error and not streamed_any:
                    this_error = chunk.error
                    break
                if chunk.content:
                    streamed_any = True
                    yield chunk
                if chunk.is_final:
                    stats["tokens_in"] = chunk.tokens_in
                    stats["tokens_out"] = chunk.tokens_out
                    stats["latency_ms"] = chunk.latency_ms
        except Exception as e:
            this_error = f"{type(e).__name__}: {str(e)[:200]}"

        if streamed_any:
            # Success — emit terminal with stats and stop.
            yield ModelResponse(
                model_used=provider.model,
                provider=provider.provider_name,
                is_final=True,
                tokens_in=stats["tokens_in"],
                tokens_out=stats["tokens_out"],
                latency_ms=stats["latency_ms"],
            )
            return

        last_error = this_error or last_error
        log.warning(
            "provider_failed",
            label=current_label,
            model=provider.model,
            error=(this_error or "no content streamed")[:200],
        )

        # Same-provider transient retry once
        if (
            not attempted_same_provider_retry
            and this_error
            and _is_transient(this_error)
        ):
            attempted_same_provider_retry = True
            await _emit_status(f"retrying {provider.provider_name}...")
            log.info("provider_retry_same", label=current_label, model=provider.model)
            continue

        # Fall through to next provider
        next_label = _next_configured_label(tried)
        if next_label is None:
            # Everyone failed. Terminal error.
            yield ModelResponse(
                model_used=provider.model,
                provider=provider.provider_name,
                is_final=True,
                error=last_error or "no working model available",
            )
            return

        next_provider = MODEL_REGISTRY[next_label]
        await _emit_status(f"switching to {next_provider.provider_name}...")
        log.info(
            "provider_fallback",
            from_label=current_label,
            from_model=provider.model,
            to_label=next_label,
            to_model=next_provider.model,
        )
        current_label = next_label
        attempted_same_provider_retry = False  # reset for the new provider


async def registry_health() -> dict[str, dict[str, Any]]:
    """Snapshot of every provider's readiness. Used by admin dashboard."""
    out: dict[str, dict[str, Any]] = {}
    for label, provider in MODEL_REGISTRY.items():
        try:
            ok = await provider.health_check()
        except Exception as e:
            ok = False
            note = str(e)[:120]
        else:
            note = None
        out[label] = {
            "provider": provider.provider_name,
            "model": provider.model,
            "healthy": ok,
            **({"note": note} if note else {}),
        }
    return out
