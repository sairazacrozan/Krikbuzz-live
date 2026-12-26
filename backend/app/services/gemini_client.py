from collections import deque
from dataclasses import dataclass
import json
import logging
import re
import threading
import time
from typing import Any
import urllib.error
import urllib.request
import uuid

from redis.exceptions import RedisError

from app.config import Settings, settings as default_settings

logger = logging.getLogger(__name__)

DEFAULT_GEMINI_MODEL = "gemini-3.5-flash-lite"
UNSUPPORTED_GEMINI_MODELS = frozenset({"gemini-2.5-flash", "gemini-2.5-flash-lite"})
GEMINI_SAFETY_BLOCK_REASONS = frozenset(
    {"SAFETY", "PROHIBITED_CONTENT", "BLOCKLIST", "SPII", "RECITATION"}
)


class GeminiUnavailableError(RuntimeError):
    """Raised when Gemini fails, times out, returns invalid output, or hits quota."""

    def __init__(self, message: str, *, is_rate_limited: bool = False) -> None:
        super().__init__(message)
        self.is_rate_limited = is_rate_limited


class GeminiSafetyBlockedError(RuntimeError):
    """Raised when Gemini native safety filters block the prompt or candidate output."""

    def __init__(self, reason: str) -> None:
        super().__init__(reason)
        self.reason = reason


@dataclass(frozen=True)
class GeminiJsonResult:
    """Validated JSON response returned by Gemini generateContent."""

    data: dict
    model: str
    finish_reason: str


def extract_json_object(raw_text: str) -> dict:
    """Extract and validate a single JSON object from raw model output."""
    if not isinstance(raw_text, str):
        raise ValueError("Model JSON payload must be a string")
    text = raw_text.strip()
    text = re.sub(r"<think>.*?</think>", "", text, flags=re.DOTALL | re.IGNORECASE).strip()
    if text.startswith("```"):
        text = re.sub(r"^```(?:json)?\s*", "", text, flags=re.IGNORECASE)
        text = re.sub(r"\s*```$", "", text)
    parsed = json.loads(text)
    if isinstance(parsed, list) and len(parsed) == 1 and isinstance(parsed[0], dict):
        parsed = parsed[0]
    if not isinstance(parsed, dict):
        raise ValueError("Gemini JSON payload must be an object")
    return parsed


def parse_gemini_http_error(exc: urllib.error.HTTPError) -> tuple[str, str]:
    """Read and sanitize HTTP error metadata without exposing credentials."""
    try:
        raw_body = exc.read().decode("utf-8", errors="replace")
    except Exception:
        raw_body = ""
    api_status = str(exc.reason or "HTTP_ERROR")
    message = raw_body
    try:
        data = json.loads(raw_body)
        err = data.get("error", {}) if isinstance(data, dict) else {}
        if isinstance(err, dict) and err:
            api_status = str(err.get("status") or api_status)
            message = str(err.get("message") or raw_body)
    except Exception:
        pass
    safe_message = re.sub(r"\s+", " ", message).strip()[:200]
    return api_status, safe_message


def resolve_gemini_model(raw_model: str | None) -> str:
    """Resolve supported Gemini model, avoiding retired 2.5 models that return 404."""
    candidate = (raw_model or "").strip()
    if not candidate or candidate in UNSUPPORTED_GEMINI_MODELS:
        if candidate in UNSUPPORTED_GEMINI_MODELS:
            logger.warning(
                "Configured model=%s is unavailable for new accounts; using %s",
                candidate,
                DEFAULT_GEMINI_MODEL,
            )
        return DEFAULT_GEMINI_MODEL
    return candidate


