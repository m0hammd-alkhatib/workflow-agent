"""Context selection and local token accounting for the Workflow Agent."""

import json
import os
import re
from dataclasses import dataclass, replace
from functools import lru_cache
from threading import Lock
from typing import NamedTuple

from langchain_core.callbacks import BaseCallbackHandler
from langchain_core.messages import AIMessage
from langchain_core.outputs import ChatGeneration
from langchain_core.utils.function_calling import convert_to_openai_tool

from tools.model_registry import DEFAULT_PROVIDER
from tools.record_references import receipt_references, record_mentions

DEFAULT_CONTEXT_MAX_CHARS = 100_000
MAX_HISTORY_MESSAGES = 20
_FOLLOWUP_HEADROOM = 256
_VERIFIED_TURN_LABEL = "Earlier application action."
_UNVERIFIED_TURN_LABEL = "[Earlier reply omitted]"


def context_max_chars():
    try:
        limit = int(os.getenv("WA_CONTEXT_MAX_CHARS", DEFAULT_CONTEXT_MAX_CHARS))
    except ValueError:
        return DEFAULT_CONTEXT_MAX_CHARS
    return limit if limit > 0 else DEFAULT_CONTEXT_MAX_CHARS


def _serialize(value):
    return json.dumps(value, ensure_ascii=False, separators=(",", ":"))


def _serialized_length(value):
    return len(_serialize(value))


@lru_cache(maxsize=1)
def _tool_schema_json():
    from tools.agent_shared import get_agent_tools

    return _serialize([convert_to_openai_tool(tool) for tool in get_agent_tools()])


def tool_schema_chars():
    return len(_tool_schema_json())


def _json_fields(pairs):
    fields = dict(pairs)
    if len(fields) != len(pairs):
        raise ValueError("Duplicate tool argument fields")
    return fields


def _groq_tool_calls(message):
    """Project valid parsed calls to Groq's wire shape, checking any raw copy."""
    calls = message.tool_calls
    raw = message.additional_kwargs.get("tool_calls")
    if not calls or message.invalid_tool_calls or message.response_metadata.get("output_version") == "v1":
        return calls, False
    wire = [
        {"type": "function", "id": call["id"], "function": {
            "name": call["name"], "arguments": json.dumps(call["args"], ensure_ascii=False),
        }}
        for call in calls
    ]
    if not isinstance(raw, list) or len(raw) != len(wire):
        return wire, False
    try:
        for item, projected in zip(raw, wire):
            if not isinstance(item, dict) or item.keys() != projected.keys():
                return wire, False
            function = item.get("function")
            if not isinstance(function, dict) or function.keys() != projected["function"].keys():
                return wire, False
            if (item["type"], item["id"], function["name"]) != (
                projected["type"], projected["id"], projected["function"]["name"],
            ):
                return wire, False
            raw_args = json.loads(function["arguments"], object_pairs_hook=_json_fields)
            canonical = json.dumps(raw_args, sort_keys=True, allow_nan=False)
            parsed = json.loads(projected["function"]["arguments"])
            if canonical != json.dumps(parsed, sort_keys=True, allow_nan=False):
                return wire, False
    except (TypeError, ValueError, RecursionError):
        return wire, False
    return wire, True


def _model_payload(messages, system_message, *, groq=False):
    payload = []
    for message in ([system_message] if system_message is not None else []) + list(messages):
        role = {"human": "user", "ai": "assistant"}.get(message.type, message.type)
        entry = [role, message.content]
        extra = message.additional_kwargs
        if isinstance(message, AIMessage):
            calls, redundant = _groq_tool_calls(message) if groq else (message.tool_calls, False)
            if calls:
                entry.append(calls)
            if groq and message.invalid_tool_calls:
                entry.append(message.invalid_tool_calls)
            if redundant:
                extra = {key: value for key, value in extra.items() if key != "tool_calls"}
        if message.type == "tool":
            entry.extend((message.name, message.tool_call_id))
        if extra:
            entry.append(extra)
        payload.append(entry)
    return payload


def model_context_chars(messages, system_message=None, *, include_tool_schemas=True):
    schemas = tool_schema_chars() if include_tool_schemas else 0
    return _serialized_length(_model_payload(messages, system_message)) + schemas


# Count punctuation individually and group non-ASCII UTF-8 bytes in pairs. This is a local
# estimate with framing headroom, never a tokenizer or a provider quota reading.
_GROQ_TOKEN_UNITS = re.compile(rb"[A-Za-z]{1,3}|[0-9]{1,2}| {1,3}|[\x80-\xff]{1,2}|.", re.DOTALL)
_GROQ_FREE_TPM = 8_000


def _estimate_utf8(text):
    return sum(1 for _ in _GROQ_TOKEN_UNITS.finditer(text.encode("utf-8", errors="replace")))


@lru_cache(maxsize=1)
def _groq_tool_schema_tokens():
    return _estimate_utf8(_tool_schema_json())


