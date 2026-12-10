"""RouteZero proxy engine with SSE streaming, automatic failover, shadow mode, and SQLite telemetry."""

from dataclasses import dataclass, field
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import os
import threading
import time
from typing import Any, Callable, Dict, Iterator, List, Optional, Tuple
import urllib.request

from .breaker import BreakerStatus, CircuitBreaker
from .cache import SemanticCache
from .models import MODEL_CATALOG, RoutingTier, estimate_cost_usd, estimate_tokens
from .router import ComplexityRouter, RoutingDecision, _extract_msg_text
from .scrubber import SecretScrubber
from .store import TelemetryStore, send_webhook_alert


MAX_HTTP_BODY_BYTES = 2 * 1024 * 1024  # 2 MB cap prevents memory exhaustion


def build_provider_request(
    model_id: str,
    messages: List[Dict[str, str]],
    max_tokens: int = 1024,
    extra_params: Optional[Dict[str, Any]] = None,
) -> Tuple[str, Dict[str, str], Dict[str, Any]]:
    """Translate OpenAI-format chat messages into native OpenAI, Anthropic, or Gemini HTTP payloads."""
    spec = MODEL_CATALOG.get(model_id)
    provider = spec.provider if spec else "openai"

    if provider == "anthropic":
        system_parts = [m["content"] for m in messages if m.get("role") == "system" and isinstance(m.get("content"), str)]
        chat_msgs = [
            {"role": m.get("role", "user"), "content": m.get("content", "")}
            for m in messages
            if m.get("role") != "system"
        ]
        payload: Dict[str, Any] = {
            "model": model_id,
            "max_tokens": max_tokens,
            "messages": chat_msgs or [{"role": "user", "content": ""}],
        }
        if system_parts:
            payload["system"] = "\n".join(system_parts)
        if extra_params:
            for k in ("temperature", "top_p"):
                if k in extra_params:
                    payload[k] = extra_params[k]
        headers = {
            "x-api-key": os.environ.get("ANTHROPIC_API_KEY", ""),
            "anthropic-version": "2023-06-01",
            "Content-Type": "application/json",
        }
        url = os.environ.get("ANTHROPIC_API_URL", "https://api.anthropic.com/v1/messages")
        return url, headers, payload

    if provider == "google":
        system_parts = [m["content"] for m in messages if m.get("role") == "system" and isinstance(m.get("content"), str)]
        contents = []
        for m in messages:
            if m.get("role") == "system":
                continue
            role = "model" if m.get("role") == "assistant" else "user"
            contents.append({"role": role, "parts": [{"text": m.get("content", "")}]})
        payload = {
            "contents": contents or [{"role": "user", "parts": [{"text": ""}]}],
            "generationConfig": {"maxOutputTokens": max_tokens},
        }
        if system_parts:
            payload["systemInstruction"] = {"parts": [{"text": "\n".join(system_parts)}]}
        if extra_params:
            if "temperature" in extra_params:
                payload["generationConfig"]["temperature"] = extra_params["temperature"]
            if "top_p" in extra_params:
                payload["generationConfig"]["topP"] = extra_params["top_p"]
        api_key = os.environ.get("GEMINI_API_KEY", "")
        base = os.environ.get("GEMINI_API_URL", "https://generativelanguage.googleapis.com/v1beta/models")
        url = f"{base}/{model_id}:generateContent"
        headers = {"Content-Type": "application/json", "x-goog-api-key": api_key}
        return url, headers, payload

    url = os.environ.get("ROUTEZERO_UPSTREAM_URL", "https://api.openai.com/v1/chat/completions")
    headers = {
        "Authorization": f"Bearer {os.environ.get('ROUTEZERO_UPSTREAM_KEY') or os.environ.get('OPENAI_API_KEY', '')}",
        "Content-Type": "application/json",
    }
    payload: Dict[str, Any] = {"model": model_id, "messages": messages, "max_tokens": max_tokens}
    if extra_params:
        for k in ("temperature", "top_p", "tools", "tool_choice", "response_format"):
            if k in extra_params:
                payload[k] = extra_params[k]
    return url, headers, payload


