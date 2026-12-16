"""Provider-neutral error messages and allowlisted diagnostics."""

from http import HTTPStatus
from typing import NamedTuple

import httpx
from langchain_core.exceptions import (
    ModelAPIError,
    ModelAuthenticationError,
    ModelConnectionError,
    ModelInvalidRequestError,
    ModelNotFoundError,
    ModelPermissionDeniedError,
    ModelRateLimitError,
    ModelTimeoutError,
)

from tools.model_registry import PROVIDERS, ProviderConfigurationError
from tools.runtime_safety import ContextLimitReached, ModelOutputIncomplete, RuntimeStop

try:
    from groq import APIConnectionError, APITimeoutError
except ImportError:
    _GROQ_TIMEOUT_TYPES = _GROQ_CONNECTION_TYPES = ()
else:
    _GROQ_TIMEOUT_TYPES = (APITimeoutError,)
    _GROQ_CONNECTION_TYPES = (APIConnectionError,)


_HTTP_ERROR_CATEGORIES = {
    400: "invalid_request",
    401: "authentication",
    403: "permission",
    404: "not_found",
    408: "request_timeout",
    413: "context_size",
    422: "invalid_request",
    429: "rate_limit",
    500: "provider_internal",
    503: "service_unavailable",
    504: "provider_deadline",
}
_PROVIDER_ERROR_CATEGORIES = {
    "INVALID_ARGUMENT": "invalid_request",
    "FAILED_PRECONDITION": "invalid_request",
    "UNAUTHENTICATED": "authentication",
    "PERMISSION_DENIED": "permission",
    "NOT_FOUND": "not_found",
    "REQUEST_TIMEOUT": "request_timeout",
    "RESOURCE_EXHAUSTED": "rate_limit",
    "INTERNAL": "provider_internal",
    "UNAVAILABLE": "service_unavailable",
    "DEADLINE_EXCEEDED": "provider_deadline",
    "BAD_GATEWAY": "provider_error",
    "UNKNOWN": "unknown",
}
_TYPED_ERROR_CATEGORIES = (
    (ContextLimitReached, "local_context_limit"),
    (ModelOutputIncomplete, "model_output_limit"),
    (RuntimeStop, "runtime_limit"),
    (ProviderConfigurationError, "configuration"),
    (ModelInvalidRequestError, "invalid_request"),
    (ModelAuthenticationError, "authentication"),
    (ModelPermissionDeniedError, "permission"),
    (ModelNotFoundError, "not_found"),
    (ModelRateLimitError, "rate_limit"),
    ((httpx.TimeoutException, TimeoutError, ModelTimeoutError, *_GROQ_TIMEOUT_TYPES), "transport_timeout"),
    ((httpx.NetworkError, httpx.ProxyError, ConnectionError, ModelConnectionError, *_GROQ_CONNECTION_TYPES), "network_connection"),
    (ModelAPIError, "provider_error"),
)
_AGENT_ERROR_MESSAGES = {
    "invalid_request": "{provider} rejected the request. Review the message and attachment.",
    "authentication": "{provider} could not authenticate the request. Check the configured API key.",
    "permission": "{provider} denied access. Check the API key's project and model permissions.",
    "not_found": "{provider} could not find the requested model or resource. Check the selected model.",
    "request_timeout": "{provider} timed out while receiving the request. Try again when ready.",
    "rate_limit": "{provider} reached a rate or quota limit. Check available quota or wait before trying again.",
    "provider_internal": "{provider} encountered an internal error. Try again later.",
    "service_unavailable": "The {provider} service is temporarily unavailable. Try again later.",
    "provider_deadline": "{provider} did not complete the request before the provider deadline.",
    "provider_error": "The {provider} service returned an error. Try again later.",
    "transport_timeout": "The connection to {provider} timed out. Check your connection before trying again.",
    "network_connection": "Could not connect to {provider}. Check your network or proxy settings.",
    "runtime_limit": "The request reached an application execution limit.",
    "local_context_limit": "The request reached its local context budget.",
    "model_output_limit": "The model reached its output limit.",
    "context_size": "{provider} rejected the request size. Shorten the message or attachment.",
    "configuration": "The model client could not start. Review its configuration.",
    "unknown": "The request failed. Check the diagnostic log for the failure category.",
}
_LOGGED_ERROR_TYPES = frozenset({
    "ContextLimitReached", "ModelOutputIncomplete", "RuntimeStop", "RuntimeError", "ValueError", "TypeError", "Exception",
    "APIError", "ClientError", "ServerError", "HTTPStatusError", "ChatGoogleGenerativeAIError",
    "GoogleAPIError", "GoogleInvalidRequestError", "GoogleAuthenticationError",
    "GooglePermissionDeniedError", "GoogleModelNotFoundError", "GoogleRateLimitError",
    "GoogleContextOverflowError", "ModelAPIError", "ModelInvalidRequestError",
    "ModelAuthenticationError", "ModelPermissionDeniedError", "ModelNotFoundError",
    "ModelRateLimitError", "ModelConnectionError", "ModelTimeoutError", "TimeoutError",
    "TimeoutException", "ConnectTimeout", "ReadTimeout", "WriteTimeout", "PoolTimeout",
    "NetworkError", "ConnectError", "ReadError", "WriteError", "CloseError",
    "ConnectionError", "ConnectionRefusedError", "ConnectionResetError", "ProxyError",
    "APITimeoutError", "APIConnectionError", "APIStatusError", "BadRequestError", "AuthenticationError",
    "PermissionDeniedError", "NotFoundError", "UnprocessableEntityError", "RateLimitError",
    "InternalServerError", "APIResponseValidationError", "ProviderConfigurationError",
})


