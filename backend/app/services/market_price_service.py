"""
Local Crop & Agmarknet Mandi Fair-Price Analysis Service.

Loads the trained HistGradientBoostingRegressor + hierarchical Agmarknet lookup bundle
(crop_price_bundle.joblib) and provides deterministic, fast CPU market intelligence
for farmer-customer deal analysis and negotiation bridging.
"""

from __future__ import annotations

import logging
import math
import re
from datetime import datetime
from pathlib import Path
from typing import Any

import joblib
import numpy as np

from app.models.schemas import (
    AnalyzeResponse,
    MarketComparison,
    NegotiateResponse,
    RiskItem,
)

logger = logging.getLogger(__name__)

ARTIFACT_PATH = Path(__file__).resolve().parent.parent / "artifacts" / "crop_price_bundle.joblib"

STATE_ALIASES: dict[str, str] = {
    "up": "Uttar Pradesh",
    "u.p.": "Uttar Pradesh",
    "mp": "Madhya Pradesh",
    "m.p.": "Madhya Pradesh",
    "mh": "Maharashtra",
    "ap": "Andhra Pradesh",
    "tn": "Tamil Nadu",
    "wb": "West Bengal",
    "hp": "Himachal Pradesh",
    "uk": "Uttarakhand",
    "jk": "Jammu and Kashmir",
    "j&k": "Jammu and Kashmir",
    "delhi": "NCT of Delhi",
    "orissa": "Odisha",
}


