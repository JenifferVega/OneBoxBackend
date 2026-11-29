"""LangChain-compatible adapter for the OpenAI API over direct HTTP.

Same contract as gemini_adapter.ChatGeminiHTTP and ollama_adapter.ChatOllamaCloud
-- the only interface the graph uses: .invoke(messages) -> AIMessage,
.with_structured_output(PydanticModel), .with_fallbacks() (inherited).
No extra package (no `openai`, no `langchain-openai`): /v1/chat/completions is
one POST, and `response_format={"type": "json_schema"}` constrains the answer
to a JSON schema.

Configuration (.env):
    OPENAI_API_KEY            required
    OPENAI_MODEL              default model when a route says just "openai"
    OPENAI_BASE_URL           default https://api.openai.com/v1. Any
                              OpenAI-compatible endpoint works (Azure-style
                              gateways, OpenRouter, vLLM...).
    OPENAI_REASONING_EFFORT   optional: none | minimal | low | medium | high.
                              Unset = the model's default. Reasoning tokens are
                              billed as output and come out of max_tokens, so a
                              lower effort is both cheaper and safer for the
                              planner's long JSON answers.
    OPENAI_STRICT_SCHEMA      on | off (default off). `strict: true` makes the
                              API guarantee the schema, but it demands every
                              property be required and additionalProperties
                              false, which the planner's open `params` object
                              cannot satisfy. Off = schema-guided JSON, then
                              Pydantic validation on our side (same as Ollama).

Model strings: NODE_LLM_<NODE>=openai:<model>, e.g.
    NODE_LLM_NARRATOR=openai:gpt-6-luna
"""
from __future__ import annotations

import json
import os
import re
from typing import Any, List, Optional, Type

import requests
from langchain_core.language_models.chat_models import BaseChatModel
from langchain_core.messages import AIMessage, BaseMessage, SystemMessage
from langchain_core.outputs import ChatGeneration, ChatResult
from langchain_core.runnables import Runnable, RunnableLambda
from pydantic import BaseModel, Field

OPENAI_BASE_URL = os.environ.get("OPENAI_BASE_URL", "https://api.openai.com/v1").rstrip("/")


def _messages(messages: List[BaseMessage]) -> list:
    out = []
    for m in messages:
        role = ("system" if isinstance(m, SystemMessage) else
                "assistant" if isinstance(m, AIMessage) else "user")
        out.append({"role": role, "content": str(m.content)})
    return out


def _schema_for_openai(raw: dict, strict: bool) -> dict:
    """Inline $refs and drop metadata. With strict=True also apply the two
    rules OpenAI's strict mode enforces (all properties required, no
    additional properties) -- which changes the schema's meaning for
    optional fields, hence off by default."""
    from agent.graph.gemini_adapter import _resolve_refs
    defs = raw.get("$defs") or raw.get("definitions") or {}
    resolved = _resolve_refs(raw, defs)

    def clean(s):
        if isinstance(s, dict):
            out = {k: clean(v) for k, v in s.items()
                   if k not in ("title", "$defs", "definitions", "default")}
            if strict and out.get("type") == "object" and "properties" in out:
                out["required"] = list(out["properties"].keys())
                out["additionalProperties"] = False
            return out
        if isinstance(s, list):
            return [clean(v) for v in s]
        return s
    return clean(resolved)


def _reasoning_effort() -> Optional[str]:
    v = os.environ.get("OPENAI_REASONING_EFFORT", "").strip().lower()
    return v or None


def _strict_schema() -> bool:
    return os.environ.get("OPENAI_STRICT_SCHEMA", "").strip().lower() in ("on", "1", "true", "yes")