class SharedGeminiQuotaCoordinator:
    """Coordinates shared Gemini API quota with strict high-priority preference.

    - High-priority calls (chat moderation, Ask the Match) take precedence over
      background commentary and innings summaries.
    - Background calls immediately yield/skip whenever high-priority calls are active,
      a recent HTTP 429 cooldown is active, or background RPM headroom is depleted.
    """

    def __init__(
        self,
        max_concurrent: int = 4,
        background_rpm_limit: int = 12,
        background_rpd_limit: int = 0,
        cooldown_seconds: float = 20.0,
        daily_cooldown_seconds: float = 300.0,
    ) -> None:
        self.max_concurrent = max(1, int(max_concurrent))
        self.background_rpm_limit = max(1, int(background_rpm_limit))
        self.background_rpd_limit = max(0, int(background_rpd_limit))
        self.cooldown_seconds = max(2.0, float(cooldown_seconds))
        self.daily_cooldown_seconds = max(self.cooldown_seconds, float(daily_cooldown_seconds))

        self._semaphore = threading.Semaphore(self.max_concurrent)
        self._lock = threading.Lock()
        self._high_priority_inflight = 0
        self._background_timestamps: deque[float] = deque()
        self._background_daily_timestamps: deque[float] = deque()
        self._cooldown_until = 0.0

    def try_enter(self, *, high_priority: bool) -> bool:
        """Reserve execution capacity; returns False when background work must yield."""
        now = time.monotonic()

        with self._lock:
            cutoff = now - 60.0
            while self._background_timestamps and self._background_timestamps[0] <= cutoff:
                self._background_timestamps.popleft()

            daily_cutoff = now - 86400.0
            while self._background_daily_timestamps and self._background_daily_timestamps[0] <= daily_cutoff:
                self._background_daily_timestamps.popleft()

            if high_priority:
                self._high_priority_inflight += 1
            else:
                if now < self._cooldown_until:
                    return False
                if self._high_priority_inflight > 0:
                    return False
                if len(self._background_timestamps) >= self.background_rpm_limit:
                    return False
                if (
                    self.background_rpd_limit > 0
                    and len(self._background_daily_timestamps) >= self.background_rpd_limit
                ):
                    return False
                self._background_timestamps.append(now)
                if self.background_rpd_limit > 0:
                    self._background_daily_timestamps.append(now)

        if high_priority:
            acquired = self._semaphore.acquire(timeout=10.0)
            if not acquired:
                with self._lock:
                    self._high_priority_inflight = max(0, self._high_priority_inflight - 1)
                return False
            return True

        acquired = self._semaphore.acquire(blocking=False)
        if not acquired:
            return False
        return True

    def exit(
        self,
        *,
        high_priority: bool,
        rate_limited: bool = False,
        daily_quota_exhausted: bool = False,
    ) -> None:
        if rate_limited:
            backoff = self.daily_cooldown_seconds if daily_quota_exhausted else self.cooldown_seconds
            with self._lock:
                self._cooldown_until = max(
                    self._cooldown_until,
                    time.monotonic() + backoff,
                )
        if high_priority:
            with self._lock:
                self._high_priority_inflight = max(0, self._high_priority_inflight - 1)
        self._semaphore.release()

    def in_cooldown(self) -> bool:
        with self._lock:
            return time.monotonic() < self._cooldown_until

    def snapshot(self) -> dict:
        now = time.monotonic()
        with self._lock:
            cutoff = now - 60.0
            while self._background_timestamps and self._background_timestamps[0] <= cutoff:
                self._background_timestamps.popleft()
            daily_cutoff = now - 86400.0
            while self._background_daily_timestamps and self._background_daily_timestamps[0] <= daily_cutoff:
                self._background_daily_timestamps.popleft()
            return {
                "high_priority_inflight": self._high_priority_inflight,
                "background_calls_last_60s": len(self._background_timestamps),
                "background_calls_last_24h": len(self._background_daily_timestamps),
                "background_rpd_limit": self.background_rpd_limit,
                "cooldown_remaining_s": max(0.0, round(self._cooldown_until - now, 2)),
            }

    def reset(self) -> None:
        with self._lock:
            self._high_priority_inflight = 0
            self._background_timestamps.clear()
            self._background_daily_timestamps.clear()
            self._cooldown_until = 0.0


