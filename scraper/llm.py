"""One place that talks to the AI model. DeepSeek if DEEPSEEK_API_KEY is set, otherwise Gemini if
GEMINI_API_KEY is set, otherwise no AI (keyword rules and templates are used instead).
Every call asks for JSON back, at a low temperature, so the code can check every field."""
from __future__ import annotations

import json
import re

import requests

from .config import Keys

GEMINI_URL = "https://generativelanguage.googleapis.com/v1beta/models/{model}:generateContent"
DEEPSEEK_URL = "https://api.deepseek.com/chat/completions"


def _json(text: str):
    text = (text or "").strip()
    m = re.search(r"```(?:json)?\s*(.*?)```", text, re.S)          # tolerate fenced answers
    return json.loads(m.group(1) if m else text)


def gemini_json(prompt: str, key: str, model: str, session=None, timeout: float = 60):
    s = session or requests
    r = s.post(GEMINI_URL.format(model=model), headers={"x-goog-api-key": key, "Content-Type": "application/json"},
               json={"contents": [{"parts": [{"text": prompt}]}],
                     "generationConfig": {"temperature": 0.1, "responseMimeType": "application/json"}},
               timeout=timeout)
    r.raise_for_status()
    return _json(r.json()["candidates"][0]["content"]["parts"][0]["text"])


def deepseek_json(prompt: str, key: str, model: str = "deepseek-chat", session=None, timeout: float = 60):
    s = session or requests
    r = s.post(DEEPSEEK_URL, headers={"Authorization": f"Bearer {key}", "Content-Type": "application/json"},
               json={"model": model, "temperature": 0.1, "response_format": {"type": "json_object"},
                     "messages": [{"role": "system", "content": "Reply with one JSON object only."},
                                  {"role": "user", "content": prompt}]},
               timeout=timeout)
    r.raise_for_status()
    return _json(r.json()["choices"][0]["message"]["content"])


def provider(keys: Keys) -> str:
    return "deepseek" if keys.deepseek else "gemini" if keys.gemini else ""


def make_ask(keys: Keys):
    """`ask(prompt) -> dict`, or None when no key is set."""
    if keys.deepseek:
        return lambda prompt: deepseek_json(prompt, keys.deepseek, keys.deepseek_model)
    if keys.gemini:
        return lambda prompt: gemini_json(prompt, keys.gemini, keys.gemini_model)
    return None
