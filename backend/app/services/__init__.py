from typing import Any

_PREDICTION_EXPORTS = {
    "DuplicatePredictionError",
    "MatchNotFoundError",
    "PredictionClosedError",
    "create_prediction",
    "get_prediction_eligibility",
    "list_user_predictions",
}

_SCORING_EXPORTS = {
    "OverScoringSummary",
    "calculate_prediction_points",
    "determine_actual_bucket",
    "is_over_completed",
    "reconcile_pending_predictions",
    "score_predictions_for_delivery",
}

_LEADERBOARD_EXPORTS = {
    "calculate_accuracy",
    "get_match_leaderboard",
    "get_personal_leaderboard_stats",
}

_CHAT_EXPORTS = {
    "DEFAULT_CHAT_HISTORY_LIMIT",
    "MAX_CHAT_HISTORY_LIMIT",
    "ModerationDecision",
    "ModerationProvider",
    "ModerationUnavailableError",
    "RateLimitDecision",
    "RateLimiter",
    "RollingWindowRateLimiter",
    "build_moderation_provider",
    "create_chat_message",
    "ensure_match_exists",
    "list_chat_messages",
}

_AI_EXPORTS = {
    "AICommentaryCoordinator",
    "GeminiClient",
    "GeminiSafetyBlockedError",
    "GeminiUnavailableError",
    "SharedGeminiQuotaCoordinator",
    "answer_match_question",
    "build_gemini_client",
    "build_grounded_match_context",
    "generate_ball_commentary",
    "generate_innings_summary_text",
}

__all__ = sorted(
    _PREDICTION_EXPORTS | _SCORING_EXPORTS | _LEADERBOARD_EXPORTS | _CHAT_EXPORTS | _AI_EXPORTS
)


def __getattr__(name: str) -> Any:
    # Lazily resolve service exports so importing `app.services.*` before `app.schemas.*`
    # or `app.simulation.*` cannot trigger an eager package-level circular import.
    if name in _PREDICTION_EXPORTS:
        from app.services import prediction_service

        return getattr(prediction_service, name)
    if name in _SCORING_EXPORTS:
        from app.services import scoring_service

        return getattr(scoring_service, name)
    if name in _LEADERBOARD_EXPORTS:
        from app.services import leaderboard_service

        return getattr(leaderboard_service, name)
    if name in _CHAT_EXPORTS:
        for mod_name in ("chat_service", "moderation_service", "rate_limiter"):
            mod = __import__(f"app.services.{mod_name}", fromlist=[name])
            if hasattr(mod, name):
                return getattr(mod, name)
    if name in _AI_EXPORTS:
        for mod_name in ("ai_cricket_service", "commentary_worker", "gemini_client"):
            mod = __import__(f"app.services.{mod_name}", fromlist=[name])
            if hasattr(mod, name):
                return getattr(mod, name)
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")
