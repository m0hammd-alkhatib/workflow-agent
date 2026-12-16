"""Synchronous execution guards shared by Streamlit and the CLI."""

import math
import os
from dataclasses import dataclass
from threading import Lock
from time import monotonic
from types import SimpleNamespace
from uuid import uuid4

from langchain.agents.middleware import AgentMiddleware
from langchain_core.messages import AIMessage, ToolMessage

from tools.action_contracts import ACTION_TOOLS, TARGET_FIELDS, ActionContract, missing_update_fields, validate_action
from tools.chat_support import ToolOutcome, tool_result_status
from tools.db import DatabaseError, update_target_exists
from tools.email_tool import EmailDraft, ground_model_draft
from tools.model_registry import DEFAULT_PROVIDER, PROVIDERS
from tools.request_intent import same_weather_city, weather_request
from tools.request_metrics import (
    GroqBudget, PreparedContext, context_max_chars, fit_groq_history, groq_model_input_tokens, model_context_chars,
)
from tools.weather import WeatherReading


class RuntimeStop(RuntimeError):
    """A user-safe reason no further work can be started."""

class ActionReviewRequired(RuntimeStop):
    """Stop the model loop after collecting a proposal for explicit review."""


class ActionIntakeStopped(RuntimeStop):
    """Local validation has a definitive result to show before any further model call."""

class ModelOutputIncomplete(RuntimeStop):
    """The provider stopped at its output limit before producing a complete response."""



class ContextLimitReached(RuntimeStop):
    def __init__(self, required, available, unit):
        self.required = required
        self.available = available
        self.unit = unit
        super().__init__(
            f"The next model call needs about {required:,} {unit}; the local budget has {available:,} available. "
            "Shorten the input or request fewer records."
        )


def _positive_setting(name, default, cast):
    try:
        value = cast(os.getenv(name, str(default)))
        if math.isfinite(value) and value > 0:
            return value
    except (ValueError, OverflowError):
        pass
    return default


@dataclass(frozen=True)
class RuntimeLimits:
    model_calls: int
    tool_calls: int
    model_timeout: float
    deadline: float

    @classmethod
    def configured(cls):
        return cls(
            _positive_setting("WA_MAX_MODEL_CALLS", 8, int),
            _positive_setting("WA_MAX_TOOL_CALLS", 12, int),
            _positive_setting("WA_MODEL_TIMEOUT_SECONDS", 30.0, float),
            _positive_setting("WA_REQUEST_DEADLINE_SECONDS", 120.0, float),
        )


class OperationJournal:
    """Confirmed writes for one logical request, retained across explicit retries."""

    def __init__(self):
        self.lock = Lock()
        self.results = {}
        self.uncertain_write = False

    def completed(self):
        return self.snapshot()[0]

    def snapshot(self):
        with self.lock:
            return tuple(result.name for result in self.results.values()), self.uncertain_write

    def verified(self, contract):
        with self.lock:
            return tuple((op.name, getattr(result.artifact, "record_id", None))
                         for op in contract.operations if (result := self.results.get(op.key)) is not None)