_BG_RPM_LUA = """
local t = redis.call('TIME')
local now_ms = (tonumber(t[1]) * 1000) + math.floor(tonumber(t[2]) / 1000)
local limit = tonumber(ARGV[1])
local cooldown_key = KEYS[2]
local hp_key = KEYS[3]
local bg_key = KEYS[1]

if redis.call('EXISTS', cooldown_key) == 1 then
    return 0
end

local hp_val = tonumber(redis.call('GET', hp_key) or '0')
if hp_val > 0 then
    return 0
end

local cutoff = now_ms - 60000
redis.call('ZREMRANGEBYSCORE', bg_key, '-inf', cutoff)
local used = redis.call('ZCARD', bg_key)
if used >= limit then
    return 0
end

redis.call('ZADD', bg_key, now_ms, tostring(now_ms) .. ':' .. ARGV[2])
redis.call('PEXPIRE', bg_key, 65000)
return 1
"""


_BG_RPD_LUA = """
local t = redis.call('TIME')
local now_ms = (tonumber(t[1]) * 1000) + math.floor(tonumber(t[2]) / 1000)
local rpm_limit = tonumber(ARGV[1])
local rpd_limit = tonumber(ARGV[2])
local nonce = ARGV[3]
local bg_rpm_key = KEYS[1]
local bg_rpd_key = KEYS[2]
local cooldown_key = KEYS[3]
local hp_key = KEYS[4]

if redis.call('EXISTS', cooldown_key) == 1 then
    return 0
end

local hp_val = tonumber(redis.call('GET', hp_key) or '0')
if hp_val > 0 then
    return 0
end

local cutoff_rpm = now_ms - 60000
redis.call('ZREMRANGEBYSCORE', bg_rpm_key, '-inf', cutoff_rpm)
if redis.call('ZCARD', bg_rpm_key) >= rpm_limit then
    return 0
end

if rpd_limit > 0 then
    local cutoff_rpd = now_ms - 86400000
    redis.call('ZREMRANGEBYSCORE', bg_rpd_key, '-inf', cutoff_rpd)
    if redis.call('ZCARD', bg_rpd_key) >= rpd_limit then
        return 0
    end
end

local member = tostring(now_ms) .. ':' .. nonce
redis.call('ZADD', bg_rpm_key, now_ms, member)
redis.call('PEXPIRE', bg_rpm_key, 65000)
if rpd_limit > 0 then
    redis.call('ZADD', bg_rpd_key, now_ms, member)
    redis.call('PEXPIRE', bg_rpd_key, 86460000)
end
return 1
"""


