"""
Unified LLM Router & Grounding Sanitizer for RobinHood AI.

Supports:
  - local Ollama ("ollama")
  - OpenAI-compatible endpoints ("openai_compatible": Modal, HF Inference, vLLM, RunPod, Groq)
  - Google Gemini ("gemini")
  - Deterministic Agmarknet ML fallback ("local_only" or automatic safety net in "auto" mode)

Every crop/deal query is enriched with verified Agmarknet benchmarks + MSP floors,
and LLM text outputs are audited and grounded so contradictory trends, hallucinated
mandi names, or conflicting counter-offer numbers cannot reach the user.
"""

from __future__ import annotations

import base64
import json
import logging
import os
import re
from typing import Any

import httpx
from google import genai
from google.genai import types

from app.config import settings
from app.models.schemas import (
    AnalyzeResponse,
    ChatMessage,
    MarketComparison,
    NegotiateResponse,
)
from app.prompts.negotiation import (
    CONTRACT_ANALYSIS_PROMPT,
    build_system_prompt,
    build_user_message,
)
from app.services.market_price_service import market_price_service

logger = logging.getLogger(__name__)

_gemini_client: genai.Client | None = None
if settings.gemini_api_key:
    _gemini_client = genai.Client(api_key=settings.gemini_api_key)

# Common prompt-leakage tokens or known hallucinated phrases from small SFT models
_BANNED_FILLER_PATTERNS = (
    r"stable economic conditions",
    r"narsapuram",
    r"2,680",
    r"clause 8\.2",
)


def _extract_json_object(raw_text: str) -> dict[str, Any]:
    """Parse JSON from model text, handling markdown code fences if present."""
    cleaned = raw_text.strip()
    if cleaned.startswith("```"):
        cleaned = re.sub(r"^```(?:json)?\s*", "", cleaned)
        cleaned = re.sub(r"\s*```$", "", cleaned)
    try:
        return json.loads(cleaned)
    except json.JSONDecodeError:
        match = re.search(r"\{.*\}", cleaned, flags=re.DOTALL)
        if match:
            return json.loads(match.group(0))
        raise


def _has_contradiction(
    line: str,
    ml_analysis: dict[str, Any],
    source_text: str,
    known_states: set[str],
    known_districts: set[str],
) -> bool:
    """Detect trend contradictions, hallucinated prices, unmentioned mandis, or prompt leakage."""
    low = line.lower()
    src_low = source_text.lower()

    for pat in _BANNED_FILLER_PATTERNS:
        if re.search(pat, low) and not re.search(pat, src_low):
            return True

    # 1. Trend contradiction check
    actual_trend = ml_analysis["trend"]
    if actual_trend == "falling" and re.search(r"\b(rising|upward|increasing|badhega)\b", low):
        return True
    if actual_trend == "rising" and re.search(r"\b(falling|downward|decreasing|neeche|gir raha)\b", low):
        return True
    if actual_trend == "stable" and re.search(r"\b(sharp(?:ly)? rising|sharp(?:ly)? falling)\b", low):
        return True

    # 2. Unmentioned state/district hallucination check
    allowed_locs = {ml_analysis["state"].lower()}
    if ml_analysis.get("district"):
        allowed_locs.add(ml_analysis["district"].lower())
    for st in known_states:
        if st not in allowed_locs and re.search(rf"\b{re.escape(st)}\b", low) and not re.search(rf"\b{re.escape(st)}\b", src_low):
            return True
    for dist in known_districts:
        if dist not in allowed_locs and re.search(rf"\b{re.escape(dist)}\b", low) and not re.search(rf"\b{re.escape(dist)}\b", src_low):
            return True

    # 3. Currency / price hallucination check (allow verified values + numbers present in user input)
    allowed_nums = {
        ml_analysis["market_price"],
        ml_analysis["p25_price"],
        ml_analysis["p75_price"],
        ml_analysis["bridge_price"],
        ml_analysis["suggested_price"],
        ml_analysis["fair_low"],
        ml_analysis["fair_high"],
    }
    if ml_analysis.get("msp_price") is not None:
        allowed_nums.add(ml_analysis["msp_price"])
    if ml_analysis.get("offered_price") is not None:
        allowed_nums.add(ml_analysis["offered_price"])
    for m in re.finditer(r"\b([0-9][0-9,]*(?:\.[0-9]+)?)\b", src_low):
        try:
            allowed_nums.add(float(m.group(1).replace(",", "")))
        except ValueError:
            pass

    for m in re.finditer(r"(?:rs\.?|inr|₹)\s*([0-9][0-9,]*(?:\.[0-9]+)?)|([0-9],[0-9]{3}(?:\.[0-9]+)?)", low):
        raw_num = (m.group(1) or m.group(2) or "").replace(",", "")
        try:
            val = float(raw_num)
        except ValueError:
            continue
        if not any(abs(val - ref) <= max(1.0, ref * 0.025) for ref in allowed_nums if ref):
            return True

    return False