class Execution:
    def __init__(self, journal=None, *, clock=monotonic, provider=DEFAULT_PROVIDER, contract=ActionContract()):
        self.provider = provider
        self.contract = contract
        self.groq_budget = GroqBudget.configured() if provider == "groq" else None
        self.estimated_budget_tokens = 0 if self.groq_budget else None
        self.context_turns = ()
        self.record_scope = None
        self.user_text = ""
        self.weather_topic = False
        self.weather_city = None
        self.draft_available = True
        self.trimmed_history = 0
        self.limits = RuntimeLimits.configured()
        self.context_limit = context_max_chars()
        self.journal = journal if journal is not None else OperationJournal()
        self.clock = clock
        self.deadline = clock() + self.limits.deadline
        self._lock = Lock()
        self.model_calls = 0
        self.tool_calls = 0
        self.stop = None
        self._tool_steps = []
        self._email_draft = None
        self._proposals = {}
        self._missing_fields = set(contract.missing_fields)
        self._weather_results = []

    def weather_results(self):
        with self._lock:
            return tuple(self._weather_results)

    def require_fields(self, fields):
        with self._lock:
            self._missing_fields.update(fields)

    def missing_fields(self):
        with self._lock:
            return tuple(sorted(self._missing_fields))

    def propose(self, operation):
        with self._lock:
            self._proposals.setdefault(operation.key, operation)

    def proposals(self):
        with self._lock:
            return tuple(self._proposals.values())

    def observe_tool(self, name, *, write):
        with self._lock:
            index = len(self._tool_steps)
            self._tool_steps.append((name, "unconfirmed", write))
            return index

    def finish_tool(self, index, status, *, draft=None):
        with self._lock:
            name, _, write = self._tool_steps[index]
            self._tool_steps[index] = (name, status, write)
            if draft is not None:
                self._email_draft = draft

    def tool_outcomes(self):
        with self._lock:
            return tuple(self._tool_steps), self._email_draft

    def block_remaining(self, operations):
        with self._lock:
            self._tool_steps.extend((operation.name, "blocked", True) for operation in operations)

    def _check(self):
        remaining = self.deadline - self.clock()
        if self.stop is None and remaining <= 0:
            self.stop = "The request reached its time limit. Completed operations were kept."
        if self.stop:
            raise RuntimeStop(self.stop)
        return remaining

    def check(self):
        with self._lock:
            self._check()

    def groq_tokens_available(self):
        return min(self.groq_budget.call_tokens, self.groq_budget.request_tokens - self.estimated_budget_tokens)

    def start_model(self, estimated_input=None):
        with self._lock:
            remaining = self._check()
            if self.model_calls >= self.limits.model_calls:
                raise RuntimeStop(f"The request reached its limit of {self.limits.model_calls} model calls.")
            if self.groq_budget:
                if estimated_input is None:
                    raise RuntimeStop("The Groq token estimate is unavailable. Completed operations were kept.")
                reserved = self.groq_budget.reservation(estimated_input)
                available = self.groq_tokens_available()
                if reserved > available:
                    raise ContextLimitReached(reserved, available, "tokens")
                self.estimated_budget_tokens += reserved
            self.model_calls += 1
            return min(self.limits.model_timeout, remaining)

    def start_tool(self):
        with self._lock:
            self._check()
            if self.tool_calls >= self.limits.tool_calls:
                self.stop = f"The request reached its limit of {self.limits.tool_calls} tool calls."
                raise RuntimeStop(self.stop)
            self.tool_calls += 1


def _verified_result(result, operation, call_id):
    if not isinstance(result, ToolMessage) or result.name != operation.name or result.tool_call_id != call_id:
        return False
    artifact = result.artifact
    if operation.name == "draft_email":
        args = operation.arguments
        return isinstance(artifact, EmailDraft) and (
            artifact.recipient, artifact.subject, artifact.body
        ) == (args["to_email"], args["subject"], args["body"])
    record_id = getattr(artifact, "record_id", None)
    if not isinstance(artifact, ToolOutcome) or type(record_id) is not int or record_id <= 0:
        return False
    field = TARGET_FIELDS.get(operation.name)
    return field is None or record_id == operation.arguments[field]


def _update_target_status(operation):
    if (field := TARGET_FIELDS.get(operation.name)) is None:
        return None
    try:
        return None if update_target_exists(operation.name, operation.arguments[field]) else "not_found"
    except DatabaseError:
        return "lookup_failed"