def parse_provider_response(provider: str, body: Dict[str, Any]) -> str:
    """Normalize OpenAI, Anthropic, or Gemini JSON response bodies into assistant text."""
    if provider == "anthropic":
        blocks = body.get("content", [])
        return "".join(b.get("text", "") for b in blocks if isinstance(b, dict))
    if provider == "google":
        cands = body.get("candidates", [])
        if cands:
            parts = cands[0].get("content", {}).get("parts", [])
            return "".join(p.get("text", "") for p in parts if isinstance(p, dict))
        return ""
    choices = body.get("choices", [])
    if choices:
        return choices[0].get("message", {}).get("content", "")
    return ""


def iter_sse_chunks(completion_id: str, model_id: str, text: str, chunk_words: int = 6) -> Iterator[bytes]:
    """Yield OpenAI-compatible Server-Sent Events (SSE) chunks for `stream: true` clients."""
    words = text.split(" ") if text else [""]
    for i in range(0, len(words), chunk_words):
        piece = " ".join(words[i : i + chunk_words])
        if i + chunk_words < len(words):
            piece += " "
        chunk = {
            "id": completion_id,
            "object": "chat.completion.chunk",
            "model": model_id,
            "choices": [{"index": 0, "delta": {"content": piece}, "finish_reason": None}],
        }
        yield f"data: {json.dumps(chunk)}\n\n".encode("utf-8")
    final_chunk = {
        "id": completion_id,
        "object": "chat.completion.chunk",
        "model": model_id,
        "choices": [{"index": 0, "delta": {}, "finish_reason": "stop"}],
    }
    yield f"data: {json.dumps(final_chunk)}\n\n".encode("utf-8")
    yield b"data: [DONE]\n\n"


@dataclass
class ProxyResponse:
    status_code: int
    content: str
    model_used: str
    routed_model: str
    baseline_model: str
    shadow_mode: bool
    failover_used: bool
    cache_hit: bool
    cache_similarity: float
    complexity_score: float
    tier: int
    actual_cost_usd: float
    baseline_cost_usd: float
    saved_usd: float
    redacted_secrets: int
    breaker_tripped: bool
    breaker_reason: Optional[str]
    overhead_ms: float
    signals: Dict[str, float] = field(default_factory=dict)