class RedisDistributedQuotaCoordinator(SharedGeminiQuotaCoordinator):
    """Coordinates shared AI quota across multiple backend workers & restarts via Redis."""

    def __init__(
        self,
        redis_client: Any,
        *,
        key_prefix: str = "krikbuzz",
        scope: str = "shared",
        max_concurrent: int = 4,
        background_rpm_limit: int = 12,
        background_rpd_limit: int = 0,
        cooldown_seconds: float = 20.0,
        daily_cooldown_seconds: float = 300.0,
    ) -> None:
        super().__init__(
            max_concurrent=max_concurrent,
            background_rpm_limit=background_rpm_limit,
            background_rpd_limit=background_rpd_limit,
            cooldown_seconds=cooldown_seconds,
            daily_cooldown_seconds=daily_cooldown_seconds,
        )
        self.redis_client = redis_client
        self.key_prefix = (key_prefix or "krikbuzz").strip().rstrip(":")
        self.scope = (scope or "shared").strip().rstrip(":") or "shared"
        self._bg_script = redis_client.register_script(_BG_RPM_LUA)
        self._bg_rpd_script = redis_client.register_script(_BG_RPD_LUA)

    def _scoped(self, suffix: str) -> str:
        if self.scope == "shared":
            return f"{self.key_prefix}:ai:{suffix}"
        return f"{self.key_prefix}:ai:{self.scope}:{suffix}"

    @property
    def _hp_key(self) -> str:
        return self._scoped("hp_inflight")

    @property
    def _bg_key(self) -> str:
        return self._scoped("bg_rpm")

    @property
    def _bg_rpd_key(self) -> str:
        return self._scoped("bg_rpd")

    @property
    def _cooldown_key(self) -> str:
        return self._scoped("cooldown_until")

    def try_enter(self, *, high_priority: bool) -> bool:
        if high_priority:
            try:
                pipe = self.redis_client.pipeline()
                pipe.incr(self._hp_key)
                pipe.expire(self._hp_key, 30)
                pipe.execute()
            except (RedisError, OSError, TimeoutError):
                pass
            entered = super().try_enter(high_priority=True)
            if not entered:
                self._decrement_hp_best_effort()
            return entered

        with self._lock:
            now = time.monotonic()
            if now < self._cooldown_until or self._high_priority_inflight > 0:
                return False

        try:
            nonce = uuid.uuid4().hex[:12]
            if self.background_rpd_limit > 0:
                allowed = self._bg_rpd_script(
                    keys=[self._bg_key, self._bg_rpd_key, self._cooldown_key, self._hp_key],
                    args=[self.background_rpm_limit, self.background_rpd_limit, nonce],
                )
            else:
                allowed = self._bg_script(
                    keys=[self._bg_key, self._cooldown_key, self._hp_key],
                    args=[self.background_rpm_limit, nonce],
                )
            if int(allowed) != 1:
                return False
        except (RedisError, OSError, TimeoutError, TypeError, ValueError):
            # Conservative fallback: yield background commentary when Redis quota check fails
            return False

        acquired = self._semaphore.acquire(blocking=False)
        if not acquired:
            return False
        return True

    def _decrement_hp_best_effort(self) -> None:
        try:
            val = int(self.redis_client.decr(self._hp_key))
            if val <= 0:
                self.redis_client.delete(self._hp_key)
        except (RedisError, OSError, TimeoutError, TypeError, ValueError):
            pass

    def exit(
        self,
        *,
        high_priority: bool,
        rate_limited: bool = False,
        daily_quota_exhausted: bool = False,
    ) -> None:
        if rate_limited:
            backoff = self.daily_cooldown_seconds if daily_quota_exhausted else self.cooldown_seconds
            try:
                ttl_secs = max(2, int(round(backoff)))
                self.redis_client.set(self._cooldown_key, "1", ex=ttl_secs)
            except (RedisError, OSError, TimeoutError):
                pass
        if high_priority:
            self._decrement_hp_best_effort()
        super().exit(
            high_priority=high_priority,
            rate_limited=rate_limited,
            daily_quota_exhausted=daily_quota_exhausted,
        )

    def in_cooldown(self) -> bool:
        if super().in_cooldown():
            return True
        try:
            return bool(self.redis_client.exists(self._cooldown_key))
        except (RedisError, OSError, TimeoutError):
            return False


_default_quota_coordinator = SharedGeminiQuotaCoordinator()
_shared_quota_coordinator: SharedGeminiQuotaCoordinator = _default_quota_coordinator


def get_shared_quota_coordinator() -> SharedGeminiQuotaCoordinator:
    return _shared_quota_coordinator


def set_shared_quota_coordinator(coordinator: SharedGeminiQuotaCoordinator | None) -> None:
    """Install or restore the process-wide Gemini quota coordinator."""
    global _shared_quota_coordinator
    _shared_quota_coordinator = coordinator or _default_quota_coordinator


