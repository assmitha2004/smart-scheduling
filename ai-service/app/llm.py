"""One place that talks to an external LLM and returns validated structured output.

Providers (chosen at deploy time with AI_PROVIDER):
- "gemini"    : Google Gemini (has a free tier). Needs GEMINI_API_KEY.
- "anthropic" : Claude via the Anthropic SDK. Needs ANTHROPIC_API_KEY.
- anything else (default "rules"): no external calls; callers use the
  built-in rule-based parsers instead.

Every caller passes a Pydantic schema. The model's JSON is validated against
it; invalid output raises, and callers fall back to the rule-based path.
"""
from __future__ import annotations

import json
import logging
import os
import urllib.error
import urllib.request
from typing import TypeVar

from pydantic import BaseModel, ValidationError

log = logging.getLogger(__name__)
T = TypeVar("T", bound=BaseModel)

ANTHROPIC_MODEL = os.environ.get("ANTHROPIC_MODEL", "claude-opus-5-5")
GEMINI_MODEL = os.environ.get("GEMINI_MODEL", "gemini-3.5-flash-lite")
GEMINI_URL = "https://generativelanguage.googleapis.com/v1beta/models/{model}:generateContent"


class RefusedError(RuntimeError):
    pass


def provider() -> str | None:
    """The configured provider if it has credentials, else None."""
    name = os.environ.get("AI_PROVIDER", "rules").strip().lower()
    if name == "gemini" and os.environ.get("GEMINI_API_KEY"):
        return "gemini"
    if name == "anthropic" and (os.environ.get("ANTHROPIC_API_KEY") or os.environ.get("ANTHROPIC_AUTH_TOKEN")):
        return "anthropic"
    return None


def available() -> bool:
    return provider() is not None


def model_name() -> str | None:
    p = provider()
    return GEMINI_MODEL if p == "gemini" else ANTHROPIC_MODEL if p == "anthropic" else None


def _timeout() -> float:
    return float(os.environ.get("AI_TIMEOUT_SECONDS", os.environ.get("ANTHROPIC_TIMEOUT_SECONDS", "20")))


def structured(system: str, user: str, schema: type[T]) -> T:
    """Asks the configured model for JSON matching `schema`; raises on refusal or invalid output."""
    p = provider()
    if p == "gemini":
        return _gemini(system, user, schema)
    if p == "anthropic":
        return _anthropic(system, user, schema)
    raise RuntimeError("no AI provider configured")


# ---------- Anthropic ----------
_anthropic_client = None


def _anthropic(system: str, user: str, schema: type[T]) -> T:
    global _anthropic_client
    if _anthropic_client is None:
        import anthropic

        _anthropic_client = anthropic.Anthropic(timeout=_timeout(), max_retries=1)
    response = _anthropic_client.messages.parse(
        model=ANTHROPIC_MODEL,
        max_tokens=4000,
        system=system,
        messages=[{"role": "user", "content": user}],
        output_format=schema,
        output_config={"effort": "low"},
    )
    if response.stop_reason == "refusal":
        raise RefusedError("model declined the request")
    if response.parsed_output is None:
        raise ValueError("no structured output returned")
    return response.parsed_output


# ---------- Gemini ----------
def _post_json(url: str, body: dict, api_key: str) -> dict:
    req = urllib.request.Request(
        url,
        data=json.dumps(body).encode(),
        headers={"Content-Type": "application/json", "x-goog-api-key": api_key},
        method="POST",
    )
    with urllib.request.urlopen(req, timeout=_timeout()) as res:  # noqa: S310 - fixed https URL
        return json.loads(res.read())


def _gemini_text(data: dict) -> str:
    candidates = data.get("candidates") or []
    if not candidates:
        reason = (data.get("promptFeedback") or {}).get("blockReason")
        raise RefusedError(f"no answer from Gemini ({reason or 'empty'})")
    cand = candidates[0]
    if cand.get("finishReason") in {"SAFETY", "RECITATION", "PROHIBITED_CONTENT", "BLOCKLIST"}:
        raise RefusedError(f"Gemini stopped: {cand.get('finishReason')}")
    parts = (cand.get("content") or {}).get("parts") or []
    text = "".join(part.get("text", "") for part in parts if not part.get("thought"))
    if not text.strip():
        raise ValueError("empty Gemini response")
    return text


def _strip_fences(text: str) -> str:
    t = text.strip()
    if t.startswith("```"):
        t = t.split("\n", 1)[1] if "\n" in t else ""
        if t.rstrip().endswith("```"):
            t = t.rstrip()[:-3]
    return t.strip()


def _gemini(system: str, user: str, schema: type[T]) -> T:
    api_key = os.environ["GEMINI_API_KEY"]
    url = GEMINI_URL.format(model=GEMINI_MODEL)
    json_schema = schema.model_json_schema()
    instructions = (
        f"{system}\n\nReply with ONE JSON object only, no prose and no code fences. "
        f"It must validate against this JSON Schema:\n{json.dumps(json_schema)}"
    )
    contents = [{"role": "user", "parts": [{"text": user}]}]
    config: dict = {"responseMimeType": "application/json", "temperature": 0.2}
    if GEMINI_MODEL.startswith("gemini-2.5"):
        config["thinkingConfig"] = {"thinkingBudget": 0}  # fast and cheap; the schema does the heavy lifting

    last_error: Exception | None = None
    for attempt in range(2):  # one retry, telling the model what was wrong
        body = {"systemInstruction": {"parts": [{"text": instructions}]}, "contents": contents, "generationConfig": config}
        try:
            data = _post_json(url, body, api_key)
        except urllib.error.HTTPError as e:
            detail = e.read().decode(errors="replace")[:300]
            raise RuntimeError(f"Gemini HTTP {e.code}: {detail}") from e
        text = _gemini_text(data)
        try:
            return schema.model_validate_json(_strip_fences(text))
        except ValidationError as e:
            last_error = e
            log.info("Gemini output failed validation (attempt %d): %s", attempt + 1, e.errors()[:3])
            contents = contents + [
                {"role": "model", "parts": [{"text": text}]},
                {"role": "user", "parts": [{"text": f"That JSON was invalid: {str(e)[:800]}\nReply again with corrected JSON only."}]},
            ]
    raise ValueError(f"Gemini returned invalid output: {last_error}")
