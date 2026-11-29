

import os
import json
import requests
from typing import List, Optional

GEMINI_API_KEY = os.environ.get("GEMINI_API_KEY", "")
GEMINI_MODEL = os.environ.get("GEMINI_MODEL", "gemini-2.5-flash")

ANTHROPIC_API_KEY = os.environ.get("ANTHROPIC_API_KEY", "")
ANTHROPIC_MODEL = os.environ.get("ANTHROPIC_MODEL", "claude-sonnet-4-20250514")

OPENAI_API_KEY = os.environ.get("OPENAI_API_KEY", "")
OPENAI_MODEL = os.environ.get("OPENAI_MODEL", "gpt-6.1-terra")
OPENAI_BASE_URL = os.environ.get("OPENAI_BASE_URL", "https://api.openai.com/v1").rstrip("/")

BEDROCK_REGION = os.environ.get("BEDROCK_REGION", "us-east-1")
MODEL_ID = os.environ.get("MODEL_ID", "us.anthropic.claude-sonnet-4-20250514-v1:0")

LLM_PROVIDER = os.environ.get(
    "LLM_PROVIDER",
    "gemini" if GEMINI_API_KEY else
    ("anthropic" if ANTHROPIC_API_KEY else
     ("openai" if OPENAI_API_KEY else "bedrock"))
)

_bedrock_client = None

def get_bedrock_client():
    """Gets or creates the Bedrock client."""
    global _bedrock_client
    if _bedrock_client is None:
        import boto3
        _bedrock_client = boto3.client(
            "bedrock-runtime",
            region_name=BEDROCK_REGION
        )
    return _bedrock_client


def _gemini_generation_config(temperature: float, max_tokens: int) -> dict:
    """generationConfig for a raw Gemini call, with the thinking budget.

    Shares one rule with the graph's adapter so the two Gemini clients in this
    repo cannot drift: thinking off on flash (0 is legal there), nothing sent
    on other models (2.5-pro rejects 0), GEMINI_THINKING_BUDGET overrides.
    """
    cfg = {"temperature": temperature, "maxOutputTokens": max_tokens}
    try:
        from agent.graph.gemini_adapter import _thinking_budget_for, _thinking_level_for
        budget = _thinking_budget_for(GEMINI_MODEL)
        level = _thinking_level_for(GEMINI_MODEL)
    except Exception:
        budget, level = None, None
    if budget is not None:
        cfg["thinkingConfig"] = {"thinkingBudget": budget}
    elif level:
        # Gemini 3+: thinkingBudget=0 is a 400 there; thinkingLevel is the dial.
        cfg["thinkingConfig"] = {"thinkingLevel": level}
    return cfg


def _call_gemini(
    system_prompt: str,
    messages: list,
    temperature: float,
    max_tokens: int
) -> str:
    """Calls Gemini via the Google AI API."""
    contents = []
    for msg in messages:
        role = msg.get("role", "user")
        content = msg.get("content", "")
        gemini_role = "model" if role == "assistant" else "user"
        if isinstance(content, str):
            text = content
        elif isinstance(content, list):
            text = " ".join(b.get("text", "") for b in content if "text" in b)
        else:
            text = str(content)
        contents.append({"role": gemini_role, "parts": [{"text": text}]})

    response = requests.post(
        f"https://generativelanguage.googleapis.com/v1beta/models/{GEMINI_MODEL}:generateContent",
        # Key in a header: in the URL it ends up in exception text and logs.
        headers={"content-type": "application/json", "x-goog-api-key": GEMINI_API_KEY},
        json={
            "system_instruction": {"parts": [{"text": system_prompt}]},
            "contents": contents,
            "generationConfig": _gemini_generation_config(temperature, max_tokens)
        },
        timeout=120
    )

    if response.status_code != 200:
        raise Exception(f"Gemini API error {response.status_code}: {response.text}")

    data = response.json()
    candidates = data.get("candidates", [])
    if not candidates:
        raise Exception("Gemini returned no candidates")

    # Same accounting as the graph's adapter. This path had none of it: a
    # response cut short by the thinking budget came back as an EMPTY STRING
    # and went straight into extract_json_from_response(), so the caller saw
    # "no JSON" instead of "the model ran out of room". document_parser calls
    # this with max_tokens=2048, which is the tightest budget in the repo.
    finish = (candidates[0] or {}).get("finishReason", "")
    usage = data.get("usageMetadata") or {}
    thoughts = usage.get("thoughtsTokenCount", 0)
    parts = candidates[0].get("content", {}).get("parts", [])
    text_parts = [p.get("text", "") for p in parts if "text" in p]
    text = "\n".join(text_parts)

    if finish == "MAX_TOKENS" or not text:
        note = (f" It spent {thoughts} of its {max_tokens} output tokens on "
                f"THINKING first (Gemini 2.5 thinks by default and those tokens "
                f"come out of maxOutputTokens)." if thoughts else "")
        raise Exception(
            f"Gemini returned no usable text (finishReason={finish!r}).{note}"
            f" First 200 chars: {text[:200]!r}")

    return text


