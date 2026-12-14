"""
Build Supervised Fine-Tuning (SFT) JSONL dataset from:
  1. StackOverflowed512/indian-farmer-negotiation-data (5,000 farmer-trader deals)
  2. Exact RobinHood AI AnalyzeResponse & NegotiateResponse JSON schemas

Generates backend/ml/data/robinhood_negotiation_sft.jsonl ready for the
Colab QLoRA notebook (train_negotiation_lora_colab.ipynb).
"""

from __future__ import annotations

import json
import re
from pathlib import Path

BASE_DIR = Path(__file__).resolve().parent
RAW_PATH = BASE_DIR / "data" / "raw" / "negotiation_train.jsonl"
OUT_PATH = BASE_DIR / "data" / "robinhood_negotiation_sft.jsonl"

SYSTEM_ANALYZE = (
    "You are RobinHood AI, an expert agricultural market analyst and negotiation bridge "
    "helping farmers and customers reach fair deals. Given deal details and Agmarknet mandi benchmarks, "
    "respond ONLY with valid JSON matching AnalyzeResponse."
)

SYSTEM_NEGOTIATE = (
    "You are RobinHood AI, a fair crop negotiation mediator bridging farmers and customers. "
    "Respond ONLY with valid JSON matching NegotiateResponse."
)


def parse_price_num(s: str) -> float | None:
    if not s:
        return None
    nums = re.findall(r"\d+(?:\.\d+)?", s.replace(",", ""))
    if not nums:
        return None
    vals = [float(x) for x in nums]
    return sum(vals) / len(vals)


def parse_input_fields(inp: str) -> dict[str, str]:
    fields: dict[str, str] = {}
    for part in inp.split(","):
        if ":" in part:
            k, v = part.split(":", 1)
            fields[k.strip().lower()] = v.strip()
    return fields


def build_analyze_example(row: dict) -> dict | None:
    fields = parse_input_fields(row.get("input", ""))
    out = row.get("output", {})
    crop = fields.get("crop", "")
    state = fields.get("state", "India")
    mandi_str = fields.get("mandi price", "")
    offer_str = fields.get("trader offer", "")
    qty = fields.get("quantity", "")
    trend = fields.get("trend", "stable")
    urgency = fields.get("urgency", "medium")

    mandi_val = parse_price_num(mandi_str)
    offer_val = parse_price_num(offer_str)
    rec_str = out.get("recommended_price", mandi_str)
    rec_val = parse_price_num(rec_str) or mandi_val
    reason = out.get("reason", "").strip()
    farmer_line = out.get("farmer_sentence", "").strip()

    if not crop or not mandi_val or not offer_val or not rec_val:
        return None

    diff_pct = ((offer_val - mandi_val) / mandi_val) * 100.0
    imp_pct = ((rec_val - offer_val) / offer_val) * 100.0 if offer_val > 0 else 0.0

    if diff_pct <= -15:
        risk_score, risk_level = 82, "high"
    elif diff_pct <= -5:
        risk_score, risk_level = 62, "medium"
    elif diff_pct < 0:
        risk_score, risk_level = 42, "medium"
    else:
        risk_score, risk_level = 22, "low"

    risks = []
    if diff_pct < -3:
        risks.append({
            "title": "Below-Mandi Price Offer",
            "severity": "high" if diff_pct <= -12 else "medium",
            "description": f"Offered price ({offer_str}) is {abs(diff_pct):.1f}% below the {state} mandi benchmark ({mandi_str}).",
            "clause_ref": "Price Clause",
        })
    if urgency == "high":
        risks.append({
            "title": "High Sale Urgency Pressure",
            "severity": "medium",
            "description": "High urgency or perishability reduces bargaining hold time; consider fast settlement near mandi modal rate.",
            "clause_ref": "Delivery Timeline",
        })
    if trend == "rising":
        risks.append({
            "title": "Upward Market Price Trend",
            "severity": "medium" if diff_pct < 0 else "low",
            "description": f"{crop} prices in {state} are trending upward, giving the seller stronger leverage.",
            "clause_ref": "Market Timing",
        })
    if not risks:
        risks.append({
            "title": "Offer Near Fair Market Rate",
            "severity": "low",
            "description": f"Offered price ({offer_str}) is aligned with current {state} mandi levels ({mandi_str}).",
            "clause_ref": "Price Clause",
        })

    user_prompt = (
        f"Analyze this crop deal:\n"
        f"User says: I am negotiating {qty} of {crop} in {state}. "
        f"Buyer offered {offer_str}. Urgency: {urgency}.\n\n"
        f"[Agmarknet Benchmark]\n"
        f"- Commodity: {crop}\n"
        f"- State: {state}\n"
        f"- Mandi Modal Price: {mandi_str}\n"
        f"- Market Trend: {trend}"
    )

    assistant_json = {
        "risk_score": risk_score,
        "risk_level": risk_level,
        "risks": risks,
        "market_comparison": {
            "commodity": crop,
            "unit": "per kg",
            "market_price": mandi_str,
            "offered_price": offer_str,
            "difference": f"{diff_pct:+.2f}%",
        },
        "suggested_price": rec_str,
        "improvement_pct": f"{imp_pct:+.2f}%",
        "confidence": "high",
        "price_reasoning": [
            reason or f"Anchored to {state} mandi benchmark ({mandi_str}).",
            f"Market trend is {trend} with {urgency} urgency for {qty}.",
        ],
        "negotiation_points": [
            farmer_line or f"Quote the {state} mandi benchmark of {mandi_str} and counter at {rec_str}.",
            f"Highlight quantity ({qty}) and quality grade for fair direct settlement.",
            "Confirm transparent weighing and immediate payment terms upon delivery.",
        ],
        "summary": (
            f"For {qty} of {crop} in {state}, the offer ({offer_str}) is {diff_pct:+.1f}% vs mandi ({mandi_str}). "
            f"Fair counter-offer range is {rec_str} ({trend} market trend)."
        ),
    }

    return {
        "messages": [
            {"role": "system", "content": SYSTEM_ANALYZE},
            {"role": "user", "content": user_prompt},
            {"role": "assistant", "content": json.dumps(assistant_json, ensure_ascii=False)},
        ]
    }


