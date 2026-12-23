"""One place that talks to the AI model. DeepSeek if DEEPSEEK_API_KEY is set, otherwise Gemini if
GEMINI_API_KEY is set, otherwise no AI (keyword rules and templates are used instead).
Every call asks for JSON back, at a low temperature, so the code can check every field."""
from __future__ import annotations

import os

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


_RESOLVED: dict = {}        # retired model name -> the model actually used instead


def _version(name: str) -> tuple:
    import re
    return tuple(int(x) for x in re.findall(r"\d+", name.split("/")[-1])[:3]) or (0,)


def pick_model(names: list[str], want_lite: bool = False) -> str:
    """The newest Gemini Flash model that writes text. want_lite picks a Flash-Lite one when there is one."""
    bad = ("image", "tts", "audio", "live", "embed", "vision", "preview-tts", "native", "robotics", "computer")
    ok = [n.split("/")[-1] for n in names if "gemini" in n and "flash" in n and not any(b in n for b in bad)]
    lite = [n for n in ok if "lite" in n]
    full = [n for n in ok if "lite" not in n]
    pool = (lite or full) if want_lite else (full or lite)
    stable = [n for n in pool if "preview" not in n and "exp" not in n] or pool
    return max(stable, key=lambda n: (_version(n), -len(n))) if stable else ""


def list_models(key: str, session=None) -> list[str]:
    s = session or requests
    r = s.get("https://generativelanguage.googleapis.com/v1beta/models", headers={"x-goog-api-key": key},
              params={"pageSize": 200}, timeout=20)
    r.raise_for_status()
    return [m["name"] for m in r.json().get("models", []) if "generateContent" in m.get("supportedGenerationMethods", [])]


def gemini_json(prompt: str, key: str, model: str, session=None, timeout: float = 60):
    s = session or requests
    use = _RESOLVED.get(model, model)

    def call(m):
        return s.post(GEMINI_URL.format(model=m), headers={"x-goog-api-key": key, "Content-Type": "application/json"},
                      json={"contents": [{"parts": [{"text": prompt}]}],
                            "generationConfig": {"temperature": 0.1, "responseMimeType": "application/json"}},
                      timeout=timeout)
    r = call(use)
    if r.status_code == 404:                  # Google retired this model name: switch to the newest Flash it offers
        newer = pick_model(list_models(key, s), want_lite="lite" in model)
        if newer and newer != use:
            _RESOLVED[model] = newer
            r = call(newer)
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


def make_second_ask(keys: Keys):
    """The independent second reader for the disagreement score: a different, lighter model when there is one.
    If that model can't be used, it falls back to the main model (still a different prompt)."""
    if not keys.gemini:
        return make_ask(keys)
    second = os.environ.get("GEMINI_SECOND_MODEL", "").strip() or "gemini-2.5-flash-lite"
    state = {"model": second}

    def ask(prompt):
        try:
            return gemini_json(prompt, keys.gemini, state["model"])
        except Exception:
            if state["model"] == keys.gemini_model:
                raise
            state["model"] = keys.gemini_model
            return gemini_json(prompt, keys.gemini, state["model"])
    return ask