def _anchor_analyze_response(
    resp: AnalyzeResponse,
    ml_analysis: dict[str, Any] | None,
    source_text: str,
) -> AnalyzeResponse:
    """Anchor prices, risks, reasoning, and summary to verified Agmarknet + MSP data."""
    if not ml_analysis:
        return resp

    fallback = market_price_service.build_fallback_analyze_response(source_text, ml_analysis)
    known_states, known_districts = market_price_service.get_known_locations()

    # Deterministic prices and market comparison
    resp.market_comparison = fallback.market_comparison
    resp.suggested_price = fallback.suggested_price
    resp.improvement_pct = fallback.improvement_pct
    resp.confidence = "high"

    # Keep only non-contradictory LLM risks, plus always retain critical deterministic risks (MSP, below-mandi, payment delay)
    clean_llm_risks = [
        r for r in resp.risks
        if not _has_contradiction(f"{r.title} {r.description}", ml_analysis, source_text, known_states, known_districts)
    ]
    merged_risks = list(fallback.risks)
    existing_titles = {r.title.lower() for r in merged_risks}
    for r in clean_llm_risks:
        if r.title.lower() not in existing_titles and len(merged_risks) < 4:
            merged_risks.append(r)
            existing_titles.add(r.title.lower())
    resp.risks = merged_risks
    resp.risk_score = max(resp.risk_score, fallback.risk_score) if fallback.risk_score >= 60 else fallback.risk_score
    resp.risk_level = "high" if resp.risk_score >= 70 else ("medium" if resp.risk_score >= 40 else "low")

    # Ground price_reasoning & negotiation_points (fallback items first + vetted non-contradictory LLM additions)
    vetted_reasons = [
        p for p in resp.price_reasoning
        if not _has_contradiction(p, ml_analysis, source_text, known_states, known_districts)
    ]
    resp.price_reasoning = (fallback.price_reasoning + vetted_reasons)[:4]

    vetted_points = [
        p for p in resp.negotiation_points
        if not _has_contradiction(p, ml_analysis, source_text, known_states, known_districts)
    ]
    resp.negotiation_points = (fallback.negotiation_points[:2] + vetted_points + fallback.negotiation_points[2:])[:4]

    # Always use the consistent, non-contradictory verified summary
    resp.summary = fallback.summary
    return resp


def _anchor_negotiate_response(
    resp: NegotiateResponse,
    ml_analysis: dict[str, Any] | None,
    source_text: str,
) -> NegotiateResponse:
    if not ml_analysis:
        return resp
    fallback = market_price_service.build_fallback_negotiate_response(ml_analysis)
    known_states, known_districts = market_price_service.get_known_locations()

    resp.suggested_price = fallback.suggested_price
    resp.market_insights = fallback.market_insights
    resp.confidence = "high"

    vetted_tips = [
        t for t in resp.negotiation_tips
        if not _has_contradiction(t, ml_analysis, source_text, known_states, known_districts)
    ]
    resp.negotiation_tips = (fallback.negotiation_tips[:2] + vetted_tips + fallback.negotiation_tips[2:])[:4]

    if _has_contradiction(resp.advice, ml_analysis, source_text, known_states, known_districts):
        resp.advice = fallback.advice
    return resp