class RouteZeroEngine:
    """Orchestrates scrubbing -> circuit breaking -> caching -> routing -> failover -> shadow telemetry."""

    def __init__(
        self,
        baseline_model: str = "gpt-6.1-sol",
        shadow_mode: bool = False,
        scrubber: Optional[SecretScrubber] = None,
        cache: Optional[SemanticCache] = None,
        router: Optional[ComplexityRouter] = None,
        breaker: Optional[CircuitBreaker] = None,
        store: Optional[TelemetryStore] = None,
        webhook_url: Optional[str] = None,
        upstream_fn: Optional[Callable[[str, List[Dict[str, str]]], str]] = None,
    ) -> None:
        self.baseline_model = baseline_model
        self.shadow_mode = shadow_mode
        self.scrubber = scrubber or SecretScrubber()
        self.cache = cache or SemanticCache()
        self.router = router or ComplexityRouter()
        self.breaker = breaker or CircuitBreaker()
        self.store = store
        self.webhook_url = webhook_url or os.environ.get("ROUTEZERO_WEBHOOK_URL")
        self.upstream_fn = upstream_fn
        self._lock = threading.RLock()
        self._last_tier_by_client: Dict[str, Tuple[float, int]] = {}
        self.metrics: Dict[str, Any] = {
            "total_requests": 0,
            "cache_hits": 0,
            "breaker_blocks": 0,
            "failovers": 0,
            "secrets_redacted": 0,
            "total_actual_usd": 0.0,
            "total_baseline_usd": 0.0,
            "total_projected_saved_usd": 0.0,
            "tier_counts": {1: 0, 2: 0, 3: 0, 4: 0},
        }

    def _default_upstream(self, model_id: str, messages: List[Dict[str, str]]) -> str:
        spec = MODEL_CATALOG.get(model_id)
        provider = spec.provider if spec else "openai"
        if os.environ.get("ROUTEZERO_LIVE") == "1":
            url, headers, payload = build_provider_request(model_id, messages)
            req = urllib.request.Request(
                url,
                data=json.dumps(payload).encode("utf-8"),
                headers=headers,
                method="POST",
            )
            with urllib.request.urlopen(req, timeout=30) as resp:
                body = json.loads(resp.read().decode("utf-8"))
                return parse_provider_response(provider, body)
        last_prompt = _extract_msg_text(messages[-1].get("content")) if messages else ""
        return f"[RouteZero dry-run via {model_id}] Processed prompt ({len(last_prompt)} chars)."

    def _call_with_failover(
        self,
        primary_model: str,
        fallbacks: List[str],
        messages: List[Dict[str, str]],
    ) -> Tuple[str, str, bool]:
        """Try primary_model, automatically failing over through fallback_models on error."""
        caller = self.upstream_fn or self._default_upstream
        candidates = [primary_model] + [m for m in fallbacks if m != primary_model]
        last_err: Optional[Exception] = None
        for idx, model_id in enumerate(candidates):
            try:
                reply = caller(model_id, messages)
                return reply, model_id, (idx > 0)
            except Exception as exc:
                last_err = exc
        raise RuntimeError(f"All upstream models failed ({', '.join(candidates)}): {last_err}")

    def _record_store(self, client_id: str, resp: ProxyResponse, now: Optional[float]) -> None:
        if self.store is not None:
            self.store.record(
                client_id=client_id,
                mode="shadow" if resp.shadow_mode else "live",
                model_used=resp.model_used,
                routed_model=resp.routed_model,
                baseline_model=resp.baseline_model,
                tier=resp.tier,
                cache_hit=resp.cache_hit,
                breaker_tripped=resp.breaker_tripped,
                failover_used=resp.failover_used,
                redacted_secrets=resp.redacted_secrets,
                actual_usd=resp.actual_cost_usd,
                baseline_usd=resp.baseline_cost_usd,
                saved_usd=resp.saved_usd,
                overhead_ms=resp.overhead_ms,
                ts=now,
            )

    def handle_chat(
        self,
        messages: List[Dict[str, str]],
        client_id: str = "default",
        force_tier: Optional[int] = None,
        skip_cache: bool = False,
        expected_output_tokens: int = 350,
        now: Optional[float] = None,
    ) -> ProxyResponse:
        t0 = time.perf_counter()
        self.metrics["total_requests"] += 1

        # 1. Pre-cloud secret scrubbing (supports str, OpenAI multimodal list, and None/tool_calls)
        scrubbed_messages: List[Dict[str, Any]] = []
        total_redactions = 0
        for msg in messages:
            if not isinstance(msg, dict):
                continue
            content = msg.get("content")
            if isinstance(content, str):
                res = self.scrubber.scrub(content)
                total_redactions += res.redacted_count
                scrubbed_messages.append({**msg, "content": res.scrubbed_text})
            elif isinstance(content, list):
                new_blocks = []
                for blk in content:
                    if isinstance(blk, dict) and isinstance(blk.get("text"), str):
                        res = self.scrubber.scrub(blk["text"])
                        total_redactions += res.redacted_count
                        new_blocks.append({**blk, "text": res.scrubbed_text})
                    elif isinstance(blk, str):
                        res = self.scrubber.scrub(blk)
                        total_redactions += res.redacted_count
                        new_blocks.append(res.scrubbed_text)
                    else:
                        new_blocks.append(blk)
                scrubbed_messages.append({**msg, "content": new_blocks})
            else:
                scrubbed_messages.append(msg)
        self.metrics["secrets_redacted"] += total_redactions

        joined_prompt = "\n".join(_extract_msg_text(m.get("content")) for m in scrubbed_messages)
        tokens_in = estimate_tokens(joined_prompt)
        baseline_cost = estimate_cost_usd(self.baseline_model, tokens_in, expected_output_tokens)

        # 2. Deterministic complexity routing + sticky escalation on frustrated retries
        decision: RoutingDecision = self.router.score(scrubbed_messages)
        # Strip inline !fast / !max / !pro directive before forwarding upstream
        if self.router.allow_inline_overrides and scrubbed_messages and isinstance(scrubbed_messages[-1].get("content"), str):
            raw_last = scrubbed_messages[-1]["content"]
            for prefix in ("!fast ", "!max ", "!pro "):
                if raw_last.lstrip().startswith(prefix):
                    scrubbed_messages[-1] = {**scrubbed_messages[-1], "content": raw_last.lstrip()[len(prefix):]}
                    joined_prompt = "\n".join(_extract_msg_text(m.get("content")) for m in scrubbed_messages)
                    break

        ts_now = time.time() if now is None else now
        if decision.escalated:
            skip_cache = True  # Never serve a cached answer when the user is retrying/frustrated
            prev = self._last_tier_by_client.get(client_id)
            if prev and (ts_now - prev[0]) <= 120.0:
                bumped = RoutingTier(min(4, max(int(decision.tier), prev[1] + 1)))
                decision = RoutingDecision(
                    tier=bumped,
                    model_id=self.router.tier_primary[bumped],
                    fallback_models=decision.fallback_models,
                    complexity_score=decision.complexity_score,
                    signals=decision.signals,
                    reason=f"{decision.reason}+sticky",
                    escalated=True,
                )

        if force_tier in (1, 2, 3, 4):
            forced = RoutingTier(force_tier)
            decision = RoutingDecision(
                tier=forced,
                model_id=self.router.tier_primary[forced],
                fallback_models=decision.fallback_models,
                complexity_score=decision.complexity_score,
                signals=decision.signals,
                reason=f"Explicit tier override (Tier {force_tier})",
            )

        # 3. Runaway-loop & spend circuit breaker
        projected_cost = estimate_cost_usd(decision.model_id, tokens_in, expected_output_tokens)
        breaker_status: BreakerStatus = self.breaker.check_and_record(
            client_id=client_id,
            prompt=joined_prompt,
            projected_cost_usd=projected_cost,
            now=now,
        )
        if not breaker_status.allowed and not self.shadow_mode:
            self.metrics["breaker_blocks"] += 1
            self.metrics["total_baseline_usd"] += baseline_cost
            self.metrics["total_projected_saved_usd"] += baseline_cost
            if self.webhook_url:
                send_webhook_alert(
                    self.webhook_url,
                    f"Circuit Breaker Tripped ({breaker_status.trip_type})",
                    {"client": client_id, "reason": breaker_status.reason},
                )
            overhead = (time.perf_counter() - t0) * 1000.0
            resp = ProxyResponse(
                status_code=429,
                content=breaker_status.reason,
                model_used="blocked",
                routed_model=decision.model_id,
                baseline_model=self.baseline_model,
                shadow_mode=False,
                failover_used=False,
                cache_hit=False,
                cache_similarity=0.0,
                complexity_score=decision.complexity_score,
                tier=int(decision.tier),
                actual_cost_usd=0.0,
                baseline_cost_usd=round(baseline_cost, 6),
                saved_usd=round(baseline_cost, 6),
                redacted_secrets=total_redactions,
                breaker_tripped=True,
                breaker_reason=breaker_status.reason,
                overhead_ms=round(overhead, 3),
                signals=decision.signals,
            )
            self._record_store(client_id, resp, now)
            return resp

        # 4. Tenant-isolated semantic cache check
        hit = None if skip_cache else self.cache.lookup(joined_prompt, namespace=client_id, now=now)
        if hit is not None and not self.shadow_mode:
            self.metrics["cache_hits"] += 1
            self.metrics["total_baseline_usd"] += baseline_cost
            self.metrics["total_projected_saved_usd"] += baseline_cost
            overhead = (time.perf_counter() - t0) * 1000.0
            resp = ProxyResponse(
                status_code=200,
                content=hit.response_text,
                model_used=f"cache:{hit.original_model_id}",
                routed_model=decision.model_id,
                baseline_model=self.baseline_model,
                shadow_mode=False,
                failover_used=False,
                cache_hit=True,
                cache_similarity=hit.similarity,
                complexity_score=decision.complexity_score,
                tier=int(decision.tier),
                actual_cost_usd=0.0,
                baseline_cost_usd=round(baseline_cost, 6),
                saved_usd=round(baseline_cost, 6),
                redacted_secrets=total_redactions,
                breaker_tripped=False,
                breaker_reason=None,
                overhead_ms=round(overhead, 3),
                signals=decision.signals,
            )
            self._record_store(client_id, resp, now)
            return resp

        # 5. Execute upstream (Shadow Mode runs baseline untouched while logging projected savings)
        target_model = self.baseline_model if self.shadow_mode else decision.model_id
        fallbacks = [] if self.shadow_mode else decision.fallback_models
        try:
            reply, executed_model, failover_used = self._call_with_failover(
                target_model, fallbacks, messages if self.shadow_mode else scrubbed_messages
            )
        except RuntimeError as exc:
            overhead = (time.perf_counter() - t0) * 1000.0
            return ProxyResponse(
                status_code=502,
                content=str(exc),
                model_used="upstream_error",
                routed_model=decision.model_id,
                baseline_model=self.baseline_model,
                shadow_mode=self.shadow_mode,
                failover_used=True,
                cache_hit=False,
                cache_similarity=0.0,
                complexity_score=decision.complexity_score,
                tier=int(decision.tier),
                actual_cost_usd=0.0,
                baseline_cost_usd=round(baseline_cost, 6),
                saved_usd=0.0,
                redacted_secrets=total_redactions,
                breaker_tripped=False,
                breaker_reason=None,
                overhead_ms=round(overhead, 3),
                signals=decision.signals,
            )

        if failover_used:
            self.metrics["failovers"] += 1

        tokens_out = max(expected_output_tokens, estimate_tokens(reply))
        baseline_cost = estimate_cost_usd(self.baseline_model, tokens_in, tokens_out)
        routed_cost = 0.0 if (hit is not None or not breaker_status.allowed) else estimate_cost_usd(decision.model_id, tokens_in, tokens_out)
        actual_cost = baseline_cost if self.shadow_mode else estimate_cost_usd(executed_model, tokens_in, tokens_out)
        projected_saved = max(0.0, baseline_cost - routed_cost)

        if hit is None:
            self.cache.put(
                prompt=joined_prompt,
                response_text=reply,
                model_id=decision.model_id,
                tokens_in=tokens_in,
                tokens_out=tokens_out,
                namespace=client_id,
                now=now,
            )

        self.metrics["total_actual_usd"] += actual_cost
        self.metrics["total_baseline_usd"] += baseline_cost
        self.metrics["total_projected_saved_usd"] += projected_saved
        self.metrics["tier_counts"][int(decision.tier)] += 1
        if self.shadow_mode and hit is not None:
            self.metrics["cache_hits"] += 1
        overhead = (time.perf_counter() - t0) * 1000.0

        resp = ProxyResponse(
            status_code=200,
            content=reply,
            model_used=executed_model,
            routed_model=decision.model_id,
            baseline_model=self.baseline_model,
            shadow_mode=self.shadow_mode,
            failover_used=failover_used,
            cache_hit=(hit is not None),
            cache_similarity=(hit.similarity if hit is not None else 0.0),
            complexity_score=decision.complexity_score,
            tier=int(decision.tier),
            actual_cost_usd=round(actual_cost, 6),
            baseline_cost_usd=round(baseline_cost, 6),
            saved_usd=round(projected_saved, 6),
            redacted_secrets=total_redactions,
            breaker_tripped=(not breaker_status.allowed),
            breaker_reason=(None if breaker_status.allowed else breaker_status.reason),
            overhead_ms=round(overhead, 3),
            signals=decision.signals,
        )
        with self._lock:
            if len(self._last_tier_by_client) > 4096:
                self._last_tier_by_client = {k: v for k, v in self._last_tier_by_client.items() if (ts_now - v[0]) <= 120.0}
            self._last_tier_by_client[client_id] = (ts_now, int(decision.tier))
        self._record_store(client_id, resp, now)
        return resp

    def summary_metrics(self) -> Dict[str, Any]:
        with self._lock:
            return self._summary_metrics_locked()

    def _summary_metrics_locked(self) -> Dict[str, Any]:
        baseline = self.metrics["total_baseline_usd"]
        actual = self.metrics["total_actual_usd"]
        saved = self.metrics["total_projected_saved_usd"] if self.shadow_mode else (baseline - actual)
        savings_pct = (saved / baseline * 100.0) if baseline > 0 else 0.0
        return {
            **self.metrics,
            "shadow_mode": self.shadow_mode,
            "total_actual_usd": round(actual, 6),
            "total_baseline_usd": round(baseline, 6),
            "total_saved_usd": round(saved, 6),
            "savings_pct": round(savings_pct, 2),
            "cache_stats": self.cache.stats(),
        }


