"""Single source of truth for agent configuration shared by app.py (Streamlit) and main.py (CLI).

Both entry points must import from here instead of duplicating:
- Provider-aware model construction (the registry lives in model_registry.py)
- get_agent_tools() (email drafts only, with delivery and deletion gated by the UI)
- extract_clean_text() (agent response -> display string)
- build_llm() / build_agent_executor() (LLM + agent construction)

Lifecycle differences intentionally stay with the callers:
- app.py wraps construction in a per-session st.session_state cache.
- main.py builds once per CLI process run.
"""
from langchain_google_genai import ChatGoogleGenerativeAI
from langchain.agents import create_agent

from tools.runtime_safety import Execution, RuntimeSafety
from tools.model_registry import DEFAULT_PROVIDER, PROVIDERS, ProviderConfigurationError, missing_key_message
from tools.document_summary import DOCUMENT_SUMMARY_PROMPT
from tools.weather import get_weather
from tools.db import (
    save_note,
    get_notes,
    update_note,
    add_event,
    list_events,
    update_event,
    search_notes,
    search_events,
)
from tools.email_tool import (
    draft_email,
    add_contact,
    ground_composed_reply,
    list_contacts,
    get_email_template,
)

AGENT_SYSTEM_PROMPT = (
    "You are Workflow Agent, AI Administrative Assistant. Use the user's language; be brief if asked. "
    "Answer the current request. With an ID and changes, propose the update directly. Propose every requested change. "
    "Propose writes for approval. No deletion or invented results. "
    "Start missing-detail replies with [needs-details] and unattempted actions with [operation]. "
    "For weather, copy the city from the user's message. "
    "Compose email text in chat or use draft_email for an app draft; leave unknowns blank or marked. "
    "Use supplied facts. Ask for missing document text. Never claim unselected attachments. Sending requires UI approval."
)


# Retain the Gemini label map for migration of older sessions.
MODEL_MAP = {label: model for model, label in PROVIDERS["gemini"].model_labels.items()}


def get_agent_tools():
    """Return tools available to both entry points."""
    return [
        get_weather,
        save_note,
        get_notes,
        update_note,
        add_event,
        list_events,
        update_event,
        search_notes,
        search_events,
        draft_email,
        add_contact,
        list_contacts,
        get_email_template,
    ]


def extract_clean_text(response, *, default="لا يوجد رد من النموذج", user_text=""):
    """Return only text blocks from the final model reply."""
    from langchain_core.messages import ToolMessage

    messages = response.get("messages") if isinstance(response, dict) else None
    message = messages[-1] if messages else response
    if isinstance(message, ToolMessage):
        return default
    content = message.get("content", message.get("text", "")) if isinstance(message, dict) else getattr(message, "content", message)
    markers = {"[earlier reply omitted]", "no application operation was verified for this answer"}

    def visible(text):
        value = text.strip()
        return ground_composed_reply(text, user_text) if value and value.strip("*` ").rstrip(".").casefold() not in markers else default

    if isinstance(content, str):
        return visible(content)
    if isinstance(content, list):
        parts = [
            block if isinstance(block, str) else block["text"]
            for block in content
            if isinstance(block, str) or (
                isinstance(block, dict) and block.get("type", "text") == "text" and isinstance(block.get("text"), str)
            )
        ]
        reply = "\n".join(parts).strip()
        return visible(reply)
    return default


def build_llm(model_id, api_key, temperature=None, *, provider=DEFAULT_PROVIDER):
    if model_id not in PROVIDERS[provider].model_labels:
        raise ProviderConfigurationError("Select a model offered by the configured provider.")
    if not api_key:
        raise ProviderConfigurationError(missing_key_message(provider))
    if provider == "groq":
        try:
            from langchain_groq import ChatGroq
        except ImportError:
            raise ProviderConfigurationError("The Groq client could not be loaded. Check the installed dependencies.") from None
        return ChatGroq(
            model=model_id, api_key=api_key, max_retries=0,
            temperature=0.2 if temperature is None else temperature,
        )
    # Gemini keeps its existing sampling defaults and SDK retry semantics.
    return ChatGoogleGenerativeAI(
        model=model_id,
        google_api_key=api_key,
        temperature=temperature,
        max_retries=1,  # google-genai counts the initial attempt
    )


def build_agent_executor(model_id, api_key, temperature=None, *, provider=DEFAULT_PROVIDER, document_summary=False):
    """Build a fresh agent executor (no caching here; callers own the lifecycle)."""
    return create_agent(
        build_llm(model_id, api_key, temperature, provider=provider), [] if document_summary else get_agent_tools(),
        system_prompt=DOCUMENT_SUMMARY_PROMPT if document_summary else AGENT_SYSTEM_PROMPT,
        middleware=[RuntimeSafety(provider, model_id, document_summary=document_summary)], context_schema=Execution,
    )