class MarketPriceService:
    """Predicts fair crop prices and market trends from trained Agmarknet data."""

    def __init__(self, bundle_path: Path = ARTIFACT_PATH) -> None:
        self.bundle_path = bundle_path
        self.bundle: dict[str, Any] | None = None
        self._sorted_aliases: list[tuple[str, str]] = []
        self._sorted_states: list[tuple[str, str]] = []
        self._load()

    def _load(self) -> None:
        if not self.bundle_path.exists():
            logger.warning("Crop price bundle not found at %s; running without ML price model.", self.bundle_path)
            return
        try:
            self.bundle = joblib.load(self.bundle_path)
            aliases = self.bundle.get("aliases", {})
            # Longest match first prevents partial hits (e.g. "tur dal" before "tur")
            self._sorted_aliases = sorted(
                ((k.lower(), v) for k, v in aliases.items() if len(k) >= 3),
                key=lambda x: len(x[0]),
                reverse=True,
            )
            state_map = {s.lower(): s for s in self.bundle.get("states", [])}
            state_map.update({k.lower(): v for k, v in STATE_ALIASES.items()})
            self._sorted_states = sorted(state_map.items(), key=lambda x: len(x[0]), reverse=True)
            logger.info(
                "Loaded crop price bundle (%d commodities, %d states, MAE=Rs %.2f/qtl)",
                len(self.bundle.get("commodities", [])),
                len(self.bundle.get("states", [])),
                self.bundle.get("metrics", {}).get("mae_quintal", 0.0),
            )
        except Exception as exc:
            logger.error("Failed to load crop price bundle: %s", exc)
            self.bundle = None

    @property
    def is_ready(self) -> bool:
        return self.bundle is not None

    def get_metadata(self) -> dict[str, Any]:
        if not self.bundle:
            return {"ready": False}
        return {
            "ready": True,
            "commodities_count": len(self.bundle.get("commodities", [])),
            "states_count": len(self.bundle.get("states", [])),
            "metrics": self.bundle.get("metrics", {}),
            "sample_commodities": self.bundle.get("commodities", [])[:20],
        }

    def extract_entities(self, text: str) -> dict[str, Any]:
        """Extract commodity, state, district, offered price, unit, quantity, and urgency from text."""
        if not text:
            return {}
        low = text.lower()

        commodity = None
        for alias, canonical in self._sorted_aliases:
            if re.search(rf"\b{re.escape(alias)}\b", low):
                commodity = canonical
                break

        state = None
        for s_alias, canonical_state in self._sorted_states:
            if re.search(rf"\b{re.escape(s_alias)}\b", low):
                state = canonical_state
                break

        district = None
        if self.bundle and state:
            for d in self.bundle.get("districts_by_state", {}).get(state, []):
                if re.search(rf"\b{re.escape(d.lower())}\b", low):
                    district = d
                    break

        # Detect unit explicitly mentioned
        unit = None
        if re.search(r"(/|\bper\b)\s*(kg|kilo|kilogram)\b", low):
            unit = "per kg"
        elif re.search(r"(/|\bper\b)\s*(quintal|qtl|kwintal)\b", low):
            unit = "per quintal"
        elif re.search(r"(/|\bper\b)\s*(ton|tonne|mt)\b", low):
            unit = "per ton"

        # Extract price number near currency or rate indicators
        offered_price = None
        price_patterns = [
            r"(?:rs\.?|inr|₹)\s*([0-9][0-9,]*(?:\.[0-9]+)?)",
            r"([0-9][0-9,]*(?:\.[0-9]+)?)\s*(?:rs\.?|rupees|rupaye|inr|₹)",
            r"(?:offer(?:ed)?|price|rate|at|for|@|pe)\s*(?:of|is|at)?\s*([0-9][0-9,]*(?:\.[0-9]+)?)",
        ]
        for pat in price_patterns:
            m = re.search(pat, low)
            if m:
                try:
                    val = float(m.group(1).replace(",", ""))
                    if 1.0 <= val <= 500000.0:
                        offered_price = val
                        break
                except ValueError:
                    pass

        # Extract quantity
        quantity = ""
        qm = re.search(r"(\d+(?:\.\d+)?)\s*(kg|kilo|quintal|qtl|ton|tonne|bags?)\b", low)
        if qm:
            quantity = f"{qm.group(1)} {qm.group(2)}"

        # Urgency detection
        urgency = "medium"
        if re.search(r"\b(urgent|immediately|today|perishable|spoil|rotting|jaldi|aaj hi)\b", low):
            urgency = "high"
        elif re.search(r"\b(no rush|can wait|store|storage|ruk sakta|cold storage)\b", low):
            urgency = "low"

        return {
            "commodity": commodity,
            "state": state,
            "district": district,
            "offered_price": offered_price,
            "unit": unit,
            "quantity": quantity,
            "urgency": urgency,
        }

    def predict_fair_price(
        self,
        commodity: str,
        state: str | None = None,
        district: str | None = None,
        variety: str = "Other",
        month: int | None = None,
        year: int | None = None,
        offered_price: float | None = None,
        unit: str | None = None,
        urgency: str = "medium",
    ) -> dict[str, Any] | None:
        """Compute fair mandi benchmark & counter-offer range using trained ML + Agmarknet stats."""
        if not self.bundle or not commodity:
            return None

        # Canonicalize commodity if needed
        canonical = self._resolve_commodity(commodity)
        if not canonical:
            return None

        canonical_state = self._resolve_state(state) if state else None
        now = datetime.now()
        m = month or now.month
        y = year or max(2026, now.year)

        c_low = canonical.lower()
        s_low = canonical_state.lower() if canonical_state else None

        # 1. Lookup hierarchical statistics
        stats_entry = None
        if s_low:
            stats_entry = self.bundle["commodity_state_stats"].get(f"{c_low}||{s_low}")
        if not stats_entry:
            stats_entry = self.bundle["commodity_stats"].get(c_low)
        if not stats_entry:
            return None

        seasonal_anchor = None
        if s_low:
            seasonal_anchor = self.bundle["commodity_state_month"].get(f"{c_low}||{s_low}||{m}")
        if not seasonal_anchor:
            seasonal_anchor = self.bundle["commodity_month"].get(f"{c_low}||{m}")

        # 2. Run HistGradientBoostingRegressor prediction
        ml_pred_quintal = None
        try:
            model = self.bundle["model"]
            X_cat = np.array(
                [[canonical, canonical_state or "", district or "", variety or "Other", f"{canonical}||{canonical_state or ''}"]],
                dtype=object,
            )
            msin = math.sin(2.0 * math.pi * m / 12.0)
            mcos = math.cos(2.0 * math.pi * m / 12.0)
            X_in = np.hstack([X_cat, np.array([[msin, mcos, float(y)]], dtype=object)])
            ml_pred_quintal = float(np.expm1(model.predict(X_in)[0]))
            ml_pred_quintal = max(100.0, min(150000.0, ml_pred_quintal))
        except Exception as exc:
            logger.warning("ML regressor prediction failed, falling back to stats: %s", exc)

        # Blend recent Agmarknet median + seasonal anchor + ML model prediction
        recent_med = float(stats_entry.get("recent_median") or stats_entry["median"])
        components = [recent_med]
        weights = [0.5]
        if seasonal_anchor:
            components.append(float(seasonal_anchor))
            weights.append(0.25)
        if ml_pred_quintal:
            components.append(ml_pred_quintal)
            weights.append(0.25)
        total_w = sum(weights)
        modal_quintal = sum(c * w for c, w in zip(components, weights)) / total_w

        p25_quintal = float(stats_entry["p25"])
        p75_quintal = float(stats_entry["p75"])
        trend = stats_entry.get("trend", "stable")
        trend_pct = float(stats_entry.get("trend_pct", 0.0))

        # Infer unit if user provided an offered price without an explicit unit
        resolved_unit = unit
        if offered_price is not None and not resolved_unit:
            # Compare magnitude against modal_quintal vs modal_kg (= modal_quintal / 100)
            modal_kg = modal_quintal / 100.0
            if offered_price <= max(modal_kg * 3.0, 250.0) and modal_quintal > 400.0:
                resolved_unit = "per kg"
            elif offered_price >= modal_quintal * 4.0:
                resolved_unit = "per ton"
            else:
                resolved_unit = "per quintal"
        if not resolved_unit:
            resolved_unit = "per quintal"

        divisor = 100.0 if resolved_unit == "per kg" else (0.1 if resolved_unit == "per ton" else 1.0)
        market_unit_price = modal_quintal / divisor
        p25_unit = p25_quintal / divisor
        p75_unit = p75_quintal / divisor

        # Fair bridge counter-offer calculation (adjusts by trend & urgency)
        if trend == "rising" and urgency != "high":
            fair_target = market_unit_price * 1.02
            low_band = market_unit_price * 0.98
            high_band = max(market_unit_price * 1.05, p75_unit)
        elif trend == "falling" or urgency == "high":
            fair_target = market_unit_price * 0.97
            low_band = min(market_unit_price * 0.93, p25_unit)
            high_band = market_unit_price * 1.01
        else:
            fair_target = market_unit_price
            low_band = market_unit_price * 0.96
            high_band = market_unit_price * 1.04

        # If buyer offered close to or above fair target, suggest locking near offer/modal
        diff_pct = None
        improvement_pct = None
        suggested_unit_price = fair_target
        if offered_price is not None and offered_price > 0:
            diff_pct = ((offered_price - market_unit_price) / market_unit_price) * 100.0
            if offered_price >= fair_target * 0.98:
                suggested_unit_price = max(offered_price, fair_target)
            else:
                # Bridge gap slightly toward buyer if urgency is high, else anchor at fair_target
                suggested_unit_price = (
                    (0.75 * fair_target + 0.25 * offered_price)
                    if urgency == "high"
                    else fair_target
                )
            improvement_pct = ((suggested_unit_price - offered_price) / offered_price) * 100.0

        return {
            "commodity": canonical,
            "state": canonical_state or "All India",
            "district": district or "",
            "unit": resolved_unit,
            "market_price": round(market_unit_price, 2),
            "fair_low": round(min(low_band, high_band), 2),
            "fair_high": round(max(low_band, high_band), 2),
            "suggested_price": round(suggested_unit_price, 2),
            "offered_price": round(offered_price, 2) if offered_price is not None else None,
            "difference_pct": round(diff_pct, 2) if diff_pct is not None else None,
            "improvement_pct": round(improvement_pct, 2) if improvement_pct is not None else None,
            "trend": trend,
            "trend_pct": trend_pct,
            "urgency": urgency,
            "sample_count": int(stats_entry["count"]),
            "ml_pred_quintal": round(ml_pred_quintal, 2) if ml_pred_quintal else None,
            "modal_quintal": round(modal_quintal, 2),
        }

    def _resolve_commodity(self, name: str) -> str | None:
        if not self.bundle or not name:
            return None
        low = name.strip().lower()
        aliases = self.bundle.get("aliases", {})
        if low in aliases:
            return aliases[low]
        for alias, canonical in self._sorted_aliases:
            if alias in low or low in alias:
                return canonical
        return None

    def _resolve_state(self, name: str) -> str | None:
        if not self.bundle or not name:
            return None
        low = name.strip().lower()
        for s_alias, canonical in self._sorted_states:
            if s_alias == low or s_alias in low:
                return canonical
        return None

    def format_prompt_context(self, analysis: dict[str, Any]) -> str:
        """Format verified Agmarknet data into an LLM grounding block."""
        unit = analysis["unit"]
        lines = [
            "[Verified Agmarknet Crop & Mandi Model Data]",
            f"- Commodity: {analysis['commodity']}",
            f"- Region: {analysis['state']}" + (f" ({analysis['district']})" if analysis["district"] else ""),
            f"- Unit: {unit}",
            f"- Mandi Fair Modal Price: Rs {analysis['market_price']:,.2f} {unit}",
            f"- Fair Bargaining Band: Rs {analysis['fair_low']:,.2f} - Rs {analysis['fair_high']:,.2f} {unit}",
            f"- Recommended Bridge Price: Rs {analysis['suggested_price']:,.2f} {unit}",
            f"- Market Trend (60d): {analysis['trend']} ({analysis['trend_pct']:+.1f}%)",
            f"- Sample Support: {analysis['sample_count']:,} mandi records",
        ]
        if analysis["offered_price"] is not None:
            lines.append(
                f"- Offered Price: Rs {analysis['offered_price']:,.2f} {unit} "
                f"({analysis['difference_pct']:+.2f}% vs mandi modal)"
            )
        return "\n".join(lines)

    def build_fallback_analyze_response(self, text: str, analysis: dict[str, Any] | None) -> AnalyzeResponse:
        """Deterministic fallback response when no external LLM is reachable."""
        if not analysis:
            return AnalyzeResponse(
                risk_score=50,
                risk_level="medium",
                risks=[
                    RiskItem(
                        title="Incomplete Crop or Contract Details",
                        severity="medium",
                        description="Mention the crop name, state, quantity, and offered price so RobinHood AI can benchmark against mandi rates.",
                        clause_ref="Input Context",
                    )
                ],
                summary="Could not identify a specific crop or external LLM response. Please specify crop, state, and offered price.",
                confidence="low",
            )

        diff = analysis["difference_pct"]
        if diff is not None and diff <= -12:
            risk_score, risk_level = 80, "high"
        elif diff is not None and diff <= -4:
            risk_score, risk_level = 60, "medium"
        elif diff is not None and diff < 0:
            risk_score, risk_level = 42, "medium"
        else:
            risk_score, risk_level = 25, "low"

        risks: list[RiskItem] = []
        if diff is not None and diff < -2:
            risks.append(
                RiskItem(
                    title="Below-Mandi Offer Price",
                    severity="high" if diff <= -12 else "medium",
                    description=f"The offered rate (Rs {analysis['offered_price']:,.2f} {analysis['unit']}) is {abs(diff):.1f}% below the {analysis['state']} mandi benchmark (Rs {analysis['market_price']:,.2f}).",
                    clause_ref="Price Benchmark",
                )
            )
        if analysis["trend"] == "rising":
            risks.append(
                RiskItem(
                    title="Rising Market Trend",
                    severity="medium",
                    description=f"{analysis['commodity']} prices have risen {analysis['trend_pct']:+.1f}% recently in {analysis['state']}, increasing seller leverage.",
                    clause_ref="Market Trend",
                )
            )
        if analysis["urgency"] == "high":
            risks.append(
                RiskItem(
                    title="High Urgency / Perishability",
                    severity="medium",
                    description="Urgent sale limits holding power; prioritize fast settlement within the fair mandi band.",
                    clause_ref="Delivery Terms",
                )
            )
        if not risks:
            risks.append(
                RiskItem(
                    title="Aligned with Mandi Benchmark",
                    severity="low",
                    description=f"Price aligns with {analysis['state']} Agmarknet data ({analysis['sample_count']:,} records).",
                    clause_ref="Price Benchmark",
                )
            )

        offered_str = f"Rs {analysis['offered_price']:,.2f}" if analysis["offered_price"] is not None else "Not specified"
        diff_str = f"{analysis['difference_pct']:+.2f}%" if analysis["difference_pct"] is not None else "N/A"
        imp_str = f"{analysis['improvement_pct']:+.2f}%" if analysis["improvement_pct"] is not None else ""

        return AnalyzeResponse(
            risk_score=risk_score,
            risk_level=risk_level,
            risks=risks,
            market_comparison=MarketComparison(
                commodity=analysis["commodity"],
                unit=analysis["unit"],
                market_price=f"Rs {analysis['market_price']:,.2f}",
                offered_price=offered_str,
                difference=diff_str,
            ),
            suggested_price=f"Rs {analysis['suggested_price']:,.2f}",
            improvement_pct=imp_str,
            confidence="high",
            price_reasoning=[
                f"Computed from {analysis['sample_count']:,} Agmarknet mandi records in {analysis['state']}.",
                f"Fair bargaining band is Rs {analysis['fair_low']:,.2f} - Rs {analysis['fair_high']:,.2f} {analysis['unit']}.",
                f"Recent 60-day trend is {analysis['trend']} ({analysis['trend_pct']:+.1f}%).",
            ],
            negotiation_points=[
                f"Share the transparent mandi modal rate of Rs {analysis['market_price']:,.2f} {analysis['unit']} and propose Rs {analysis['suggested_price']:,.2f}.",
                "Agree on digital weighing and immediate UPI/bank settlement upon pickup to reduce middleman friction.",
                "Offer consistent grade/quality assurance in exchange for staying within the fair mandi band.",
            ],
            summary=(
                f"Based on {analysis['sample_count']:,} Agmarknet records for {analysis['commodity']} in {analysis['state']}, "
                f"the modal benchmark is Rs {analysis['market_price']:,.2f} {analysis['unit']} ({analysis['trend']} trend). "
                f"Recommended bridge counter-offer: Rs {analysis['suggested_price']:,.2f} {analysis['unit']}."
            ),
        )

    def build_fallback_negotiate_response(self, analysis: dict[str, Any] | None) -> NegotiateResponse:
        if not analysis:
            return NegotiateResponse(
                advice="Please provide crop name, state, and offered price so I can compute mandi benchmarks and suggest a fair counter-offer.",
                confidence="low",
            )
        return NegotiateResponse(
            advice=(
                f"For {analysis['commodity']} in {analysis['state']}, Agmarknet mandi data shows a fair modal price of "
                f"Rs {analysis['market_price']:,.2f} {analysis['unit']} (trend: {analysis['trend']} {analysis['trend_pct']:+.1f}%). "
                f"A fair bridge counter-offer for both farmer and customer is Rs {analysis['suggested_price']:,.2f} {analysis['unit']}."
            ),
            suggested_price=f"Rs {analysis['suggested_price']:,.2f} {analysis['unit']}",
            negotiation_tips=[
                f"Quote the {analysis['state']} mandi benchmark (Rs {analysis['market_price']:,.2f} {analysis['unit']}).",
                f"Stay within Rs {analysis['fair_low']:,.2f} - Rs {analysis['fair_high']:,.2f} {analysis['unit']}.",
                "Confirm weight verification and same-day payment at delivery.",
            ],
            market_insights=f"Based on {analysis['sample_count']:,} Agmarknet entries ({analysis['trend']} trend).",
            confidence="high",
        )


market_price_service = MarketPriceService()