class ChatOpenAIHTTP(BaseChatModel):
    """Chat model that talks to OpenAI's /v1/chat/completions."""

    model: str = "gpt-6.1-terra"
    api_key: str = ""
    base_url: str = OPENAI_BASE_URL
    temperature: float = 0.2
    max_tokens: int = 8192
    timeout: int = 120
    response_schema: Optional[dict] = Field(default=None)
    schema_name: str = "response"
    # Reasoning models reject `temperature` (400: "Unsupported parameter").
    # We do not keep a list of which models do -- it changes every release --
    # we send it, and on that exact 400 we retry once without it and remember.
    send_temperature: bool = True

    model_config = {"arbitrary_types_allowed": True}

    @property
    def _llm_type(self) -> str:
        return "openai"

    def _body(self, messages: List[BaseMessage]) -> dict:
        body: dict = {
            "model": self.model,
            "messages": _messages(messages),
            "max_completion_tokens": self.max_tokens,
        }
        if self.send_temperature:
            body["temperature"] = self.temperature
        if self.response_schema:
            body["response_format"] = {
                "type": "json_schema",
                "json_schema": {"name": re.sub(r"[^A-Za-z0-9_-]", "_", self.schema_name)[:64],
                                "schema": self.response_schema,
                                "strict": _strict_schema()},
            }
        effort = _reasoning_effort()
        if effort:
            body["reasoning_effort"] = effort
        return body

    def _post(self, body: dict) -> requests.Response:
        headers = {"Authorization": f"Bearer {self.api_key}", "content-type": "application/json"}
        try:
            return requests.post(f"{self.base_url}/chat/completions", headers=headers,
                                 json=body, timeout=self.timeout)
        except requests.RequestException as e:
            raise RuntimeError(f"OpenAI HTTP request failed: {e}") from e

    def _generate(self, messages: List[BaseMessage], stop: Optional[List[str]] = None,
                  run_manager: Any = None, **kwargs: Any) -> ChatResult:
        from agent import obs
        try:
            obs.log("llm_call", provider="openai", model=self.model,
                    structured=bool(self.response_schema))
        except Exception:
            pass
        if not self.api_key:
            raise RuntimeError("OPENAI_API_KEY is not configured")

        body = self._body(messages)
        resp = self._post(body)
        if (resp.status_code == 400 and "temperature" in body
                and "temperature" in resp.text.lower()):
            # Reasoning model: drop the parameter for good on this instance.
            print(f"   [OPENAI] {self.model} rejects `temperature`; retrying without it")
            object.__setattr__(self, "send_temperature", False)
            body.pop("temperature", None)
            resp = self._post(body)
        if resp.status_code != 200:
            raise RuntimeError(f"OpenAI API {resp.status_code}: {resp.text[:500]}")

        data = resp.json()
        choices = data.get("choices") or []
        if not choices:
            raise RuntimeError(f"OpenAI returned no choices: {str(data)[:300]}")
        choice = choices[0] or {}
        msg = choice.get("message") or {}
        text = msg.get("content") or ""
        finish = choice.get("finish_reason", "")
        usage = data.get("usage") or {}
        details = usage.get("completion_tokens_details") or {}
        try:
            obs.log("llm_response", provider="openai", model=self.model,
                    finish_reason=finish,
                    prompt_tokens=usage.get("prompt_tokens", 0),
                    output_tokens=usage.get("completion_tokens", 0),
                    reasoning_tokens=details.get("reasoning_tokens", 0),
                    chars=len(text))
        except Exception:
            pass

        if msg.get("refusal"):
            raise RuntimeError(f"OpenAI refused the request: {str(msg['refusal'])[:300]}")
        if finish == "length":
            # Same rule as Gemini and Ollama: a truncated structured answer is
            # not an answer. Reasoning tokens share max_completion_tokens, so
            # the number is reported -- it is the usual cause.
            print(f"   [OPENAI] TRUNCATED (finish_reason=length) after {len(text)} chars, "
                  f"reasoning_tokens={details.get('reasoning_tokens', 0)}, "
                  f"max_completion_tokens={self.max_tokens}, model={self.model}")
            raise RuntimeError(
                f"OpenAI stopped at the token limit ({self.max_tokens}): the response is "
                f"truncated. Reasoning tokens: {details.get('reasoning_tokens', 0)}. "
                f"First 200 chars: {text[:200]!r}")
        if not text.strip():
            raise RuntimeError(f"OpenAI returned empty content (finish_reason={finish!r}). "
                               f"Reasoning tokens: {details.get('reasoning_tokens', 0)}")
        return ChatResult(generations=[ChatGeneration(message=AIMessage(content=text))])

    def with_structured_output(self, schema: Type[BaseModel], **kwargs: Any) -> Runnable:
        if not (isinstance(schema, type) and issubclass(schema, BaseModel)):
            raise ValueError("ChatOpenAIHTTP.with_structured_output only accepts Pydantic models")
        constrained = ChatOpenAIHTTP(
            model=self.model, api_key=self.api_key, base_url=self.base_url,
            temperature=self.temperature, max_tokens=self.max_tokens, timeout=self.timeout,
            send_temperature=self.send_temperature,
            response_schema=_schema_for_openai(schema.model_json_schema(), _strict_schema()),
            schema_name=schema.__name__)

        def _parse(message: AIMessage) -> BaseModel:
            text = str(message.content).strip()
            if text.startswith("```"):
                text = text.strip("`")
                text = text[text.find("{"):] if "{" in text else text
            try:
                return schema(**json.loads(text))
            except Exception as e:
                raise RuntimeError(f"OpenAI structured output did not match the schema: "
                                   f"{type(e).__name__}: {str(e)[:200]}. Head: {text[:200]!r}") from e
        return constrained | RunnableLambda(_parse)
