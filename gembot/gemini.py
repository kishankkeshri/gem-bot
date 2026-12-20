"""Gemini for the pipeline: one model per task, answers as JSON, every token counted against a monthly cap.

The daily run has its own small client (extract_ai.py). Here nothing falls back to another model silently:
when the model is busy, refused or the cap is reached, the job waits and the owner is told why.
"""
from __future__ import annotations

import json
import os
from datetime import datetime, timezone

import requests

from gembot import store
from gembot.cases import Wait, log

API = "https://generativelanguage.googleapis.com/v1beta/models"
DEFAULT_CAP = 2_000_000       # tokens a month, input + thinking + output (GEMINI_MONTHLY_TOKENS)
MAX_OUTPUT = 32_000


class BadAnswer(RuntimeError):
    """Cut off, blocked or not the JSON asked for. Counts as a failed attempt."""


def deep_model() -> str:
    return os.environ.get("GEMINI_DEEP_MODEL") or "gemini-4-carbon"


def used_this_month() -> int:
    start = datetime.now(timezone.utc).strftime("%Y-%m-01T00:00:00Z")
    rows = store._req("GET", "bid_case_events", params={"kind": "eq.tokens", "created_at": f"gte.{start}", "select": "n:detail->total"})
    return sum(r["n"] or 0 for r in rows)


def _post(model: str, method: str, body: dict, timeout: int) -> dict:
    key = os.environ.get("GEMINI_DEEP_API_KEY") or os.environ.get("GEMINI_API_KEY")
    if not key:
        raise Wait("no Gemini key", 360, "🔑 There is no Gemini key in .env, so I can't read the bid documents yet.")
    try:
        r = requests.post(f"{API}/{model}:{method}", headers={"x-goog-api-key": key}, json=body, timeout=timeout)
    except requests.RequestException as e:
        raise Wait(f"Gemini unreachable ({e.__class__.__name__})", 10) from None
    if r.ok:
        return r.json()
    if r.status_code == 429:
        raise Wait("Gemini quota", 60, f"💳 Gemini refused {model}: quota or billing limit reached. Check billing for the key in "
                                       "Google AI Studio. I will try again every hour.")
    if r.status_code >= 500:
        raise Wait(f"Gemini busy ({r.status_code})", 10)
    raise BadAnswer(f"Gemini {r.status_code}: {r.json().get('error', {}).get('message', '')[:150]}")


def ask(case_id: int, model: str, parts: list, schema: dict, what: str, search: bool = False) -> dict:
    """-> {"answer": the JSON, "model": str, "tokens": int}. search = may look things up with Google."""
    contents = {"contents": [{"role": "user", "parts": parts}]}
    need = _post(model, "countTokens", contents, 120)["totalTokens"] + MAX_OUTPUT
    cap = int(os.environ.get("GEMINI_MONTHLY_TOKENS") or DEFAULT_CAP)
    used = used_this_month()
    if used + need > cap:
        raise Wait("monthly token cap", 720, f"🧮 This month's Gemini limit is reached ({used:,} of {cap:,} tokens used). Cases wait until "
                                             "next month, or until you raise GEMINI_MONTHLY_TOKENS in .env.")
    got = _post(model, "generateContent", dict(contents, generationConfig={
        "responseMimeType": "application/json", "responseSchema": schema, "maxOutputTokens": MAX_OUTPUT}, **({"tools": [{"google_search": {}}]} if search else {})), 600)
    total = got.get("usageMetadata", {}).get("totalTokenCount", 0)
    log(case_id, "tokens", total=total, model=model, what=what)  # before parsing: a useless answer is billed too
    first = (got.get("candidates") or [{}])[0]
    if first.get("finishReason") != "STOP":
        raise BadAnswer(f"Gemini stopped early ({first.get('finishReason') or 'no answer'})")
    try:
        answer = json.loads("".join(p.get("text", "") for p in first["content"]["parts"] if not p.get("thought")))
    except (KeyError, ValueError):
        raise BadAnswer("Gemini did not return valid JSON") from None
    return {"answer": answer, "model": model, "tokens": total}