class GeminiClient:
    """Shared Gemini generateContent client with safety handling and quota coordination."""

    def __init__(
        self,
        api_key: str,
        model: str = DEFAULT_GEMINI_MODEL,
        timeout_seconds: float = 12.0,
        quota_coordinator: SharedGeminiQuotaCoordinator | None = None,
    ) -> None:
        self.api_key = api_key
        self.model = resolve_gemini_model(model)
        self.timeout_seconds = max(1.0, float(timeout_seconds))
        self.quota = quota_coordinator or get_shared_quota_coordinator()
        self.endpoint = (
            f"https://generativelanguage.googleapis.com/v1beta/models/{self.model}:generateContent"
        )

    def generate_json(
        self,
        *,
        system_prompt: str,
        user_prompt: str,
        high_priority: bool,
        max_output_tokens: int = 512,
        temperature: float = 0.0,
    ) -> GeminiJsonResult:
        """Call Gemini generateContent and validate structured JSON output."""
        if not self.quota.try_enter(high_priority=high_priority):
            raise GeminiUnavailableError(
                "AI service is currently busy with higher-priority requests.",
                is_rate_limited=True,
            )

        hit_rate_limit = False
        daily_quota_hit = False
        try:
            payload = json.dumps(
                {
                    "systemInstruction": {"parts": [{"text": system_prompt}]},
                    "contents": [{"role": "user", "parts": [{"text": user_prompt}]}],
                    "generationConfig": {
                        "temperature": float(temperature),
                        "maxOutputTokens": int(max_output_tokens),
                        "responseMimeType": "application/json",
                    },
                }
            ).encode("utf-8")

            req = urllib.request.Request(
                self.endpoint,
                data=payload,
                method="POST",
                headers={
                    "Content-Type": "application/json",
                    "x-goog-api-key": self.api_key,
                },
            )

            max_attempts = 2 if high_priority else 1
            raw = None
            for attempt in range(max_attempts):
                try:
                    with urllib.request.urlopen(req, timeout=self.timeout_seconds) as resp:
                        raw = json.loads(resp.read().decode("utf-8"))
                    break
                except urllib.error.HTTPError as exc:
                    api_status, safe_msg = parse_gemini_http_error(exc)
                    if exc.code == 503 and attempt + 1 < max_attempts:
                        logger.warning(
                            "Gemini transient 503 on high-priority request model=%s; retrying briefly",
                            self.model,
                        )
                        time.sleep(0.45)
                        continue
                    if exc.code in (401, 403):
                        logger.error(
                            "Gemini authentication failed code=%s status=%s model=%s",
                            exc.code,
                            api_status,
                            self.model,
                        )
                    elif exc.code == 404:
                        logger.error(
                            "Gemini model unavailable code=404 status=%s model=%s detail=%s",
                            api_status,
                            self.model,
                            safe_msg,
                        )
                    elif exc.code == 429:
                        hit_rate_limit = True
                        lowered_detail = safe_msg.lower()
                        if "per day" in lowered_detail or "free_tier" in lowered_detail:
                            daily_quota_hit = True
                        logger.warning(
                            "Gemini quota/rate-limit hit code=429 status=%s model=%s daily=%s",
                            api_status,
                            self.model,
                            daily_quota_hit,
                        )
                        raise GeminiUnavailableError(
                            "AI service quota temporarily reached. Please try again.",
                            is_rate_limited=True,
                        ) from exc
                    else:
                        logger.warning(
                            "Gemini HTTP error code=%s status=%s model=%s detail=%s",
                            exc.code,
                            api_status,
                            self.model,
                            safe_msg,
                        )
                    raise GeminiUnavailableError(
                        "AI service is temporarily unavailable. Please try again."
                    ) from exc
                except (urllib.error.URLError, TimeoutError, json.JSONDecodeError) as exc:
                    logger.warning(
                        "Gemini request failed (%s) model=%s",
                        type(exc).__name__,
                        self.model,
                    )
                    raise GeminiUnavailableError(
                        "AI service is temporarily unavailable. Please try again."
                    ) from exc

            prompt_feedback = raw.get("promptFeedback") if isinstance(raw, dict) else None
            if isinstance(prompt_feedback, dict) and prompt_feedback.get("blockReason"):
                block_reason = str(prompt_feedback.get("blockReason"))
                logger.info("Gemini promptFeedback blocked request reason=%s", block_reason)
                raise GeminiSafetyBlockedError("Message violates community safety guidelines.")

            candidates = raw.get("candidates") if isinstance(raw, dict) else None
            if isinstance(candidates, list) and candidates:
                first_candidate = candidates[0] if isinstance(candidates[0], dict) else {}
                finish_reason = str(first_candidate.get("finishReason") or "")
                if finish_reason in GEMINI_SAFETY_BLOCK_REASONS:
                    logger.info("Gemini candidate blocked finishReason=%s", finish_reason)
                    raise GeminiSafetyBlockedError("Message violates community safety guidelines.")

                parts = first_candidate.get("content", {}).get("parts", [])
                if isinstance(parts, list):
                    text_parts = [
                        p.get("text", "")
                        for p in parts
                        if isinstance(p, dict)
                        and not p.get("thought")
                        and isinstance(p.get("text"), str)
                    ]
                    content = "".join(text_parts).strip()
                    if content:
                        try:
                            parsed = extract_json_object(content)
                        except (ValueError, json.JSONDecodeError) as exc:
                            logger.warning(
                                "Gemini returned malformed JSON (%s) model=%s finishReason=%s",
                                type(exc).__name__,
                                self.model,
                                finish_reason,
                            )
                            raise GeminiUnavailableError(
                                "AI service returned an invalid response. Please try again."
                            ) from exc

                        return GeminiJsonResult(
                            data=parsed,
                            model=self.model,
                            finish_reason=finish_reason,
                        )

            logger.warning("Gemini returned empty or invalid candidates model=%s", self.model)
            raise GeminiUnavailableError(
                "AI service returned an invalid response. Please try again."
            )
        finally:
            self.quota.exit(
                high_priority=high_priority,
                rate_limited=hit_rate_limit,
                daily_quota_exhausted=daily_quota_hit,
            )