def _call_anthropic(
    system_prompt: str,
    messages: list,
    temperature: float,
    max_tokens: int
) -> str:
    """Calls Claude via the Anthropic API directly."""
    api_messages = []
    for msg in messages:
        role = msg.get("role", "user")
        content = msg.get("content", "")
        if isinstance(content, str):
            api_messages.append({"role": role, "content": content})
        elif isinstance(content, list):
            text = " ".join(b.get("text", "") for b in content if "text" in b)
            api_messages.append({"role": role, "content": text})

    response = requests.post(
        "https://api.anthropic.com/v1/messages",
        headers={
            "x-api-key": ANTHROPIC_API_KEY,
            "anthropic-version": "2023-06-01",
            "content-type": "application/json"
        },
        json={
            "model": ANTHROPIC_MODEL,
            "max_tokens": max_tokens,
            "temperature": temperature,
            "system": system_prompt,
            "messages": api_messages
        },
        timeout=120
    )

    if response.status_code != 200:
        raise Exception(f"Anthropic API error {response.status_code}: {response.text}")

    data = response.json()
    text_parts = []
    for block in data.get("content", []):
        if block.get("type") == "text":
            text_parts.append(block["text"])
    return "\n".join(text_parts)


def _call_openai(
    system_prompt: str,
    messages: list,
    temperature: float,
    max_tokens: int
) -> str:
    """Calls OpenAI via /v1/chat/completions (raw HTTP, no SDK).

    Mirrors agent/graph/openai_adapter.py: reasoning models reject
    `temperature`, so on that 400 the call is retried once without it;
    reasoning tokens come out of max_completion_tokens, so a `length`
    finish is reported as such instead of handing the caller an empty or
    half-written answer.
    """
    api_messages = [{"role": "system", "content": system_prompt}]
    for msg in messages:
        role = msg.get("role", "user")
        content = msg.get("content", "")
        if isinstance(content, str):
            text = content
        elif isinstance(content, list):
            text = " ".join(b.get("text", "") for b in content if "text" in b)
        else:
            text = str(content)
        api_messages.append({"role": role, "content": text})

    body = {
        "model": OPENAI_MODEL,
        "messages": api_messages,
        "max_completion_tokens": max_tokens,
        "temperature": temperature,
    }
    effort = os.environ.get("OPENAI_REASONING_EFFORT", "").strip().lower()
    if effort:
        body["reasoning_effort"] = effort
    headers = {"Authorization": f"Bearer {OPENAI_API_KEY}", "content-type": "application/json"}
    url = f"{OPENAI_BASE_URL}/chat/completions"

    response = requests.post(url, headers=headers, json=body, timeout=120)
    if response.status_code == 400 and "temperature" in response.text.lower():
        body.pop("temperature", None)
        response = requests.post(url, headers=headers, json=body, timeout=120)
    if response.status_code != 200:
        raise Exception(f"OpenAI API error {response.status_code}: {response.text}")

    data = response.json()
    choices = data.get("choices") or []
    if not choices:
        raise Exception("OpenAI returned no choices")
    choice = choices[0] or {}
    msg = choice.get("message") or {}
    text = msg.get("content") or ""
    finish = choice.get("finish_reason", "")
    reasoning = ((data.get("usage") or {}).get("completion_tokens_details") or {}).get("reasoning_tokens", 0)
    if msg.get("refusal"):
        raise Exception(f"OpenAI refused the request: {str(msg['refusal'])[:300]}")
    if finish == "length" or not text.strip():
        raise Exception(
            f"OpenAI returned no usable text (finish_reason={finish!r}). It spent "
            f"{reasoning} of its {max_tokens} output tokens on reasoning. "
            f"First 200 chars: {text[:200]!r}")
    return text


