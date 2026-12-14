# Portions of this file are adapted from [langgraph-interrupt-workflow-template](https://github.com/KirtiJha/langgraph-interrupt-workflow-template)
# Copyright (c) 2025 Kirti Jha
# Licensed under the MIT License (see THIRD_PARTY_LICENSES for full text)

"""Provider-agnostic LLM factory.

This template is intentionally LLM-agnostic. Pick any provider supported by
LangChain's ``init_chat_model`` (OpenAI, Anthropic, Google, Groq, Mistral,
IBM watsonx, Ollama, ...) by setting a couple of environment variables:

    LLM_MODEL=gpt-4o-mini            # any model id
    LLM_PROVIDER=openai              # optional, inferred from the model when omitted
    LLM_TEMPERATURE=0.7              # optional
    LLM_TIMEOUT=30                   # optional, seconds per attempt
    LLM_MAX_RETRIES=2                # optional, retries after the first attempt

If no provider credentials are configured, the template falls back to a small
built-in ``MockChatModel`` so it runs end-to-end (including token streaming)
with zero configuration. That makes the repo clone-and-run for newcomers.
"""

from __future__ import annotations

import logging
import os
import warnings
from typing import Any, List, Optional

from langchain.chat_models import init_chat_model
from langchain_core.callbacks import (
    AsyncCallbackManagerForLLMRun,
    CallbackManagerForLLMRun,
)
from langchain_core.language_models.chat_models import BaseChatModel
from langchain_core.messages import AIMessage, AIMessageChunk, BaseMessage
from langchain_core.outputs import ChatGeneration, ChatGenerationChunk, ChatResult

logger = logging.getLogger(__name__)

# CSA-28: when a structured (json_schema) call streams, langchain-openai serializes the parsed Pydantic object into a
# field typed `None` and Pydantic warns on every call. Harmless (the result is right); silence only that warning.
warnings.filterwarnings(
    "ignore",
    message=r"(?s)Pydantic serializer warnings:.*PydanticSerializationUnexpectedValue\(Expected `none`.*field_name='parsed'",
    category=UserWarning,
)

# Per-attempt timeout (seconds) and retries of a real LLM call (CSA-27); override with LLM_TIMEOUT/ LLM_MAX_RETRIES.
# Worst case per call ~ (1 + retries) * timeout plus backoff. Our calls take ~1-4 s (p90 ~3 s in Langfuse).
DEFAULT_LLM_TIMEOUT = 30.0
DEFAULT_LLM_MAX_RETRIES = 2

# API-key environment variables we recognise for auto-detection. When none of
# these (and no explicit model) are set, we use the mock model for a zero-config
# demo experience.
_KNOWN_PROVIDER_KEYS = (
    "OPENAI_API_KEY",
    "ANTHROPIC_API_KEY",
    "GOOGLE_API_KEY",
    "GROQ_API_KEY",
    "MISTRAL_API_KEY",
    "COHERE_API_KEY",
    "FIREWORKS_API_KEY",
    "TOGETHER_API_KEY",
    "WATSONX_API_KEY",
)


def _truthy(value: Optional[str]) -> bool:
    return (value or "").strip().lower() in ("1", "true", "yes", "on")


def _has_tool_result(messages: List[BaseMessage]) -> bool:
    return any(getattr(m, "type", None) == "tool" for m in messages)


def _last_human(messages: List[BaseMessage]) -> str:
    for msg in reversed(messages):
        if getattr(msg, "type", None) in ("human", "user"):
            return str(msg.content)
    return "the topic"


