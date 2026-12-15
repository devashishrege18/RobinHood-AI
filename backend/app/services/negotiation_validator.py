"""
Deterministic Post-LLM Validator & Grounding Enforcer for RobinHood AI.

Runs AFTER LLM generation (and audits deterministic outputs) to enforce:
  1. Strict numerical hierarchy & seller-protection floor compliance.
  2. Distinction between advisory CACP MSP reference and verified active procurement.
  3. Null-safe potential_improvement (omitted when baseline offer is absent/invalid).
  4. Auditing of all currency/rate numbers, percentages, locations, trends, and
     Hindi/English/Hinglish negotiation scripts.
"""

from __future__ import annotations

import logging
import math
import re
from typing import Any

from app.models.schemas import AnalyzeResponse, NegotiateResponse
from app.services.market_price_service import (
    _replace_spoken_numbers,
    build_negotiation_scripts,
    compute_potential_improvement,
    market_price_service,
)

logger = logging.getLogger(__name__)

_DEVANAGARI_DIGITS = str.maketrans("०१२३४५६७८९", "0123456789")

_BANNED_FILLER_PATTERNS = (
    r"stable economic conditions",
    r"narsapuram",
    r"2,680",
    r"clause 8\.2",
    r"priceengine",
    r"\bl[0-6]\s*:\s*(?:fresh|stale)\b",
    r"\bp25\b|\bp75\b|25th-75th",
    r"halfwidth|conformal|joblib|calibrated",
)


def _normalize_text(text: str) -> str:
    cleaned = re.sub(r"[*_`#\"]+", " ", text.translate(_DEVANAGARI_DIGITS).lower())
    cleaned = re.sub(r"\s+", " ", cleaned)
    return _replace_spoken_numbers(cleaned)


def validate_price_hierarchy(ml_analysis: dict[str, Any]) -> list[str]:
    """Verify undistorted market fair range, monotonic negotiation policy levels, MSP rules, and improvement math."""
    errors: list[str] = []
    role = ml_analysis.get("role", "seller")
    market = float(ml_analysis["market_price"])
    floor = float(ml_analysis["negotiation_floor"])
    fair_lo = float(ml_analysis["fair_low"])
    bridge = float(ml_analysis["bridge_price"])
    target = float(ml_analysis["settlement_target"])
    counter = float(ml_analysis["counter_offer"])
    fair_hi = float(ml_analysis["fair_high"])
    offered = ml_analysis.get("offered_price")
    imp = ml_analysis.get("potential_improvement")

    if not (fair_lo - 1e-6 <= market <= fair_hi + 1e-6):
        errors.append(f"market band distorted: low={fair_lo}, market={market}, high={fair_hi}")

    if role == "seller":
        if counter + 1e-6 < floor:
            errors.append(f"seller counter_offer ({counter}) < negotiation_floor ({floor})")
        if target + 1e-6 < floor:
            errors.append(f"seller settlement_target ({target}) < negotiation_floor ({floor})")
        if not (floor - 1e-6 <= bridge + 1e-6 <= target + 1e-6 <= counter + 1e-6):
            errors.append(
                f"non-monotonic seller policy hierarchy: floor={floor}, bridge={bridge}, "
                f"target={target}, counter={counter}"
            )
    else:
        if not (counter - 1e-6 <= target + 1e-6 <= bridge + 1e-6):
            errors.append(
                f"non-monotonic buyer policy hierarchy: counter={counter}, target={target}, bridge={bridge}"
            )

    if not ml_analysis.get("msp_eligible") and ml_analysis.get("msp_reference") is not None:
        errors.append("msp_reference populated for non-MSP-eligible commodity")

    if (
        ml_analysis.get("floor_type") == "procurement_backed_msp"
        and ml_analysis.get("procurement_status") != "verified_active"
    ):
        errors.append("procurement_backed_msp floor claimed without verified_active procurement")

    expected_imp = compute_potential_improvement(counter, offered, role=role)
    if expected_imp is None and imp is not None:
        errors.append(f"potential_improvement ({imp}) must be None when offered_price ({offered}) is invalid/missing")
    elif expected_imp is not None and (imp is None or abs(imp - expected_imp) > 0.05):
        errors.append(f"potential_improvement mismatch: got {imp}, expected {expected_imp}")

    return errors