class AgentFailure(NamedTuple):
    category: str
    http_status: int | None
    provider_status: str | None
    outer_type: str
    original_type: str | None
    retry_after: int | None
    context_limit: tuple[int, int, str] | None = None


def _exception_chain(error):
    chain = []
    seen = set()
    # Follow Python's active chain, preferring an explicit cause over implicit context.
    while isinstance(error, BaseException) and len(chain) < 8 and id(error) not in seen:
        chain.append(error)
        seen.add(id(error))
        cause = _error_metadata(error, "__cause__")
        if cause is None and _error_metadata(error, "__suppress_context__") is not True:
            cause = _error_metadata(error, "__context__")
        error = cause
    return chain


def _error_metadata(error, field):
    try:
        return getattr(error, field, None)
    except Exception:
        return None


def _error_http_status(error):
    response = _error_metadata(error, "response") if isinstance(error, httpx.HTTPStatusError) else None
    for value in (
        _error_metadata(error, "status_code"), _error_metadata(error, "code"),
        _error_metadata(response, "status_code"),
    ):
        if type(value) is HTTPStatus:
            value = value.value
        elif type(value) is str and len(value) == 3 and value.isascii() and value.isdecimal():
            value = int(value)
        if type(value) is int and 400 <= value <= 599:
            return value
    return None


def _logged_error_type(error):
    name = type(error).__name__
    return name if name in _LOGGED_ERROR_TYPES else "OtherException"


def classify_agent_error(error):
    chain = _exception_chain(error)
    codes = (_error_http_status(item) for item in chain)
    http_status = next((code for code in codes if code is not None), None)
    known_statuses = [
        status for item in chain
        if type(status := _error_metadata(item, "status")) is str and status in _PROVIDER_ERROR_CATEGORIES
    ]
    provider_status = next(
        (status for status in known_statuses if status != "UNKNOWN"), known_statuses[0] if known_statuses else None,
    )
    category = _HTTP_ERROR_CATEGORIES.get(http_status)
    if category is None and http_status is not None and http_status >= 500:
        category = "provider_error"
    if category is None and provider_status != "UNKNOWN":
        category = _PROVIDER_ERROR_CATEGORIES.get(provider_status)
    if category is None:
        category = next(
            (label for kind, label in _TYPED_ERROR_CATEGORIES if any(isinstance(item, kind) for item in chain)),
            "unknown",
        )
    retry_after = None
    if http_status == 429:
        for item in chain:
            response = _error_metadata(item, "response")
            if isinstance(response, httpx.Response):
                value = response.headers.get("retry-after", "")
                if len(value) <= 5 and value.isascii() and value.isdecimal():
                    retry_after = int(value)
                    break
    context = next((item for item in chain if isinstance(item, ContextLimitReached)), None)
    return AgentFailure(
        category, http_status, provider_status, _logged_error_type(chain[0]),
        _logged_error_type(chain[-1]) if len(chain) > 1 else None, retry_after,
        (context.required, context.available, context.unit) if context else None,
    )


def agent_feedback(error, failure, provider):
    if isinstance(error, (RuntimeStop, ProviderConfigurationError)):
        return str(error)
    message = _AGENT_ERROR_MESSAGES[failure.category].format(provider=PROVIDERS[provider].label)
    if provider == "groq" and failure.retry_after is not None:
        message += f" Retry after {failure.retry_after:,} seconds."
    return f"{message} Check any tool changes before submitting it again."


def log_agent_failure(logger, entry, failure, provider, model_id, elapsed_seconds):
    spec = PROVIDERS.get(provider) if type(provider) is str else None
    model = model_id if spec and type(model_id) is str and model_id in spec.model_labels else "unknown"
    budget = ""
    if failure.context_limit:
        required, available, unit = failure.context_limit
        budget = f" context_required={required} context_available={available} context_unit={unit}"
    logger.warning(
        "%s agent request failed category=%s http_status=%s provider_status=%s "
        "outer_type=%s original_type=%s model=%s provider=%s elapsed_ms=%.0f%s",
        entry, failure.category, failure.http_status or "-", failure.provider_status or "-",
        failure.outer_type, failure.original_type or "-", model, provider if spec else "unknown",
        elapsed_seconds * 1000, budget,
    )