class RuntimeSafety(AgentMiddleware):
    def __init__(self, provider=DEFAULT_PROVIDER, model_id=None, *, document_summary=False):
        self.provider = provider
        self.model_id = model_id
        self.document_summary = document_summary

    def wrap_model_call(self, request, handler):
        execution = request.runtime.context
        if not isinstance(execution, Execution) or execution.provider != self.provider:
            raise RuntimeStop("The request could not start because runtime safeguards are unavailable.")
        execution.check()
        if self.document_summary and (request.tools or execution.model_calls):
            raise RuntimeStop("Document summarization permits only one model call without tools.")
        proposed = execution.proposals()
        # Give a first proposal batch one bounded planning continuation. It may
        # discover another action but cannot execute a write or add model budget.
        if proposed and execution.model_calls >= 2:
            raise ActionReviewRequired
        if not proposed and (execution.missing_fields() or any(
            state in {"not_found", "lookup_failed", "target_mismatch", "draft_pending", "weather_confirmation"}
            for _, state, _ in execution.tool_outcomes()[0]
        )):
            raise ActionIntakeStopped
        messages = request.messages
        estimated = None
        if execution.groq_budget:
            if self.document_summary:
                estimated = groq_model_input_tokens(messages, request.system_message, include_tool_schemas=False)
            else:
                messages, estimated, omitted = fit_groq_history(
                    messages, request.system_message, execution.context_turns, execution.groq_budget,
                    execution.groq_tokens_available(),
                )
                execution.trimmed_history = max(execution.trimmed_history, omitted)
        chars = model_context_chars(messages, request.system_message, include_tool_schemas=not self.document_summary)
        if chars > execution.context_limit:
            raise ContextLimitReached(chars, execution.context_limit, "characters")
        model_settings = dict(request.model_settings)
        if self.provider == "groq":
            timeout = execution.start_model(estimated)
            model_settings.pop("max_retries", None)
            model_settings["max_completion_tokens"] = execution.groq_budget.completion_tokens
            if self.model_id in PROVIDERS[self.provider].parallel_tool_models and request.tools:
                model_settings["parallel_tool_calls"] = False
        else:
            timeout = execution.start_model()
            model_settings["max_retries"] = 1
        model_settings["timeout"] = max(0.001, timeout)
        started = execution.clock()
        result = handler(request.override(messages=messages, model_settings=model_settings))
        execution.check()
        if execution.clock() - started >= timeout:
            raise RuntimeStop("The model call exceeded its time limit. Completed operations were kept.")
        if any(isinstance(message, AIMessage) and str(message.response_metadata.get("finish_reason", "")).lower()
               in {"length", "max_tokens", "max_output_tokens"} for message in getattr(result, "result", ())):
            raise ModelOutputIncomplete("The model reached its output limit. Request a shorter response or draft.")
        return result

    def wrap_tool_call(self, request, handler):
        execution = request.runtime.context
        call = request.tool_call
        name = call["name"]

        def tool_error(message):
            return ToolMessage(content=message, name=name, tool_call_id=call["id"], status="error")

        if not isinstance(execution, Execution):
            return tool_error("Runtime safeguards are unavailable.")
        if self.document_summary:
            return tool_error("Application tools are unavailable for document summaries.")
        write = name in ACTION_TOOLS
        index = execution.observe_tool(name, write=write)

        def start():
            try:
                execution.start_tool()
            except RuntimeStop as error:
                # Let in-flight calls finish and record their outcomes.
                execution.finish_tool(index, "blocked")
                return tool_error(str(error))

        if not write:
            if blocked := start():
                return blocked
            if request.tool is None:
                execution.finish_tool(index, "unsupported")
                return tool_error("This tool is unavailable. No operation was performed.")
            if name == "get_weather":
                city = execution.weather_city
                if not city or not same_weather_city(call["args"].get("city"), city):
                    execution.finish_tool(index, "weather_confirmation")
                    return tool_error("Ask the user for a weather request with one city. No weather request was sent.")
                request = request.override(tool_call={**call, "args": {"city": city}})
            # An explicit page or record ID keeps its meaning. Use the typed mention
            # as the default scope only when the read supplied neither.
            scope = execution.record_scope
            field = {"get_notes": ("note", "note_id"), "list_events": ("event", "event_id")}.get(name)
            if scope and field and scope[0] == field[0] and not call["args"]:
                request = request.override(tool_call={**call, "args": {field[1]: scope[1]}})
            try:
                result = handler(request)
            except Exception:
                execution.finish_tool(index, "failed")
                raise
            if name == "get_weather" and isinstance(result, ToolMessage):
                reading = result.artifact
                if isinstance(reading, WeatherReading) or isinstance(reading, ToolOutcome) and reading.error_code:
                    with execution._lock:
                        execution._weather_results.append(reading)
            execution.finish_tool(index, tool_result_status(result))
            return result

        journal = execution.journal
        # Serialize writes for this logical request and check their deadline after waiting.
        with journal.lock:
            if blocked := start():
                return blocked
            operation = validate_action(request.tool, call["args"]) if request.tool is not None else None
            if operation is None:
                status = "invalid" if execution.contract.kind == "informational" else "failed"
                execution.finish_tool(index, status)
                if status == "invalid":
                    execution.require_fields(missing_update_fields(name, call["args"]))
                return tool_error("Invalid tool arguments. No operation was performed.")
            if execution.contract.kind == "informational":
                if name == "draft_email":
                    if not execution.draft_available:
                        execution.finish_tool(index, "draft_pending")
                        return tool_error("Review or dismiss the existing email draft first.")
                    operation = validate_action(request.tool, ground_model_draft(operation.arguments, execution.user_text))
                    if operation is None:
                        execution.finish_tool(index, "invalid")
                        return tool_error("Provide the subject and message for the draft.")
                field = TARGET_FIELDS.get(operation.name)
                if field and execution.record_scope:
                    target = (field.removesuffix("_id"), operation.arguments[field])
                    if target != execution.record_scope:
                        execution.finish_tool(index, "target_mismatch")
                        return tool_error("The proposed target differs from the explicit reference. No operation was performed.")
                if target_status := _update_target_status(operation):
                    execution.finish_tool(index, target_status)
                    return tool_error("The target record could not be verified. No operation was performed.")
                execution.propose(operation)
                execution.finish_tool(index, "pending")
                return tool_error("This action was proposed. No operation was performed.")
            if execution.contract.kind != "actionable" or operation not in execution.contract.operations:
                execution.finish_tool(index, "blocked")
                return tool_error("This operation is outside the approved scope. No operation was performed.")
            key = operation.key
            if (saved := journal.results.get(key)) is not None:
                execution.finish_tool(index, "reused")
                return saved.model_copy(update={
                    "id": None,
                    "tool_call_id": call["id"],
                    "content": f"Previously completed for this request; no new operation was performed.\n{saved.content}",
                })
            if journal.uncertain_write:
                execution.finish_tool(index, "blocked")
                return tool_error("A previous write could not be verified. No new operation was performed.")
            if name == "draft_email" and (not execution.draft_available or execution.tool_outcomes()[1] is not None):
                execution.finish_tool(index, "draft_pending")
                return tool_error("Review or dismiss the existing email draft first.")
            if target_status := _update_target_status(operation):
                execution.finish_tool(index, target_status)
                return tool_error("The target record could not be verified. No operation was performed.")
            try:
                # Dispatch the same normalized arguments that were scoped and displayed.
                normalized = {**call, "args": operation.arguments}
                result = handler(request.override(tool_call=normalized))
            except Exception:
                journal.uncertain_write = True
                raise

            status = tool_result_status(result)
            if status == "completed" and _verified_result(result, operation, call["id"]):
                journal.results[key] = result
            elif status == "completed" or not isinstance(result, ToolMessage) or (
                result.status == "error"
                and not (isinstance(result.artifact, ToolOutcome) and not result.artifact.ok)
            ):
                # A write began but returned no explicit failure or confirmation.
                status = "unconfirmed"
            journal.uncertain_write |= status == "unconfirmed"
            draft = result.artifact if status == "completed" and isinstance(result.artifact, EmailDraft) else None
            execution.finish_tool(index, status, draft=draft)
            return result