def build_gemini_client(
    app_settings: Settings = default_settings,
    quota_coordinator: SharedGeminiQuotaCoordinator | None = None,
) -> GeminiClient | None:
    """Create a configured GeminiClient using backend/.env credentials, or None."""
    api_key = (app_settings.GEMINI_API_KEY or "").strip()
    if not api_key and (app_settings.MODERATION_PROVIDER or "gemini").strip().lower() == "gemini":
        api_key = (app_settings.MODERATION_API_KEY or "").strip()
    if not api_key:
        # Also honor MODERATION_API_KEY if user set Gemini key there even with default provider
        candidate = (app_settings.MODERATION_API_KEY or "").strip()
        if candidate and not (app_settings.GROQ_API_KEY or "").strip():
            api_key = candidate
    if not api_key:
        return None

    return GeminiClient(
        api_key=api_key,
        model=resolve_gemini_model(app_settings.MODERATION_MODEL),
        timeout_seconds=float(app_settings.MODERATION_TIMEOUT_SECONDS),
        quota_coordinator=quota_coordinator,
    )


class OpenAICompatibleJsonClient:
    """Lightweight OpenAI-compatible JSON chat completions client (Groq, Ollama, vLLM)."""

    def __init__(
        self,
        *,
        endpoint: str,
        model: str,
        api_key: str | None = None,
        timeout_seconds: float = 8.0,
        quota_coordinator: SharedGeminiQuotaCoordinator | None = None,
        provider_label: str = "openai_compatible",
    ) -> None:
        self.endpoint = endpoint.strip()
        self.model = model.strip()
        self.api_key = (api_key or "").strip() or None
        self.timeout_seconds = max(1.0, float(timeout_seconds))
        self.quota = quota_coordinator or SharedGeminiQuotaCoordinator(
            max_concurrent=4,
            background_rpm_limit=28,
            cooldown_seconds=15.0,
            daily_cooldown_seconds=180.0,
        )
        self.provider_label = provider_label

    def generate_json(
        self,
        *,
        system_prompt: str,
        user_prompt: str,
        high_priority: bool,
        max_output_tokens: int = 256,
        temperature: float = 0.0,
    ) -> GeminiJsonResult:
        if not self.quota.try_enter(high_priority=high_priority):
            raise GeminiUnavailableError(
                "AI service is currently busy with higher-priority requests.",
                is_rate_limited=True,
            )

        hit_rate_limit = False
        daily_quota_hit = False
        try:
            body: dict[str, Any] = {
                "model": self.model,
                "temperature": float(temperature),
                "messages": [
                    {"role": "system", "content": system_prompt},
                    {"role": "user", "content": user_prompt},
                ],
            }
            if self.provider_label == "groq":
                is_reasoning_model = any(
                    tag in self.model.lower() for tag in ("gpt-oss", "deepseek-r1", "qwen3", "qwq")
                )
                token_limit = int(max_output_tokens)
                if is_reasoning_model:
                    token_limit = max(token_limit, 400)
                    body["reasoning_effort"] = "low"
                body["max_completion_tokens"] = token_limit
                body["response_format"] = {"type": "json_object"}
            else:
                body["max_tokens"] = int(max_output_tokens)

            headers = {
                "Content-Type": "application/json",
                "Accept": "application/json",
                "User-Agent": "KrikbuzzLive-API/1.0",
            }
            if self.api_key:
                headers["Authorization"] = f"Bearer {self.api_key}"

            req = urllib.request.Request(
                self.endpoint,
                data=json.dumps(body).encode("utf-8"),
                method="POST",
                headers=headers,
            )
            try:
                with urllib.request.urlopen(req, timeout=self.timeout_seconds) as resp:
                    raw = json.loads(resp.read().decode("utf-8"))
            except urllib.error.HTTPError as exc:
                api_status, safe_msg = parse_gemini_http_error(exc)
                if exc.code == 429:
                    hit_rate_limit = True
                    lowered = safe_msg.lower()
                    if "per day" in lowered or "daily" in lowered or "rpd" in lowered:
                        daily_quota_hit = True
                    logger.warning(
                        "%s HTTP 429 status=%s model=%s daily=%s",
                        self.provider_label,
                        api_status,
                        self.model,
                        daily_quota_hit,
                    )
                    raise GeminiUnavailableError(
                        "AI service quota temporarily reached. Please try again.",
                        is_rate_limited=True,
                    ) from exc
                logger.warning(
                    "%s HTTP error code=%s status=%s model=%s detail=%s",
                    self.provider_label,
                    exc.code,
                    api_status,
                    self.model,
                    safe_msg,
                )
                raise GeminiUnavailableError(
                    "AI service is temporarily unavailable. Please try again."
                ) from exc
            except (urllib.error.URLError, TimeoutError, json.JSONDecodeError) as exc:
                logger.warning(
                    "%s request failed (%s) model=%s",
                    self.provider_label,
                    type(exc).__name__,
                    self.model,
                )
                raise GeminiUnavailableError(
                    "AI service is temporarily unavailable. Please try again."
                ) from exc

            try:
                content = raw["choices"][0]["message"]["content"]
                finish_reason = str(raw["choices"][0].get("finish_reason") or "stop")
                if not isinstance(content, str) or not content.strip():
                    raise ValueError(f"Empty content (finish_reason={finish_reason})")
                parsed = extract_json_object(content)
            except (KeyError, IndexError, TypeError, ValueError, json.JSONDecodeError) as exc:
                logger.warning(
                    "%s returned malformed JSON (%s) model=%s",
                    self.provider_label,
                    type(exc).__name__,
                    self.model,
                )
                raise GeminiUnavailableError(
                    "AI service returned an invalid response. Please try again."
                ) from exc

            return GeminiJsonResult(
                data=parsed,
                model=self.model,
                finish_reason=finish_reason,
            )
        finally:
            self.quota.exit(
                high_priority=high_priority,
                rate_limited=hit_rate_limit,
                daily_quota_exhausted=daily_quota_hit,
            )


