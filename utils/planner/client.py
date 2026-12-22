"""The Anthropic request for the AI Workout Planner: one Messages API call per planning session.

* Official ``anthropic`` SDK with structured outputs (``output_config.format``, the JSON schema of the Pydantic
  ``WorkoutPlan``), so the response is schema-valid JSON - never free text to pick apart. The stop reason is
  checked before parsing (a truncated or refused answer is reported as such), then Pydantic validates it.
  Server-side refusal fallbacks are enabled on models that support them.
* Retries: the SDK retries rate limits, overload, server errors, timeouts and connection failures with
  exponential backoff, at most ``config.MAX_RETRIES`` times; it never retries bad credentials or bad requests.
* Claude has no tools and no database access: it returns a plan, which is validated (validate.py) and only
  then shown. Every request is logged in ``ai_usage`` (metadata only) whatever happens.
"""
from __future__ import annotations

from dataclasses import dataclass
from typing import Callable, Optional

import anthropic
from pydantic import ValidationError

from utils.planner import config, usage
from utils.planner.context import build_context, eligible_catalog, user_limits
from utils.planner.prompts import SYSTEM_PROMPT, user_message
from utils.planner.schema import Questionnaire, WorkoutPlan
from utils.planner.validate import CheckedWorkout, InvalidPlan, check_plan

FALLBACK_BETA = "server-side-fallback-2026-07-01"

# What a regular user sees; the administrator also sees a short technical detail.
USER_MESSAGES = {
    "no_access": "The AI planner isn't enabled for your account.",
    "no_key": "The AI planner isn't available right now.",
    "disabled": "The AI planner is turned off right now.",
    "limit": "You've reached today's limit for AI workouts. Try again tomorrow, or pick a routine.",
    "busy": "A plan is already being generated. Wait for it to finish.",
    "rate_limited": "The AI service is busy. Try again in a minute.",
    "timeout": "The AI service took too long to answer. Try again.",
    "unavailable": "The AI service is temporarily unavailable. Try again shortly.",
    "invalid_response": "The AI's answer didn't meet the app's rules, so it wasn't used. Try again.",
    "truncated": "The AI's answer was cut off. Try again.",
    "refused": "The AI couldn't plan this request. Try different answers or notes.",
    "auth_error": "The AI planner isn't available right now.",
    "billing": "The AI planner isn't available right now.",
    "model_error": "The AI planner isn't available right now.",
    "bad_request": "The AI planner couldn't process this request.",
    "error": "Something went wrong generating workouts. Try again.",
}


class PlannerError(Exception):
    def __init__(self, code: str, detail: str = ""):
        super().__init__(USER_MESSAGES.get(code, USER_MESSAGES["error"]))
        self.code, self.detail = code, detail[:300]


@dataclass
class PlanResult:
    recommended: CheckedWorkout
    preference_based: CheckedWorkout
    model: str


def make_client(settings: config.Settings, api_key: str) -> anthropic.Anthropic:
    """The SDK client: key passed explicitly (from env/secrets only), timeout per attempt, bounded retries."""
    return anthropic.Anthropic(api_key=api_key, timeout=settings.timeout, max_retries=config.MAX_RETRIES)


OUTPUT_FORMAT = {"type": "json_schema", "schema": anthropic.transform_schema(WorkoutPlan)}


def request_plan(client: anthropic.Anthropic, settings: config.Settings, context: dict):
    """One Messages API request whose text output is constrained to the ``WorkoutPlan`` JSON schema."""
    request = dict(
        model=settings.model,
        max_tokens=settings.max_tokens,
        # The fixed system prompt is cacheable across requests; user data goes in the message.
        system=[{"type": "text", "text": SYSTEM_PROMPT, "cache_control": {"type": "ephemeral"}}],
        messages=[{"role": "user", "content": user_message(context)}],
        output_config={"format": OUTPUT_FORMAT},
    )
    if settings.model in config.FALLBACK_MODELS:
        # Server-side fallback: if a safety classifier declines, the API retries on a fallback model.
        return client.beta.messages.create(betas=[FALLBACK_BETA], fallbacks="default", **request)
    return client.messages.create(**request)


def parse_plan(message) -> WorkoutPlan:
    """The plan from a finished response (stop reason already checked). Raises ValidationError if invalid."""
    text = next((b.text for b in message.content if getattr(b, "type", "") == "text"), None)
    if text is None:
        raise PlannerError("invalid_response", "The response had no text block.")
    return WorkoutPlan.model_validate_json(text)


