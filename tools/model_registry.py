"""Provider credentials and the models available to both agent entry points."""

import os
from typing import NamedTuple


class ProviderSpec(NamedTuple):
    label: str
    key_name: str
    default_model: str
    model_labels: dict[str, str]
    parallel_tool_models: frozenset[str] = frozenset()


DEFAULT_PROVIDER = "groq"
PROVIDERS = {
    "gemini": ProviderSpec(
        "Gemini", "GEMINI_API_KEY", "gemini-3.6-flash", {
            "gemini-3.5-flash-lite": "3.5 Flash-Lite (أسرع الإجابات)",
            "gemini-3.6-flash": "3.6 Flash (مساعدة متكاملة)",
            "gemini-3.1-pro": "3.1 Pro (الاستدلال المتقدم)",
        },
    ),
    "groq": ProviderSpec(
        "Groq", "GROQ_API_KEY", "qwen/qwen3.8-27b", {
            "openai/gpt-oss-120b": "GPT-OSS 120B",
            "qwen/qwen3.8-27b": "Qwen 3.8 27B",
            "openai/gpt-oss-20b": "GPT-OSS 20B",
        }, frozenset({"qwen/qwen3.8-27b"}),
    ),
}


class ProviderConfigurationError(RuntimeError):
    """A user-safe reason model initialization is unavailable."""


def provider_key(provider):
    return os.getenv(PROVIDERS[provider].key_name, "").strip()


def missing_key_message(provider):
    spec = PROVIDERS[provider]
    return f"{spec.label} is not configured. Set {spec.key_name} and submit again."