async def _call_ollama(messages: list[dict[str, str]]) -> dict[str, Any]:
    url = settings.ollama_base_url.rstrip("/") + "/api/chat"
    payload = {
        "model": settings.ollama_model,
        "messages": messages,
        "format": "json",
        "stream": False,
        "options": {"temperature": settings.gemini_temperature},
    }
    is_local = "localhost" in url or "127.0.0.1" in url
    timeout = httpx.Timeout(settings.llm_timeout_seconds, connect=2.0)
    async with httpx.AsyncClient(timeout=timeout, trust_env=not is_local) as client:
        resp = await client.post(url, json=payload)
        resp.raise_for_status()
        data = resp.json()
    content = data.get("message", {}).get("content", "")
    return _extract_json_object(content)


async def _call_openai_compatible(messages: list[dict[str, str]]) -> dict[str, Any]:
    url = settings.custom_llm_base_url.rstrip("/")
    if not url.endswith("/chat/completions"):
        url = url + "/chat/completions"
    headers = {"Content-Type": "application/json"}
    if settings.custom_llm_api_key:
        headers["Authorization"] = f"Bearer {settings.custom_llm_api_key}"
    payload = {
        "model": settings.custom_llm_model or settings.ollama_model,
        "messages": messages,
        "temperature": settings.gemini_temperature,
        "response_format": {"type": "json_object"},
    }
    async with httpx.AsyncClient(timeout=settings.llm_timeout_seconds) as client:
        resp = await client.post(url, headers=headers, json=payload)
        resp.raise_for_status()
        data = resp.json()
    content = data["choices"][0]["message"]["content"]
    return _extract_json_object(content)


async def _call_gemini(system_prompt: str, contents: list[types.Content], schema: type) -> dict[str, Any]:
    if not _gemini_client:
        raise RuntimeError("GEMINI_API_KEY is not configured.")
    response = _gemini_client.models.generate_content(
        model=settings.gemini_model,
        contents=contents,
        config=types.GenerateContentConfig(
            system_instruction=system_prompt,
            temperature=settings.gemini_temperature,
            response_mime_type="application/json",
            response_schema=schema,
        ),
    )
    return json.loads(response.text)


def _provider_order() -> list[str]:
    mode = settings.llm_provider.strip().lower()
    if mode == "local_only":
        return []
    if mode in {"ollama", "openai_compatible", "gemini"}:
        return [mode]
    order: list[str] = []
    if settings.custom_llm_base_url:
        order.append("openai_compatible")
    is_render = bool(os.getenv("RENDER"))
    is_local_ollama = "localhost" in settings.ollama_base_url or "127.0.0.1" in settings.ollama_base_url
    if settings.ollama_base_url and not (is_render and is_local_ollama):
        order.append("ollama")
    if settings.gemini_api_key:
        order.append("gemini")
    return order


