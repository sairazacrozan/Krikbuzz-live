
from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    APP_NAME: str = "Krikbuzz Live API"
    APP_VERSION: str = "1.0.0"
    DEBUG: bool = False
    FRONTEND_URL: str = "http://localhost:5173"

    DATABASE_URL: str
    DB_POOL_SIZE: int = 8
    DB_MAX_OVERFLOW: int = 12
    DB_POOL_TIMEOUT_SECONDS: float = 10.0
    DB_CONNECT_TIMEOUT_SECONDS: float = 5.0
    WS_REPLAY_DB_CONCURRENCY: int = 6

    JWT_SECRET_KEY: str
    ACCESS_TOKEN_EXPIRE_MINUTES: int = 60

    SIMULATOR_ENABLED: bool = True
    SIMULATOR_MATCH_ID: str = "demo"
    SIMULATOR_INTERVAL_SECONDS: float = 2.0
    SIMULATOR_LOCK_TIMEOUT_MS: int = 3000
    SIMULATOR_STATEMENT_TIMEOUT_MS: int = 5000

    MODERATION_PROVIDER: str = "groq"
    MODERATION_API_KEY: str | None = None
    MODERATION_MODEL: str = ""
    MODERATION_TIMEOUT_SECONDS: float = 6.0
    COMMENTARY_PROVIDER: str = "gemini"
    COMMENTARY_API_KEY: str | None = None
    COMMENTARY_MODEL: str = ""
    COMMENTARY_BASE_URL: str = ""
    COMMENTARY_TIMEOUT_SECONDS: float = 8.0
    COMMENTARY_MODE: str = "all"
    COMMENTARY_RPM_LIMIT: int = 8
    COMMENTARY_DAILY_LIMIT: int = 0
    GROQ_API_KEY: str | None = None
    GEMINI_API_KEY: str | None = None
    CHAT_RATE_LIMIT_MAX_ATTEMPTS: int = 5
    CHAT_RATE_LIMIT_WINDOW_SECONDS: float = 10.0
    ASK_RATE_LIMIT_MAX_ATTEMPTS: int = 10
    ASK_RATE_LIMIT_WINDOW_SECONDS: float = 30.0
    GEMINI_DISTRIBUTED_BACKGROUND_RPM: int = 12
    REDIS_COMMENTARY_LOCK_TTL_SECONDS: int = 20
    AI_BALL_COMMENTARY_ENABLED: bool = True
    AI_INNINGS_SUMMARY_ENABLED: bool = True
    AI_DAILY_QUOTA_COOLDOWN_SECONDS: float = 300.0

    REDIS_ENABLED: bool = False
    REDIS_URL: str | None = None
    REDIS_CHANNEL_PREFIX: str = "krikbuzz"
    REDIS_SOCKET_TIMEOUT_SECONDS: float = 5.0
    REDIS_CONNECT_TIMEOUT_SECONDS: float = 5.0
    REDIS_RECONNECT_INITIAL_SECONDS: float = 0.5
    REDIS_RECONNECT_MAX_SECONDS: float = 10.0
    REDIS_PUBLISH_TIMEOUT_SECONDS: float = 0.8
    REDIS_CATCHUP_INTERVAL_SECONDS: float = 5.0
    REDIS_TLS_CERT_REQS: str = "required"

    model_config = SettingsConfigDict(
        env_file=".env",
        env_file_encoding="utf-8"
    )

    @property
    def normalized_redis_url(self) -> str | None:
        raw = (self.REDIS_URL or "").strip()
        return raw or None

    def validate_redis_configuration(self) -> str | None:
        """Return configured Redis URL when enabled; fail fast if misconfigured."""
        if not self.REDIS_ENABLED:
            return None
        url = self.normalized_redis_url
        if not url:
            raise RuntimeError(
                "REDIS_ENABLED=true requires REDIS_URL to be configured. "
                "Refusing to silently downgrade to single-instance in-memory mode."
            )
        if not (url.startswith("redis://") or url.startswith("rediss://")):
            raise RuntimeError(
                "REDIS_URL must use the redis:// or rediss:// protocol."
            )
        return url

    def check_production_warnings(self) -> list[str]:
        """Return non-sensitive operational warnings for production startup logs."""
        warnings: list[str] = []
        if "replace_with" in self.JWT_SECRET_KEY.lower() or len(self.JWT_SECRET_KEY.strip()) < 32:
            warnings.append("JWT_SECRET_KEY appears shorter than 32 characters or uses a placeholder value.")
        if not self.DEBUG and any("localhost" in o or "127.0.0.1" in o for o in self.allowed_origins):
            warnings.append("FRONTEND_URL contains a loopback origin; set your production Vercel URL before launch.")
        return warnings

    @property
    def allowed_origins(self) -> list[str]:
        """Parse FRONTEND_URL into unique normalized origins for CORS."""
        origins: list[str] = []

        for raw in self.FRONTEND_URL.split(","):
            origin = raw.strip().rstrip("/")
            if not origin:
                continue

            candidates = [origin]
            if "://localhost" in origin:
                candidates.append(origin.replace("://localhost", "://127.0.0.1", 1))
            elif "://127.0.0.1" in origin:
                candidates.append(origin.replace("://127.0.0.1", "://localhost", 1))

            for candidate in candidates:
                if candidate not in origins:
                    origins.append(candidate)

        return origins


settings = Settings()


