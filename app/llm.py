"""LLM access: several free-tier models in a row, each with its own quota.

Groq and Gemini both speak the OpenAI chat format, so one small client covers them.
"""

import json
import logging
import re
import time
from collections.abc import Callable
from dataclasses import dataclass

import httpx

from app.config import get_settings

log = logging.getLogger(__name__)


class LLMUnavailable(Exception):
    """Every configured model is rate limited, down or unconfigured. Try again later."""


@dataclass
class Provider:
    base_url: str
    api_key: str
    model: str


def providers() -> list[Provider]:
    s = get_settings()
    chain = []
    if s.groq_api_key:
        chain.append(Provider(s.groq_base_url, s.groq_api_key, s.groq_model))
    if s.gemini_api_key:
        chain.append(Provider(s.gemini_base_url, s.gemini_api_key, s.gemini_model))
    if s.groq_api_key and s.groq_fallback_model:
        chain.append(Provider(s.groq_base_url, s.groq_api_key, s.groq_fallback_model))
    return chain


def _retry_after(response: httpx.Response) -> float:
    try:
        return float(response.headers.get("retry-after", ""))
    except ValueError:
        return 30.0


def _call(provider: Provider, system: str, user: str, schema: dict) -> str:
    response = httpx.post(
        f"{provider.base_url}/chat/completions",
        headers={"Authorization": f"Bearer {provider.api_key}"},
        json={
            "model": provider.model,
            "messages": [
                {"role": "system", "content": system},
                {"role": "user", "content": user},
            ],
            "temperature": 0.2,
            "reasoning_effort": "low",
            "max_completion_tokens": 3000,
            "response_format": {
                "type": "json_schema",
                "json_schema": {"name": "verdict", "strict": True, "schema": schema},
            },
        },
        timeout=90,
    )
    response.raise_for_status()
    content = response.json()["choices"][0]["message"]["content"] or ""
    return re.sub(r"^```(?:json)?\s*|\s*```$", "", content.strip())


def complete[T](system: str, user: str, schema: dict, parse: Callable[[dict], T]) -> tuple[T, str]:
    """Return (parsed answer, model name). Falls through the chain; waits out one short limit."""
    chain = providers()
    if not chain:
        raise LLMUnavailable("no LLM key configured")
    errors: list[str] = []
    for round_number in range(2):
        waits = []
        for provider in chain:
            try:
                return parse(json.loads(_call(provider, system, user, schema))), provider.model
            except httpx.HTTPStatusError as exc:
                errors.append(f"{provider.model}: HTTP {exc.response.status_code}")
                if exc.response.status_code == 429:
                    waits.append(_retry_after(exc.response))
            except (httpx.TransportError, ValueError, KeyError, IndexError, TypeError) as exc:
                # ValueError covers bad JSON and answers that fail schema validation.
                errors.append(f"{provider.model}: {type(exc).__name__}")
            log.warning("LLM attempt failed: %s", errors[-1])
        if round_number == 0:
            wait = min(waits, default=2.0)
            if wait > get_settings().llm_max_wait_seconds:
                break  # a daily limit, not a per-minute one
            time.sleep(wait + 0.5)
    raise LLMUnavailable("; ".join(errors[-len(chain) :]))
