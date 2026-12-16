import argparse
import logging
import re
import time
from dotenv import load_dotenv

load_dotenv()

from tools import __version__
from tools.agent_errors import agent_feedback, classify_agent_error, log_agent_failure
from tools.action_contracts import ActionContract, parse_user_contract, proposal_text
from tools.agent_shared import AGENT_SYSTEM_PROMPT, build_agent_executor, extract_clean_text, get_agent_tools
from tools.model_registry import DEFAULT_PROVIDER, PROVIDERS, provider_key
from tools.request_metrics import ContextBudgetExceeded, ModelUsageCollector, build_context, context_max_chars
from tools.request_outcomes import classify_request_outcome, prefers_arabic, request_label
from tools.runtime_safety import (
    ActionIntakeStopped, ActionReviewRequired, Execution, OperationJournal, RuntimeLimits,
    execute_contract, invoke_agent, prepare_contract_review,
)

logger = logging.getLogger(__name__)


def build_agent(provider, model_id):
    return build_agent_executor(model_id, provider_key(provider), provider=provider)


def _terminal_text(value):
    return re.sub(r"[\x00-\x08\x0b-\x1f\x7f-\x9f]", "", value)


def main(argv=None):
    parser = argparse.ArgumentParser(
        description="Workflow Agent CLI",
        epilog=(
            'Review an update with /propose {"tool":"update_event","args":{"event_id":9,"time":"16:15"}}. '
            'To authorize a structured action directly, use /action with the same JSON format.'
        ),
    )
    parser.add_argument("--provider", choices=tuple(PROVIDERS), default=DEFAULT_PROVIDER)
    parser.add_argument("--model", help="Model ID for the selected provider")
    args = parser.parse_args(argv)
    provider = args.provider
    spec = PROVIDERS[provider]
    model_id = args.model or spec.default_model
    if model_id not in spec.model_labels:
        parser.error(f"Choose an available {spec.label} model: {', '.join(spec.model_labels)}")
    print(f"🤖 Workflow Agent v{__version__} · مرحباً بك! (اكتب 'exit' للخروج)")
    print(f"{spec.label} / {model_id}")
    print("-" * 50)

    recovery = None
    pending = None
    agent = None
    verified_history = []
    previous_user_text = ""
    tools = {tool.name: tool for tool in get_agent_tools()}
    while True:
        try:
            user_input = input("\nأنت: ")
        except EOFError:
            break
        if user_input.lower() in ["exit", "quit", "خروج"]:
            break

        started = time.monotonic()
        previous, previous_user_text = previous_user_text, ""
        if user_input == ":confirm":
            if pending is None:
                print("No current proposal to approve.")
                continue
            contract, journal, arabic, turn = pending
            pending = None
        elif user_input == ":cancel":
            if pending is not None:
                print(request_label("cancelled", pending[2]))
                pending = None
            continue
        elif user_input == ":retry":
            if recovery is None:
                print("لا يوجد طلب سابق قابل لإعادة المحاولة.")
                continue
            contract, journal, arabic, turn = recovery
            recovery = None
        else:
            previous_user_text = user_input
            recovery = None
            pending = None
            arabic = prefers_arabic(user_input)
            journal = OperationJournal()
            turn = {"role": "user", "content": "Earlier application action."}
            contract = parse_user_contract(
                user_input, tools, limit=RuntimeLimits.configured().tool_calls, max_chars=context_max_chars(),
            )

        execution = Execution(journal, provider=provider, contract=contract)
        usage = ModelUsageCollector()
        reply = ""
        feedback = failure = None
        try:
            if contract.kind == "informational":
                messages, _ = build_context(
                    verified_history, {"content": user_input},
                    groq_budget=execution.groq_budget, system_prompt=AGENT_SYSTEM_PROMPT,
                )
                if agent is None:
                    agent = build_agent(provider, model_id)
                response = invoke_agent(agent, messages, execution, callbacks=(usage,), previous_user_text=previous)
                reply = extract_clean_text(response, default="", user_text=user_input)
            elif contract.kind == "actionable":
                execute_contract(execution)
            elif contract.kind == "proposal":
                prepare_contract_review(execution)
        except (ActionReviewRequired, ActionIntakeStopped):
            pass
        except ContextBudgetExceeded as error:
            print(f"! {request_label('rejected', arabic)}\n{error}")
            continue
        except Exception as error:
            failure = classify_agent_error(error)
            log_agent_failure(logger, "CLI", failure, provider, model_id, time.monotonic() - started)
            feedback = agent_feedback(error, failure, provider)

        category = failure.category if failure else None
        outcome = classify_request_outcome(execution, reply=reply, failure_category=category)
        if fact := outcome.execution_fact():
            if "execution_fact" not in turn:
                verified_history.append(turn)
            turn["execution_fact"] = fact
        if outcome.status in {"completed", "approved_only"}:
            print(f"\n✓ {outcome.summary(arabic=arabic)}")
        elif outcome.status == "answered":
            if weather := outcome.weather_messages(arabic):
                reply = "\n\n".join(weather)
            print(f"\n{request_label('answered', arabic)}\n{_terminal_text(reply)}")
        elif outcome.status == "review":
            pending = (ActionContract(
                "actionable", execution.proposals(), request_scope_known=contract.kind != "informational",
            ), journal, arabic, turn)
            print(f"\n{request_label('review', arabic)}\n{proposal_text(execution.proposals())}")
            print(
                "اكتب :confirm لتنفيذ العمليات المعروضة فقط، أو :cancel للإلغاء." if arabic else
                "Type :confirm to apply only the shown actions or :cancel to discard the proposal."
            )
        else:
            marker = {"partial": "◐", "confirmed_only": "◐", "uncertain": "?"}.get(outcome.status, "!")
            summary = outcome.summary(
                arabic=arabic, category=failure.category if failure else None,
                retry_after=failure.retry_after if failure else None,
            )
            print(f"\n{marker} {summary}")
            if feedback and (category == "local_context_limit" or not outcome.steps and not outcome.confirmed_writes):
                print(_terminal_text(feedback))
        if outcome.status in {"completed", "approved_only"} and (draft := outcome.email_draft):
            preview = f"{draft.recipient or '[Recipient needed]'}\n{draft.subject}\n{draft.body}"
            print(f"\nمسودة بريد:\n{_terminal_text(preview)}")
            print("لم تُرسل المسودة. أدخلها في قسم Email drafts في واجهة Workflow Agent ثم راجعها وأكّدها هناك.")

        metrics = usage.result(model_id, outcome.status, provider=provider)
        if execution.model_calls:
            calls_label = "محاولات النموذج" if arabic else "Model attempts"
            print(f"{calls_label} · {execution.model_calls}")
            if metrics.tokens.total_tokens is not None:
                tokens_label = "الرموز المسجّلة لدى المزوّد" if arabic else "Provider-reported tokens"
                label = tokens_label if metrics.metadata == "complete" else (
                    "الرموز المبلّغ عنها جزئيًا" if arabic else "Partially reported tokens"
                )
                print(f"{label} · {metrics.tokens.total_tokens:,}")

        recovery = (contract, journal, arabic, turn) if outcome.can_retry else None
        if recovery:
            print(
                "اكتب :retry لإعادة الطلب السابق مع تخطي العمليات المطابقة المكتملة." if arabic else
                "Type :retry to retry the previous request and skip matching confirmed operations."
            )

    print("وداعاً!")

if __name__ == "__main__":
    main()