async def analyze_contract(
    text: str,
    file_content: str = "",
    file_name: str = "",
    language: str = "en",
) -> AnalyzeResponse:
    """Analyze a contract or crop deal using Agmarknet ML + configured LLM provider."""
    decoded_doc = ""
    if file_content:
        try:
            decoded_doc = base64.b64decode(file_content).decode("utf-8", errors="replace")
        except Exception:
            decoded_doc = f"[File uploaded: {file_name} — binary or undecodable]"

    combined_text = "\n".join(p for p in [text, decoded_doc] if p).strip()

    # Step 1: Run local Agmarknet Crop & Mandi Fair-Price Model
    ml_analysis = None
    if settings.enable_market_model and market_price_service.is_ready and combined_text:
        entities = market_price_service.extract_entities(combined_text)
        if entities.get("commodity"):
            ml_analysis = market_price_service.predict_fair_price(
                commodity=entities["commodity"],
                state=entities.get("state"),
                district=entities.get("district"),
                offered_price=entities.get("offered_price"),
                unit=entities.get("unit"),
                urgency=entities.get("urgency", "medium"),
                payment_days=entities.get("payment_days"),
            )

    user_sections = []
    if text:
        user_sections.append(f"User says: {text}")
    if decoded_doc:
        user_sections.append(f"--- Contract Document ({file_name}) ---\n{decoded_doc}")
    if ml_analysis:
        user_sections.append(market_price_service.format_prompt_context(ml_analysis))
    if not user_sections:
        user_sections.append("Please provide a general negotiation overview.")

    full_user_prompt = "\n\n".join(user_sections)
    chat_messages = [
        {"role": "system", "content": CONTRACT_ANALYSIS_PROMPT},
        {"role": "user", "content": full_user_prompt},
    ]

    # Step 2: Route across configured LLM providers with clean fallback
    for provider in _provider_order():
        try:
            if provider == "openai_compatible":
                result = await _call_openai_compatible(chat_messages)
                return _anchor_analyze_response(AnalyzeResponse(**result), ml_analysis, combined_text)
            if provider == "ollama":
                result = await _call_ollama(chat_messages)
                return _anchor_analyze_response(AnalyzeResponse(**result), ml_analysis, combined_text)
            if provider == "gemini":
                contents = [types.Content(role="user", parts=[types.Part.from_text(text=full_user_prompt)])]
                result = await _call_gemini(CONTRACT_ANALYSIS_PROMPT, contents, AnalyzeResponse)
                return _anchor_analyze_response(AnalyzeResponse(**result), ml_analysis, combined_text)
        except Exception as exc:
            logger.warning("LLM provider '%s' failed (%r); trying next fallback.", provider, exc)

    # Step 3: Deterministic ML + rule-based fallback
    return market_price_service.build_fallback_analyze_response(combined_text, ml_analysis)


async def get_negotiation_advice(
    user_type: str,
    product: str,
    quantity: str,
    current_price: str,
    target_price: str,
    context: str,
    conversation_history: list[ChatMessage],
) -> NegotiateResponse:
    """Negotiate endpoint grounded in Agmarknet ML + configured LLM provider."""
    system_prompt = build_system_prompt(user_type)
    user_message = build_user_message(product, quantity, current_price, target_price, context)
    probe_text = f"{product} {current_price} {context}"

    ml_analysis = None
    if settings.enable_market_model and market_price_service.is_ready:
        entities = market_price_service.extract_entities(probe_text)
        commodity = entities.get("commodity") or product
        ml_analysis = market_price_service.predict_fair_price(
            commodity=commodity,
            state=entities.get("state"),
            district=entities.get("district"),
            offered_price=entities.get("offered_price"),
            unit=entities.get("unit"),
            urgency=entities.get("urgency", "medium"),
            payment_days=entities.get("payment_days"),
        )
        if ml_analysis:
            user_message = f"{user_message}\n\n{market_price_service.format_prompt_context(ml_analysis)}"

    chat_messages = [{"role": "system", "content": system_prompt}]
    for msg in conversation_history:
        chat_messages.append({"role": "user" if msg.role == "user" else "assistant", "content": msg.content})
    chat_messages.append({"role": "user", "content": user_message})

    for provider in _provider_order():
        try:
            if provider == "openai_compatible":
                result = await _call_openai_compatible(chat_messages)
                return _anchor_negotiate_response(NegotiateResponse(**result), ml_analysis, probe_text)
            if provider == "ollama":
                result = await _call_ollama(chat_messages)
                return _anchor_negotiate_response(NegotiateResponse(**result), ml_analysis, probe_text)
            if provider == "gemini":
                contents: list[types.Content] = [
                    types.Content(
                        role=("user" if m.role == "user" else "model"),
                        parts=[types.Part.from_text(text=m.content)],
                    )
                    for m in conversation_history
                ]
                contents.append(types.Content(role="user", parts=[types.Part.from_text(text=user_message)]))
                result = await _call_gemini(system_prompt, contents, NegotiateResponse)
                return _anchor_negotiate_response(NegotiateResponse(**result), ml_analysis, probe_text)
        except Exception as exc:
            logger.warning("LLM provider '%s' failed (%r); trying next fallback.", provider, exc)

    return market_price_service.build_fallback_negotiate_response(ml_analysis)