def _groq_input_tokens(payload, *, include_tool_schemas=True):
    schemas = _groq_tool_schema_tokens() if include_tool_schemas else 0
    return schemas + _estimate_utf8(_serialize(payload)) + 64 + 16 * len(payload)


def groq_model_input_tokens(messages, system_message=None, *, include_tool_schemas=True):
    return _groq_input_tokens(_model_payload(messages, system_message, groq=True), include_tool_schemas=include_tool_schemas)


@dataclass(frozen=True)
class GroqBudget:
    call_tokens: int
    request_tokens: int
    output_tokens: int
    reasoning_tokens: int

    @classmethod
    def configured(cls):
        def setting(name, default, minimum=1):
            try:
                value = int(os.getenv(name, str(default)))
            except ValueError:
                return default
            return value if minimum <= value <= _GROQ_FREE_TPM else default

        return cls(
            setting("WA_GROQ_CALL_TOKENS", 5_600),
            setting("WA_GROQ_REQUEST_TOKENS", 7_800),
            setting("WA_GROQ_OUTPUT_TOKENS", 512),
            setting("WA_GROQ_REASONING_TOKENS", 384, minimum=0),
        )

    @property
    def completion_tokens(self):
        return self.output_tokens + self.reasoning_tokens

    @property
    def first_call_limit(self):
        return min(self.call_tokens, self.request_tokens)

    def reservation(self, estimated_input):
        return estimated_input + self.completion_tokens


class ContextBudgetExceeded(ValueError):
    """The current message and ready attachment do not fit with the tool schemas."""


class PreparedContext(list):
    """Model input with the exact historical pairs eligible for round-by-round trimming."""

    def __init__(self, turns, current, record_scope=None, user_text=""):
        super().__init__([message for _, pair in turns for message in pair] + [current])
        self.turns = tuple(turns)
        self.record_scope = record_scope
        self.user_text = user_text