def build_negotiate_example(row: dict) -> dict | None:
    fields = parse_input_fields(row.get("input", ""))
    out = row.get("output", {})
    crop = fields.get("crop", "")
    state = fields.get("state", "India")
    mandi_str = fields.get("mandi price", "")
    offer_str = fields.get("trader offer", "")
    qty = fields.get("quantity", "")
    trend = fields.get("trend", "stable")
    urgency = fields.get("urgency", "medium")
    rec_str = out.get("recommended_price", mandi_str)
    reason = out.get("reason", "").strip()
    farmer_line = out.get("farmer_sentence", "").strip()

    if not crop or not mandi_str or not offer_str:
        return None

    user_prompt = (
        f"I need help negotiating a deal for: **{crop}**\n"
        f"- Quantity: {qty}\n"
        f"- Current/offered price: {offer_str}\n"
        f"- My target price: {mandi_str}\n"
        f"- Additional context: State={state}, Mandi={mandi_str}, Trend={trend}, Urgency={urgency}"
    )

    assistant_json = {
        "advice": (
            f"{reason} Based on {state} mandi rates ({mandi_str}), a fair bridge price for "
            f"{qty} of {crop} is {rec_str}.\n\n"
            f"Suggested response you can say directly: \"{farmer_line}\""
        ),
        "suggested_price": rec_str,
        "negotiation_tips": [
            farmer_line,
            f"Reference {state} mandi benchmark ({mandi_str}) transparently so both farmer and buyer agree on market reality.",
            "Agree on clear payment timeline (same-day UPI/bank transfer) and quality inspection at pickup.",
        ],
        "market_insights": f"{crop} in {state} currently shows a {trend} trend around {mandi_str} (urgency: {urgency}).",
        "confidence": "high",
    }

    return {
        "messages": [
            {"role": "system", "content": SYSTEM_NEGOTIATE},
            {"role": "user", "content": user_prompt},
            {"role": "assistant", "content": json.dumps(assistant_json, ensure_ascii=False)},
        ]
    }


def main() -> None:
    if not RAW_PATH.exists():
        raise FileNotFoundError(f"Missing {RAW_PATH}. Run fetch_datasets.py first.")

    rows = [json.loads(line) for line in RAW_PATH.read_text(encoding="utf-8").splitlines() if line.strip()]
    samples: list[dict] = []
    for row in rows:
        ex1 = build_analyze_example(row)
        if ex1:
            samples.append(ex1)
        ex2 = build_negotiate_example(row)
        if ex2:
            samples.append(ex2)

    OUT_PATH.parent.mkdir(parents=True, exist_ok=True)
    with open(OUT_PATH, "w", encoding="utf-8") as f:
        for s in samples:
            f.write(json.dumps(s, ensure_ascii=False) + "\n")

    print(f"Generated {len(samples):,} SFT training examples -> {OUT_PATH} ({OUT_PATH.stat().st_size / (1024*1024):.2f} MB)")


if __name__ == "__main__":
    main()