def prepare_contract_review(execution):
    """Build reviewable proposals from a user-supplied structured command."""
    operations = execution.contract.operations
    statuses = [_update_target_status(operation) for operation in operations]
    if not any(statuses):
        statuses = ["pending"] * len(operations)
    for operation, status in zip(operations, statuses):
        index = execution.observe_tool(operation.name, write=True)
        execution.finish_tool(index, status or "blocked")
        if status == "pending":
            execution.propose(operation)


def execute_contract(execution):
    """Run the exact user-authorized operations without calling a model."""
    from langchain.agents.middleware.types import ToolCallRequest
    from tools.agent_shared import get_agent_tools

    if execution.contract.kind != "actionable":
        raise RuntimeStop("There are no authorized operations.")
    tools = {tool.name: tool for tool in get_agent_tools()}
    guard = RuntimeSafety(execution.provider)
    operations = execution.contract.operations
    for index, operation in enumerate(operations):
        call = {"id": uuid4().hex, "name": operation.name, "args": operation.arguments, "type": "tool_call"}
        request = ToolCallRequest(tool_call=call, tool=tools[operation.name], state={},
                                  runtime=SimpleNamespace(context=execution))
        try:
            guard.wrap_tool_call(request, lambda checked: checked.tool.invoke(checked.tool_call))
        except Exception:
            execution.block_remaining(operations[index + 1:])
            raise
        if execution.tool_outcomes()[0][-1][1] not in {"completed", "reused"}:
            execution.block_remaining(operations[index + 1:])
            break


def invoke_agent(agent, messages, execution, callbacks=(), *, previous_user_text=""):
    # Each model round can add at most one graph tool step; leave room for routing.
    config = {"callbacks": list(callbacks), "recursion_limit": 2 * execution.limits.model_calls + 4}
    execution.context_turns = messages.turns if isinstance(messages, PreparedContext) else ()
    execution.record_scope = messages.record_scope if isinstance(messages, PreparedContext) else None
    execution.user_text = messages.user_text if isinstance(messages, PreparedContext) else ""
    execution.weather_topic, execution.weather_city = weather_request(execution.user_text, previous_user_text)
    response = agent.invoke({"messages": list(messages)}, config=config, context=execution)
    execution.check()
    return response