def fit_groq_history(messages, system_message, turns, budget, available):
    """Drop whole optional history pairs, keeping the current turn and tool exchange intact."""
    estimated = groq_model_input_tokens(messages, system_message)
    if budget.reservation(estimated) <= available or not turns or len(messages) <= 2 * len(turns):
        return messages, estimated, 0
    expected = [message for _, pair in turns for message in pair]
    actual = [("user" if msg.type == "human" else "assistant" if msg.type == "ai" else msg.type, msg.content)
              for msg in messages[:len(expected)]]
    if actual != expected:
        return messages, estimated, 0

    dropped = set()
    by_priority = sorted(range(len(turns)), key=lambda index: (turns[index][0], index))
    for index in by_priority:
        if turns[index][0] == 2:
            break
        dropped.add(index)
        candidate = [msg for offset, msg in enumerate(messages) if offset // 2 not in dropped]
        estimated = groq_model_input_tokens(candidate, system_message)
        if budget.reservation(estimated) <= available:
            return candidate, estimated, len(dropped) * 2
    # On an irreducible request, keep the original transcript and stop in the runtime guard.
    return messages, groq_model_input_tokens(messages, system_message), 0


def build_context(messages, current_message, attachment_text=None, *, groq_budget=None, system_prompt=None):
    """Prefer recent complete turns and retain verified references within the provider budget."""
    prompt = current_message["content"]
    if attachment_text is not None:
        prompt += f"\n\n[محتوى الملف المرفق]:\n{attachment_text}"
    current = ("user", prompt)
    limit = context_max_chars()
    system = [("system", system_prompt)] if system_prompt else []
    turns = []
    pending_user = None
    verified = []
    for message in messages:
        if message is current_message:
            break
        if message.get("document_summary"):
            pending_user = None
            continue
        role = message.get("role")
        complete = message.get("status", "completed") == "completed"
        if role == "user":
            fact = message.get("execution_fact")
            if fact:
                verified.append(len(turns))
                turns.append((("user", _VERIFIED_TURN_LABEL), ("assistant", fact)))
                pending_user = None
                continue
            answered = message.get("status") == "answered"
            pending_user = ("user", message["content"]) if complete or answered else None
        elif role == "assistant" and complete and pending_user is not None:
            turns.append((pending_user, ("assistant", _UNVERIFIED_TURN_LABEL)))
            pending_user = None

    # Only references in the user's message participate. Attachment text cannot pin history.
    explicit, bare = record_mentions(current_message["content"])
    references = explicit.copy()
    received = {index: receipt_references(turns[index][1][1]) for index in verified}
    for record_id in bare:
        matches = {pair for pairs in received.values() for pair in pairs if pair[1] == record_id}
        if len(matches) == 1:
            references.update(matches)
    required = set()
    for index in reversed(verified):
        matched = references.intersection(received[index])
        if matched:
            required.add(index)
            references.difference_update(matched)
    latest = verified[-1] if verified else None
    priorities = {index: 2 if index in required else int(index == latest) for index in range(len(turns))}
    max_turns = (MAX_HISTORY_MESSAGES - 2) // 2

    def payload(indices):
        return [*system, *(message for index in sorted(indices) for message in turns[index]), current]

    mandatory_context = payload(required)
    mandatory = _serialized_length(mandatory_context) + tool_schema_chars()
    if len(required) > max_turns or mandatory > limit:
        raise ContextBudgetExceeded(
            "The message, attachment and required record references exceed the local context limit. "
            "Shorten the message, remove the attachment or reference fewer records."
        )
    history_budget = None
    if groq_budget:
        estimated = groq_budget.reservation(_groq_input_tokens(mandatory_context))
        if estimated > groq_budget.first_call_limit:
            raise ContextBudgetExceeded(
                f"The required context and completion allowance need about {estimated:,} Groq tokens. "
                f"The local limit is {groq_budget.first_call_limit:,}. "
                "Shorten the message, remove the attachment or reference fewer records."
            )
        # Spend optional history within roughly half the request, leaving room for one compact tool exchange.
        balanced = (groq_budget.request_tokens - _FOLLOWUP_HEADROOM) // 2
        history_budget = min(groq_budget.first_call_limit, max(estimated, balanced))

    kept = required.copy()
    for index in sorted(range(len(turns)), key=lambda i: (priorities[i], i), reverse=True):
        if len(kept) >= max_turns:
            break
        if index in kept:
            continue
        candidate = payload(kept | {index})
        if _serialized_length(candidate) + tool_schema_chars() > limit:
            continue
        if groq_budget and groq_budget.reservation(_groq_input_tokens(candidate)) > history_budget:
            continue
        kept.add(index)

    scope = next(iter(explicit)) if len(explicit) == 1 and not bare else None
    return PreparedContext(
        [(priorities[index], turns[index]) for index in sorted(kept)], current, scope, current_message["content"],
    ), 2 * (len(turns) - len(kept))


class TokenCounts(NamedTuple):
    input_tokens: int | None = None
    output_tokens: int | None = None
    total_tokens: int | None = None

    def plus(self, other):
        return TokenCounts(*(
            right if left is None else left if right is None else left + right
            for left, right in zip(self, other)
        ))


class RequestUsage(NamedTuple):
    model_id: str
    status: str
    tokens: TokenCounts = TokenCounts()
    model_calls: int = 0
    metadata: str = "unavailable"
    provider: str = DEFAULT_PROVIDER
    estimated_budget_tokens: int | None = None


class ModelUsageCollector(BaseCallbackHandler):
    """Record one usage observation per LangChain model run ID."""

    def __init__(self):
        self._runs = {}
        self._lock = Lock()

    def on_chat_model_start(self, serialized, messages, *, run_id, **kwargs):
        with self._lock:
            self._runs.setdefault(run_id, TokenCounts())

    def on_llm_end(self, response, *, run_id, **kwargs):
        self._observe(run_id, response)

    def on_llm_error(self, error, *, run_id, response=None, **kwargs):
        self._observe(run_id, response)

    def _observe(self, run_id, response):
        observed = TokenCounts()
        if response is not None and response.generations and response.generations[0]:
            generation = response.generations[0][0]
            if isinstance(generation, ChatGeneration) and isinstance(generation.message, AIMessage):
                metadata = generation.message.usage_metadata or {}
                observed = TokenCounts(*(
                    value if type(value := metadata.get(key)) is int and value >= 0 else None
                    for key in TokenCounts._fields
                ))
        with self._lock:
            prior = self._runs.get(run_id, TokenCounts())
            self._runs[run_id] = TokenCounts(*(
                new if previous is None else previous for previous, new in zip(prior, observed)
            ))

    def result(self, model_id, status, *, provider=DEFAULT_PROVIDER, estimated_budget_tokens=None):
        with self._lock:
            counts = tuple(self._runs.values())
        tokens = TokenCounts()
        for observation in counts:
            tokens = tokens.plus(observation)
        if all(value is None for value in tokens):
            metadata = "unavailable"
        elif any(value is None for observation in counts for value in observation):
            metadata = "partial"
        else:
            metadata = "complete"
        return RequestUsage(model_id, status, tokens, len(counts), metadata, provider, estimated_budget_tokens)


@dataclass(frozen=True)
class UsageTotals:
    tokens: TokenCounts = TokenCounts()
    requests: int = 0
    model_calls: int = 0
    incomplete: int = 0

    def with_request(self, usage):
        return replace(
            self,
            tokens=self.tokens.plus(usage.tokens),
            requests=self.requests + 1,
            model_calls=self.model_calls + usage.model_calls,
            incomplete=self.incomplete + (usage.metadata not in {"complete", "not applicable"}),
        )


class SessionUsage:
    """One in-memory accumulator per session, replaced on Reset Usage."""

    def __init__(self):
        self._lock = Lock()
        self._last = None
        self._total = UsageTotals()
        self._models = {}

    def record(self, usage):
        with self._lock:
            self._last = usage
            self._total = self._total.with_request(usage)
            model_key = (usage.provider, usage.model_id)
            previous = self._models.get(model_key, UsageTotals())
            self._models[model_key] = previous.with_request(usage)

    def snapshot(self):
        with self._lock:
            return self._last, self._total, self._models.copy()