def _allowed_price_set(ml_analysis: dict[str, Any]) -> list[float]:
    keys = (
        "market_price",
        "p25_price",
        "p75_price",
        "bridge_price",
        "settlement_target",
        "counter_offer",
        "suggested_price",
        "fair_low",
        "fair_high",
        "negotiation_floor",
        "msp_reference",
        "offered_price",
    )
    vals: list[float] = []
    for k in keys:
        v = ml_analysis.get(k)
        if v is not None:
            try:
                f = float(v)
                if math.isfinite(f) and f > 0:
                    vals.append(f)
            except (TypeError, ValueError):
                pass
    return vals


def _extract_price_mentions(low_norm: str) -> list[float]:
    """Extract formatted, JSON-embedded, range-embedded, and bare prices across EN/HI/HG."""
    num = r"([0-9][0-9,]*(?:\.[0-9]+)?)"
    patterns = (
        rf"(?:rs\.?|inr|₹|रु\.?)\s*{num}",
        rf"(?<![0-9.,]){num}\s*(?:rs\.?|rupees|rupaye|रुपये|रुपए|रु\.?|inr|₹)",
        r"(?<![0-9.,])([0-9],[0-9]{3}(?:\.[0-9]+)?)\b",
        rf"(?<![0-9.,]){num}\s*(?:/\s*(?:kg|qtl|quintal|ton|tonne|unit|क्विंटल|किलो|टन)|\bper\s+(?:kg|qtl|quintal|ton|tonne|unit)\b|(?:mein|me|par|pe|tak|में|पर|तक)\s+(?:final|settle|pakka|bikri|bech|karein|karen|de|फाइनल|पक्का|तय|सौदा|भाव))",
        rf"(?:counter|offer|accept|ask|sell|between|from|and|to|settle(?:ment)?|target|bridge|msp|floor|modal|benchmark|price|bhav|daam|rate|भाव|दाम|मांग|ऑफर)\s*(?:with|at|of|is|near|around|:|=)?\s*(?:rs\.?|inr|₹|रु\.?)?\s*(?<![0-9.,]){num}\b",
        rf"(?<![0-9.,]){num}\s*(?:-|to|and)\s*[0-9][0-9,]*(?:\.[0-9]+)?\b",
    )
    found: list[float] = []
    for pat in patterns:
        for m in re.finditer(pat, low_norm):
            raw = (m.group(1) or "").replace(",", "")
            try:
                val = float(raw)
                # Ignore bare years 2020-2035 unless currency-prefixed
                if math.isfinite(val) and val > 0 and not (2020 <= val <= 2035 and "rs" not in m.group(0) and "₹" not in m.group(0) and "रु" not in m.group(0)):
                    found.append(val)
            except ValueError:
                pass
    return found