def _classify(exc: Exception) -> tuple[str, str]:
    """(status, administrator detail) for an SDK exception - most specific first."""
    name = type(exc).__name__
    if isinstance(exc, (anthropic.AuthenticationError, anthropic.PermissionDeniedError)):
        return "auth_error", f"{name}: Anthropic rejected the API key. Check ANTHROPIC_API_KEY."
    if isinstance(exc, anthropic.NotFoundError):
        return "model_error", f"{name}: the model isn't available to this API key. Check the model ID."
    if isinstance(exc, anthropic.RateLimitError):
        return "rate_limited", f"{name}: rate limit reached after retries."
    if isinstance(exc, anthropic.BadRequestError):
        message = str(getattr(exc, "message", "")).lower()
        if "credit" in message or "billing" in message:
            return "billing", f"{name}: insufficient API credits. Check the Anthropic Console billing page."
        if "model" in message:
            return "model_error", f"{name}: the model was rejected: {getattr(exc, 'message', '')}"
        return "bad_request", f"{name}: {getattr(exc, 'message', '')}"
    if isinstance(exc, anthropic.APITimeoutError):
        return "timeout", f"{name}: no answer within the timeout, after retries."
    if isinstance(exc, anthropic.APIConnectionError):
        return "unavailable", f"{name}: couldn't reach the Anthropic API."
    if isinstance(exc, anthropic.APIStatusError):
        if exc.status_code == 402:
            return "billing", f"{name} 402: insufficient API credits."
        if exc.status_code >= 500:
            return "unavailable", f"{name} {exc.status_code}: service temporarily unavailable, after retries."
        return "error", f"{name} {exc.status_code}: {getattr(exc, 'message', '')}"
    return "error", name


def generate(conn, answers: Questionnaire,
             client_factory: Optional[Callable[[config.Settings, str], anthropic.Anthropic]] = None) -> PlanResult:
    """Run one planning request for the signed-in user (``conn``). Raises ``PlannerError`` with a safe
    message. Reads training data, writes only to ``ai_usage``; never creates or changes workouts."""
    ok, reason = config.availability(conn)
    if not ok:
        raise PlannerError(reason, {"no_key": "ANTHROPIC_API_KEY is not set (environment or Streamlit secrets).",
                                    "disabled": "The planner is turned off in AI Settings."}.get(reason, ""))
    settings = config.load_settings(conn)
    context = build_context(conn, answers)
    catalog, limits = eligible_catalog(conn), user_limits(conn)
    stale_after = settings.timeout * (config.MAX_RETRIES + 1) + 120
    try:
        request_id = usage.start_request(conn, settings.model, settings.daily_limit, stale_after)
    except usage.LimitReached:
        raise PlannerError("limit", f"Daily limit of {settings.daily_limit} requests reached.") from None
    except usage.RequestInFlight:
        raise PlannerError("busy") from None

    status, served_by, tokens = "error", None, None
    try:
        factory = client_factory or make_client
        message = request_plan(factory(settings, config.api_key()), settings, context)
        served_by, tokens = getattr(message, "model", None), getattr(message, "usage", None)
        if message.stop_reason == "refusal":
            status = "refused"
            raise PlannerError(status, "Claude declined the request (stop_reason: refusal).")
        if message.stop_reason == "max_tokens":
            status = "truncated"
            raise PlannerError(status, "The response hit max_tokens; raise the limit in AI Settings.")
        status = "invalid_response"  # until the plan parses and passes validation
        plan = parse_plan(message)
        try:
            recommended, preference = check_plan(plan, catalog, limits, answers)
        except InvalidPlan as exc:
            status = "invalid_response"
            raise PlannerError(status, str(exc)) from None
        status = "success"
        return PlanResult(recommended, preference, served_by or settings.model)
    except PlannerError:
        raise
    except ValidationError as exc:  # the JSON didn't match WorkoutPlan
        status = "invalid_response"
        raise PlannerError(status, f"{exc.error_count()} schema error(s) in the response.") from None
    except ValueError as exc:
        status = "invalid_response"
        raise PlannerError(status, type(exc).__name__) from None
    except anthropic.AnthropicError as exc:
        status, detail = _classify(exc)
        raise PlannerError(status, detail) from None
    finally:
        usage.finish_request(conn, request_id, status, served_by, tokens)