def make_http_server(
    host: str = "127.0.0.1",
    port: int = 8088,
    engine: Optional[RouteZeroEngine] = None,
    quiet: bool = False,
    cors_origin: Optional[str] = None,
) -> ThreadingHTTPServer:
    """Create a ThreadingHTTPServer exposing /v1/chat/completions (JSON + SSE stream), /v1/models, /metrics, /health."""
    eng = engine or RouteZeroEngine()

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, fmt: str, *args: Any) -> None:
            if not quiet:
                super().log_message(fmt, *args)

        def _send_json(self, code: int, payload: Dict[str, Any]) -> None:
            raw = json.dumps(payload).encode("utf-8")
            self.send_response(code)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(raw)))
            if cors_origin:
                self.send_header("Access-Control-Allow-Origin", cors_origin)
            self.end_headers()
            self.wfile.write(raw)

        def do_OPTIONS(self) -> None:
            self.send_response(204)
            self.send_header("Access-Control-Allow-Origin", cors_origin or "*")
            self.send_header("Access-Control-Allow-Methods", "GET, POST, OPTIONS")
            self.send_header(
                "Access-Control-Allow-Headers",
                "Content-Type, Authorization, X-RouteZero-Client, X-RouteZero-Tier, X-RouteZero-Skip-Cache",
            )
            self.end_headers()

        def do_GET(self) -> None:
            if self.path == "/health":
                self._send_json(200, {"status": "ok", "service": "routezero", "shadow_mode": eng.shadow_mode})
            elif self.path == "/metrics":
                self._send_json(200, eng.summary_metrics())
            elif self.path == "/v1/models":
                self._send_json(
                    200,
                    {
                        "object": "list",
                        "data": [
                            {
                                "id": spec.model_id,
                                "provider": spec.provider,
                                "tier": int(spec.tier),
                                "input_per_1m_usd": spec.input_per_1m_usd,
                                "output_per_1m_usd": spec.output_per_1m_usd,
                            }
                            for spec in MODEL_CATALOG.values()
                        ],
                    },
                )
            else:
                self._send_json(404, {"error": "Not found"})

        def do_POST(self) -> None:
            if self.path != "/v1/chat/completions":
                self._send_json(404, {"error": "Not found"})
                return
            try:
                length = int(self.headers.get("Content-Length", "0"))
                if length < 0:
                    self._send_json(400, {"error": "Invalid Content-Length header."})
                    return
                if length > MAX_HTTP_BODY_BYTES:
                    self._send_json(413, {"error": f"Payload exceeds {MAX_HTTP_BODY_BYTES} bytes limit."})
                    return
                raw_body = self.rfile.read(length).decode("utf-8") if length > 0 else "{}"
                body = json.loads(raw_body)
                if not isinstance(body, dict) or not isinstance(body.get("messages"), list):
                    self._send_json(400, {"error": "Request body must be a JSON object with a 'messages' list."})
                    return
            except (ValueError, UnicodeDecodeError) as exc:
                self._send_json(400, {"error": f"Invalid JSON request body: {exc}"})
                return

            client_id = self.headers.get("X-RouteZero-Client", "default")
            force_tier_hdr = self.headers.get("X-RouteZero-Tier")
            force_tier = int(force_tier_hdr) if force_tier_hdr and force_tier_hdr.isdigit() else None
            skip_cache = self.headers.get("X-RouteZero-Skip-Cache", "0") == "1"
            want_stream = bool(body.get("stream", False))

            res = eng.handle_chat(
                messages=body.get("messages", []),
                client_id=client_id,
                force_tier=force_tier,
                skip_cache=skip_cache,
            )
            cmpl_id = f"chatcmpl-rz-{int(time.time() * 1000)}"

            if want_stream and res.status_code == 200:
                self.send_response(200)
                self.send_header("Content-Type", "text/event-stream")
                self.send_header("Cache-Control", "no-cache")
                self.send_header("X-RouteZero-Model", res.model_used)
                self.send_header("X-RouteZero-Saved-USD", f"{res.saved_usd:.6f}")
                self.end_headers()
                for chunk in iter_sse_chunks(cmpl_id, res.model_used, res.content):
                    self.wfile.write(chunk)
                    self.wfile.flush()
                return

            self._send_json(
                res.status_code,
                {
                    "id": cmpl_id,
                    "object": "chat.completion",
                    "model": res.model_used,
                    "choices": [
                        {"index": 0, "message": {"role": "assistant", "content": res.content}, "finish_reason": "stop"}
                    ],
                    "routezero": {
                        "shadow_mode": res.shadow_mode,
                        "routed_model": res.routed_model,
                        "failover_used": res.failover_used,
                        "tier": res.tier,
                        "complexity_score": res.complexity_score,
                        "cache_hit": res.cache_hit,
                        "cache_similarity": res.cache_similarity,
                        "actual_cost_usd": res.actual_cost_usd,
                        "baseline_cost_usd": res.baseline_cost_usd,
                        "saved_usd": res.saved_usd,
                        "redacted_secrets": res.redacted_secrets,
                        "breaker_tripped": res.breaker_tripped,
                        "overhead_ms": res.overhead_ms,
                    },
                },
            )

    class HighConcurrencyHTTPServer(ThreadingHTTPServer):
        request_queue_size = 128
        allow_reuse_address = True

    return HighConcurrencyHTTPServer((host, port), Handler)


def run_server(
    host: str = "127.0.0.1",
    port: int = 8088,
    baseline_model: str = "gpt-6.1-sol",
    profile: str = "balanced",
    shadow_mode: bool = False,
    db_path: Optional[str] = None,
    webhook_url: Optional[str] = None,
    cors_origin: Optional[str] = None,
) -> None:
    store = TelemetryStore(db_path=db_path)
    engine = RouteZeroEngine(
        baseline_model=baseline_model,
        shadow_mode=shadow_mode,
        router=ComplexityRouter(profile=profile),
        store=store,
        webhook_url=webhook_url,
    )
    server = make_http_server(host=host, port=port, engine=engine, cors_origin=cors_origin)
    mode_tag = "SHADOW MODE" if shadow_mode else "LIVE ROUTING"
    print(f"RouteZero proxy ({mode_tag}) listening on http://{host}:{port}  [db={store.db_path}]")
    try:
        server.serve_forever()
    finally:
        store.close()


if __name__ == "__main__":
    run_server()