class MockChatModel(BaseChatModel):
    """A tiny offline chat model used when no provider is configured.

    It produces context-aware canned responses and supports streaming so the
    full workflow runs without API keys. When tools are bound (e.g. by
    ``create_agent``), it drives one tool call and then a final answer, so the
    agent engine — including human-in-the-loop tool approval — also works
    offline.
    """

    # Populated by ``bind_tools`` as a list of [tool_name, first_arg_name].
    tool_specs: list = []

    @property
    def _llm_type(self) -> str:
        return "mock-chat-model"

    def bind_tools(self, tools: Any, **kwargs: Any) -> "MockChatModel":
        specs: list = []
        for t in tools:
            name = getattr(t, "name", None) or (
                t.get("name") if isinstance(t, dict) else None
            )
            arg_names = list(getattr(t, "args", {}) or {})
            if name:
                specs.append([name, arg_names[0] if arg_names else "query"])
        return self.model_copy(update={"tool_specs": specs})

    def _tool_call_message(self, messages: List[BaseMessage]) -> Optional[dict]:
        """Return a single tool call to make, or None to answer directly."""
        if self.tool_specs and not _has_tool_result(messages):
            name, arg = self.tool_specs[0]
            return {"name": name, "args": {arg: _last_human(messages)}, "id": "mock_call_1"}
        return None

    @staticmethod
    def _canned_response(messages: List[BaseMessage]) -> str:
        human = ""
        for msg in reversed(messages):
            if msg.type in ("human", "user"):
                human = str(msg.content)
                break

        text = human.lower()
        if "synthesize" in text or "analyst" in text:
            return (
                "Synthesis: the findings converge on a clear picture. Key "
                "patterns, trade-offs, and a few caveats are highlighted below "
                "so you can act on them with confidence."
            )
        if "research query" in text or "research the current question" in text:
            return (
                "Finding A: a strong, well-supported result.\n"
                "Finding B: a useful nuance that refines the headline answer.\n"
                "Finding C: a practical implication worth keeping in mind."
            )
        return (
            "Here is a clear, structured answer to your question. (This is the "
            "built-in mock model — set LLM_MODEL and a provider API key to use a "
            "real LLM.)"
        )

    def _generate(
        self,
        messages: List[BaseMessage],
        stop: Optional[List[str]] = None,
        run_manager: Optional[CallbackManagerForLLMRun] = None,
        **kwargs: Any,
    ) -> ChatResult:
        tool_call = self._tool_call_message(messages)
        if tool_call:
            message = AIMessage(content="", tool_calls=[tool_call])
        else:
            message = AIMessage(content=self._canned_response(messages))
        return ChatResult(generations=[ChatGeneration(message=message)])

    async def _agenerate(
        self,
        messages: List[BaseMessage],
        stop: Optional[List[str]] = None,
        run_manager: Optional[AsyncCallbackManagerForLLMRun] = None,
        **kwargs: Any,
    ) -> ChatResult:
        return self._generate(messages, stop=stop, **kwargs)

    def _stream(
        self,
        messages: List[BaseMessage],
        stop: Optional[List[str]] = None,
        run_manager: Optional[CallbackManagerForLLMRun] = None,
        **kwargs: Any,
    ):
        import json

        tool_call = self._tool_call_message(messages)
        if tool_call:
            yield ChatGenerationChunk(
                message=AIMessageChunk(
                    content="",
                    tool_call_chunks=[
                        {
                            "name": tool_call["name"],
                            "args": json.dumps(tool_call["args"]),
                            "id": tool_call["id"],
                            "index": 0,
                        }
                    ],
                )
            )
            return
        for token in self._canned_response(messages).split(" "):
            chunk = ChatGenerationChunk(message=AIMessageChunk(content=token + " "))
            if run_manager:
                run_manager.on_llm_new_token(token + " ", chunk=chunk)
            yield chunk


def using_mock_llm() -> bool:
    """Return True when ``get_llm`` would return the built-in mock model."""
    if _truthy(os.getenv("USE_MOCK_LLM")):
        return True
    has_model = bool(os.getenv("LLM_MODEL"))
    has_key = any(os.getenv(key) for key in _KNOWN_PROVIDER_KEYS)
    return not has_model and not has_key


def get_llm(**overrides: Any) -> BaseChatModel:
    """Return a chat model based on environment configuration.

    Falls back to :class:`MockChatModel` when nothing is configured or when
    initialisation fails, so the template always runs.
    """
    if using_mock_llm():
        logger.info(
            "Using built-in MockChatModel (no LLM_MODEL/provider key configured). "
            "Set LLM_MODEL and a provider API key for real responses."
        )
        return MockChatModel()

    # `model`/`provider` are consumed here and passed to init_chat_model explicitly; leaving them in
    # `overrides` would pass `model` twice (positional + **params) -> TypeError -> silent mock fallback.
    overrides = dict(overrides)
    model = overrides.pop("model", None) or os.getenv("LLM_MODEL", "gpt-4o-mini")
    provider = overrides.pop("provider", None) or os.getenv("LLM_PROVIDER") or None
    params: dict[str, Any] = {
        "temperature": float(os.getenv("LLM_TEMPERATURE", "0.7")),
        # CSA-27: without these, the OpenAI SDK defaults apply: a 600 s read timeout and 2 retries, so one stalled
        # request could hold a chat turn for ~30 min. `timeout`/`max_retries` are LangChain standard chat-model
        # params; the SDK retries 408/409/429/5xx and connection errors with backoff, and logs each retry at INFO
        # ("Retrying request to /chat/completions in ... seconds").
        "timeout": float(os.getenv("LLM_TIMEOUT", str(DEFAULT_LLM_TIMEOUT))),
        "max_retries": int(os.getenv("LLM_MAX_RETRIES", str(DEFAULT_LLM_MAX_RETRIES))),
    }
    params.update(overrides)

    try:
        return init_chat_model(model, model_provider=provider, **params)
    except Exception as exc:  # pragma: no cover - defensive fallback
        logger.warning(
            "Failed to initialise model '%s' (%s); falling back to MockChatModel.",
            model,
            exc,
        )
        return MockChatModel()