def _call_bedrock(
    system_prompt: str,
    messages: list,
    temperature: float,
    max_tokens: int
) -> str:
    """Calls Claude via the Bedrock Converse API."""
    client = get_bedrock_client()

    response = client.converse(
        modelId=MODEL_ID,
        system=[{"text": system_prompt}],
        messages=messages,
        inferenceConfig={
            "maxTokens": max_tokens,
            "temperature": temperature
        }
    )

    output = response.get("output", {}).get("message", {})
    content_blocks = output.get("content", [])

    text_parts = []
    for block in content_blocks:
        if "text" in block:
            text_parts.append(block["text"])
    return "\n".join(text_parts)


def call_llm(
    system_prompt: str,
    user_message: str,
    history: Optional[List[dict]] = None,
    temperature: float = 0.3,
    max_tokens: int = 4096
) -> str:
    """
    Calls the provider selected by LLM_PROVIDER: gemini | anthropic | openai | bedrock.
    Auto-selection when unset: gemini if GEMINI_API_KEY, else anthropic if
    ANTHROPIC_API_KEY, else openai if OPENAI_API_KEY, else Bedrock.
    """
    messages = []

    if history:
        for msg in history:
            role = msg.get("role", "user")
            content = msg.get("content", "")
            if isinstance(content, str):
                messages.append({
                    "role": role,
                    "content": [{"text": content}]
                })

    messages.append({
        "role": "user",
        "content": [{"text": user_message}]
    })

    try:
        if LLM_PROVIDER == "gemini":
            print(f"[LLM] Using Gemini ({GEMINI_MODEL})")
            return _call_gemini(system_prompt, messages, temperature, max_tokens)
        elif LLM_PROVIDER == "anthropic":
            print(f"[LLM] Using Anthropic API directly ({ANTHROPIC_MODEL})")
            return _call_anthropic(system_prompt, messages, temperature, max_tokens)
        elif LLM_PROVIDER == "openai":
            print(f"[LLM] Using OpenAI ({OPENAI_MODEL})")
            return _call_openai(system_prompt, messages, temperature, max_tokens)
        else:
            print(f"[LLM] Using Bedrock ({MODEL_ID})")
            return _call_bedrock(system_prompt, messages, temperature, max_tokens)
    except Exception as e:
        print(f"[LLM] Error with {LLM_PROVIDER}: {str(e)}")
        raise


def extract_json_from_response(response: str) -> Optional[dict]:
    """
    Extracts JSON from an LLM response.
    The LLM may return raw JSON or JSON embedded in text.

    Args:
        response: LLM response

    Returns:
        dict, or None if it cannot be parsed
    """
    try:
        return json.loads(response)
    except json.JSONDecodeError:
        pass
    
    import re
    
    json_match = re.search(r'```(?:json)?\s*([\s\S]*?)\s*```', response)
    if json_match:
        try:
            return json.loads(json_match.group(1))
        except json.JSONDecodeError:
            pass
    
    brace_match = re.search(r'\{[\s\S]*\}', response)
    if brace_match:
        try:
            return json.loads(brace_match.group(0))
        except json.JSONDecodeError:
            pass

    # The three `pass` above are a cascade of parsing strategies, not swallowed
    # errors: each one means "try the next". Arriving HERE does mean something
    # went wrong -- the model answered with something no strategy could read --
    # and the caller only sees None. Worth one line.
    try:
        from agent import obs
        obs.warn("llm_json_unparseable", length=len(response or ""),
                 head=(response or "")[:200])
    except Exception:
        pass
    return None