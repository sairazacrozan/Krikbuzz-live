from collections import deque
from dataclasses import dataclass
import json
import logging
import re
import threading
import time
import urllib.error
import urllib.request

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
    text = raw_text.strip()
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
    """Read and sanitize Gemini HTTP error metadata without exposing credentials."""
    try:
        raw_body = exc.read().decode("utf-8", errors="replace")
        data = json.loads(raw_body)
        err = data.get("error", {}) if isinstance(data, dict) else {}
        api_status = str(err.get("status") or exc.reason or "HTTP_ERROR")
        message = str(err.get("message") or raw_body)
    except Exception:
        api_status = str(exc.reason or "HTTP_ERROR")
        message = ""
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
        cooldown_seconds: float = 20.0,
    ) -> None:
        self.max_concurrent = max(1, int(max_concurrent))
        self.background_rpm_limit = max(1, int(background_rpm_limit))
        self.cooldown_seconds = max(2.0, float(cooldown_seconds))

        self._semaphore = threading.Semaphore(self.max_concurrent)
        self._lock = threading.Lock()
        self._high_priority_inflight = 0
        self._background_timestamps: deque[float] = deque()
        self._cooldown_until = 0.0

    def try_enter(self, *, high_priority: bool) -> bool:
        """Reserve execution capacity; returns False when background work must yield."""
        now = time.monotonic()

        with self._lock:
            cutoff = now - 60.0
            while self._background_timestamps and self._background_timestamps[0] <= cutoff:
                self._background_timestamps.popleft()

            if high_priority:
                self._high_priority_inflight += 1
            else:
                if now < self._cooldown_until:
                    return False
                if self._high_priority_inflight > 0:
                    return False
                if len(self._background_timestamps) >= self.background_rpm_limit:
                    return False
                self._background_timestamps.append(now)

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

    def exit(self, *, high_priority: bool, rate_limited: bool = False) -> None:
        if rate_limited:
            with self._lock:
                self._cooldown_until = max(
                    self._cooldown_until,
                    time.monotonic() + self.cooldown_seconds,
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
            return {
                "high_priority_inflight": self._high_priority_inflight,
                "background_calls_last_60s": len(self._background_timestamps),
                "cooldown_remaining_s": max(0.0, round(self._cooldown_until - now, 2)),
            }

    def reset(self) -> None:
        with self._lock:
            self._high_priority_inflight = 0
            self._background_timestamps.clear()
            self._cooldown_until = 0.0


_shared_quota_coordinator = SharedGeminiQuotaCoordinator()


def get_shared_quota_coordinator() -> SharedGeminiQuotaCoordinator:
    return _shared_quota_coordinator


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
                        logger.warning(
                            "Gemini quota/rate-limit hit code=429 status=%s model=%s",
                            api_status,
                            self.model,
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
            self.quota.exit(high_priority=high_priority, rate_limited=hit_rate_limit)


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