def has_contradiction(
    line: str,
    ml_analysis: dict[str, Any],
    source_text: str,
    known_states: set[str],
    known_districts: set[str],
) -> bool:
    """
    Detect trend contradictions, unmentioned mandis, prompt leakage, invalid percentages,
    MSP guarantee overclaims, seller-floor violations, or ungrounded prices in any text/script.
    """
    if not line or not line.strip():
        return False

    low = _normalize_text(line)
    src_low = _normalize_text(source_text or "")

    for pat in _BANNED_FILLER_PATTERNS:
        if re.search(pat, low) and not re.search(pat, src_low):
            return True

    # 1. Trend contradiction check
    actual_trend = ml_analysis["trend"]
    if actual_trend == "falling" and re.search(r"\b(rising|upward|increasing|badhega|badh raha)\b", low):
        return True
    if actual_trend == "rising" and re.search(r"\b(falling|downward|decreasing|neeche|gir raha)\b", low):
        return True
    if actual_trend == "stable" and re.search(r"\b(sharp(?:ly)? rising|sharp(?:ly)? falling|tezi se badh|tezi se gir)\b", low):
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

    # 3. Price hallucination check (currency + bare mandi rates across EN/HI/HG)
    allowed_prices = _allowed_price_set(ml_analysis)
    for val in _extract_price_mentions(low):
        if not any(abs(val - ref) <= max(1.0, ref * 0.005) for ref in allowed_prices):
            return True

    # 4. Seller-floor violation check inside recommended settlement/counter clauses
    if ml_analysis.get("role", "seller") == "seller":
        floor = float(ml_analysis["negotiation_floor"])
        rec_patterns = (
            r"(?:settle|accept|counter|offer|open|final(?:\s+karein)?)\s*(?:at|near|around|with|for)?\s*(?:rs\.?|inr|₹|रु\.?)?\s*([0-9][0-9,]*(?:\.[0-9]+)?)",
            r"(?:rs\.?|inr|₹|रु\.?)?\s*([0-9][0-9,]*(?:\.[0-9]+)?)\s*(?:rs\.?|rupees|rupaye|रुपये|रुपए)?\s*(?:mein|me|par|pe|tak|में|पर|तक)\s*(?:final|settle|pakka|karein|karen|फाइनल|पक्का|तय|करें)",
        )
        for pat in rec_patterns:
            for m in re.finditer(pat, low):
                try:
                    quoted = float(m.group(1).replace(",", ""))
                    if quoted > 0 and (quoted >= floor * 0.25) and (quoted + 0.5 < floor):
                        return True
                except ValueError:
                    pass

    # 5. Fabricated percentage / +2562.55% improvement check
    imp = ml_analysis.get("potential_improvement")
    diff_pct = ml_analysis.get("difference_pct")
    trend_pct = ml_analysis.get("trend_pct")
    allowed_pcts = [abs(float(x)) for x in (imp, diff_pct, trend_pct) if x is not None]
    for m in re.finditer(r"([+-]?\d+(?:\.\d+)?)\s*%", low):
        try:
            pval = abs(float(m.group(1)))
        except ValueError:
            continue
        if imp is None and re.search(r"\b(improv|gain|upside|higher|extra)\b", low) and pval > 10.0:
            return True
        # Reject huge ungrounded percentages (>25%) unless backed by verified diff/improvement/trend
        if pval > 25.0 and not any(abs(pval - ap) <= 0.5 for ap in allowed_pcts):
            return True

    # 6. MSP guarantee overclaim guard when procurement availability is unverified
    if ml_analysis.get("procurement_status") != "verified_active":
        claims_guarantee = bool(
            re.search(
                r"\b(msp\s+(?:is\s+)?(?:guaranteed|assured)|(?:guaranteed|assured)\s+(?:minimum|msp|(?:govt|government)?\s*floor)|protected\s+above\s+(?:the\s+)?(?:govt|government)?\s*msp|private\s+(?:traders|buyers)\s+must\s+pay\s+msp)\b",
                low,
            )
        )
        has_conditional = bool(
            re.search(r"\b(reference|unverified|not guaranteed|subject to|if\s+(?:local|active|eligible)|check\s+(?:nearby|whether))\b", low)
        )
        if claims_guarantee and not has_conditional:
            return True

    return False


def _validate_scripts(
    raw_scripts: dict[str, str] | None,
    ml_analysis: dict[str, Any],
    source_text: str,
    known_states: set[str],
    known_districts: set[str],
) -> dict[str, str]:
    role = ml_analysis.get("role", "seller")
    grounded = build_negotiation_scripts(ml_analysis, role=role)
    if not raw_scripts:
        return grounded
    out: dict[str, str] = {}
    for lang in ("english", "hindi", "hinglish"):
        candidate = (raw_scripts.get(lang) or "").strip()
        if candidate and not has_contradiction(candidate, ml_analysis, source_text, known_states, known_districts):
            out[lang] = candidate
        else:
            out[lang] = grounded[lang]
    return out