_GROQ_CHAT_ENDPOINT = "https://api.groq.com/openai/v1/chat/completions"
_DEFAULT_GROQ_COMMENTARY_MODEL = "openai/gpt-oss-20b"
_commentary_quota_lock = threading.Lock()
_cached_commentary_quotas: dict[tuple[int, int], SharedGeminiQuotaCoordinator] = {}


def _build_commentary_quota(app_settings: Settings) -> SharedGeminiQuotaCoordinator:
    rpm = max(1, int(app_settings.COMMENTARY_RPM_LIMIT))
    rpd = max(0, int(app_settings.COMMENTARY_DAILY_LIMIT))
    key = (rpm, rpd)
    with _commentary_quota_lock:
        existing = _cached_commentary_quotas.get(key)
        if existing is None:
            existing = SharedGeminiQuotaCoordinator(
                max_concurrent=4,
                background_rpm_limit=rpm,
                background_rpd_limit=rpd,
                cooldown_seconds=15.0,
                daily_cooldown_seconds=300.0,
            )
            _cached_commentary_quotas[key] = existing
        return existing


def build_commentary_client(
    app_settings: Settings = default_settings,
    quota_coordinator: SharedGeminiQuotaCoordinator | None = None,
) -> GeminiClient | OpenAICompatibleJsonClient | None:
    """Create the configured AI commentary provider client (Gemini, Groq, or OpenAI-compatible)."""
    provider = (app_settings.COMMENTARY_PROVIDER or "gemini").strip().lower()
    mode = (app_settings.COMMENTARY_MODE or "all").strip().lower()
    if mode == "off":
        return None
    timeout_s = float(app_settings.COMMENTARY_TIMEOUT_SECONDS)

    if provider == "gemini":
        explicit_key = (app_settings.COMMENTARY_API_KEY or "").strip()
        if explicit_key:
            return GeminiClient(
                api_key=explicit_key,
                model=resolve_gemini_model(app_settings.COMMENTARY_MODEL or app_settings.MODERATION_MODEL),
                timeout_seconds=timeout_s,
                quota_coordinator=quota_coordinator or _build_commentary_quota(app_settings),
            )
        client = build_gemini_client(app_settings, quota_coordinator=quota_coordinator)
        if client is not None and (app_settings.COMMENTARY_MODEL or "").strip():
            return GeminiClient(
                api_key=client.api_key,
                model=resolve_gemini_model(app_settings.COMMENTARY_MODEL),
                timeout_seconds=timeout_s,
                quota_coordinator=quota_coordinator or client.quota,
            )
        return client

    if provider == "groq":
        api_key = (app_settings.COMMENTARY_API_KEY or app_settings.GROQ_API_KEY or "").strip()
        if not api_key:
            return None
        model = (app_settings.COMMENTARY_MODEL or "").strip() or _DEFAULT_GROQ_COMMENTARY_MODEL
        return OpenAICompatibleJsonClient(
            endpoint=_GROQ_CHAT_ENDPOINT,
            model=model,
            api_key=api_key,
            timeout_seconds=timeout_s,
            quota_coordinator=quota_coordinator or _build_commentary_quota(app_settings),
            provider_label="groq",
        )

    if provider == "openai_compatible":
        base_url = (app_settings.COMMENTARY_BASE_URL or "").strip().rstrip("/")
        model = (app_settings.COMMENTARY_MODEL or "").strip()
        if not base_url or not model:
            return None
        endpoint = base_url if base_url.endswith("/chat/completions") else f"{base_url}/chat/completions"
        api_key = (app_settings.COMMENTARY_API_KEY or "").strip() or None
        return OpenAICompatibleJsonClient(
            endpoint=endpoint,
            model=model,
            api_key=api_key,
            timeout_seconds=timeout_s,
            quota_coordinator=quota_coordinator or _build_commentary_quota(app_settings),
            provider_label="openai_compatible",
        )

    logger.warning("Unsupported COMMENTARY_PROVIDER=%s; using factual fallback", provider)
    return None