def validate_and_anchor_analyze(
    resp: AnalyzeResponse,
    ml_analysis: dict[str, Any] | None,
    source_text: str,
) -> AnalyzeResponse:
    """Deterministically validate & anchor all AnalyzeResponse numbers, scripts, and reasoning."""
    if not ml_analysis:
        if resp.improvement_pct is not None and not resp.improvement_pct.strip():
            resp.improvement_pct = None
        return resp

    errs = validate_price_hierarchy(ml_analysis)
    if errs:
        raise ValueError(f"Price hierarchy invariant failed: {'; '.join(errs)}")

    fallback = market_price_service.build_fallback_analyze_response(source_text, ml_analysis)
    known_states, known_districts = market_price_service.get_known_locations()

    resp.market_comparison = fallback.market_comparison
    resp.suggested_price = fallback.suggested_price
    resp.improvement_pct = fallback.improvement_pct  # strictly None when offer missing/invalid
    resp.confidence = fallback.confidence
    resp.price_breakdown = fallback.price_breakdown
    resp.negotiation_scripts = _validate_scripts(
        resp.negotiation_scripts, ml_analysis, source_text, known_states, known_districts
    )

    clean_llm_risks = [
        r for r in resp.risks
        if not has_contradiction(f"{r.title} {r.description}", ml_analysis, source_text, known_states, known_districts)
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

    vetted_reasons = [
        p for p in resp.price_reasoning
        if not has_contradiction(p, ml_analysis, source_text, known_states, known_districts)
    ]
    resp.price_reasoning = (fallback.price_reasoning + vetted_reasons)[:4]

    vetted_points = [
        p for p in resp.negotiation_points
        if not has_contradiction(p, ml_analysis, source_text, known_states, known_districts)
    ]
    resp.negotiation_points = (fallback.negotiation_points[:2] + vetted_points + fallback.negotiation_points[2:])[:4]
    resp.summary = fallback.summary
    return resp


def validate_and_anchor_negotiate(
    resp: NegotiateResponse,
    ml_analysis: dict[str, Any] | None,
    source_text: str,
    role: str = "seller",
) -> NegotiateResponse:
    """Deterministically validate & anchor NegotiateResponse numbers, scripts, and advice."""
    if not ml_analysis:
        return resp

    errs = validate_price_hierarchy(ml_analysis)
    if errs:
        raise ValueError(f"Price hierarchy invariant failed: {'; '.join(errs)}")

    fallback = market_price_service.build_fallback_negotiate_response(ml_analysis, role=role)
    known_states, known_districts = market_price_service.get_known_locations()

    resp.suggested_price = fallback.suggested_price
    resp.market_insights = fallback.market_insights
    resp.confidence = fallback.confidence
    resp.price_breakdown = fallback.price_breakdown
    resp.negotiation_scripts = _validate_scripts(
        resp.negotiation_scripts, ml_analysis, source_text, known_states, known_districts
    )

    vetted_tips = [
        t for t in resp.negotiation_tips
        if not has_contradiction(t, ml_analysis, source_text, known_states, known_districts)
    ]
    # Ensure grounded EN/HI/HG tips come first, supplemented by vetted tips
    merged_tips: list[str] = list(fallback.negotiation_tips[:3])
    for t in vetted_tips:
        if t not in merged_tips and len(merged_tips) < 4:
            merged_tips.append(t)
    resp.negotiation_tips = merged_tips

    if not resp.advice or has_contradiction(resp.advice, ml_analysis, source_text, known_states, known_districts):
        resp.advice = fallback.advice
    return resp
