"""
Local Crop & Agmarknet Mandi Fair-Price Analysis Service.

Loads the trained HistGradientBoostingRegressor + hierarchical Agmarknet lookup bundle
(crop_price_bundle.joblib) and provides deterministic, contradiction-free market
intelligence (including official Government of India 2026-27 MSP floors, p25-p75
quality spreads, bridge settlement prices, and opening counter-offers).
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

# Official Government of India MSP (INR per quintal) for 2026-27 marketing seasons
# Sources: PIB / DESAGRI (Rabi 2026-27 & Kharif 2026-27)
CROP_MSP_QUINTAL: dict[str, float] = {
    "Wheat": 2585.0,
    "Paddy (Common)": 2441.0,
    "Paddy (Basmati)": 2461.0,
    "Rice": 2441.0,
    "Maize": 2410.0,
    "Arhar (Tur/Red Gram)(Whole)": 8450.0,
    "Soyabean": 5708.0,
    "Cotton": 8267.0,
    "Mustard": 6200.0,
    "Bengal Gram (Gram)(Whole)": 5875.0,
}


class MarketPriceService:
    """Predicts fair crop prices and market trends from trained Agmarknet data."""

    def __init__(self, bundle_path: Path = ARTIFACT_PATH) -> None:
        self.bundle_path = bundle_path
        self.bundle: dict[str, Any] | None = None
        self._sorted_aliases: list[tuple[str, str]] = []
        self._sorted_states: list[tuple[str, str]] = []
        self._sorted_districts: list[tuple[str, list[str]]] = []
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

            dist_to_states: dict[str, list[str]] = {}
            for st, dists in self.bundle.get("districts_by_state", {}).items():
                for d in dists:
                    d_low = d.strip().lower()
                    if len(d_low) >= 4:
                        dist_to_states.setdefault(d_low, []).append(st)
            self._sorted_districts = sorted(dist_to_states.items(), key=lambda x: len(x[0]), reverse=True)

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
        """Extract commodity, state, district, offered price, unit, quantity, payment days, and urgency."""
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
        if self.bundle:
            if state:
                for d in sorted(self.bundle.get("districts_by_state", {}).get(state, []), key=len, reverse=True):
                    if len(d) >= 4 and re.search(rf"\b{re.escape(d.lower())}\b", low):
                        district = d
                        break
            else:
                # Resolve district even when user omitted the state name (e.g., "Narsinghpur" -> Madhya Pradesh)
                for d_low, candidate_states in self._sorted_districts:
                    if re.search(rf"\b{re.escape(d_low)}\b", low):
                        district = d_low.title()
                        state = self._pick_best_state_for_commodity(commodity, candidate_states)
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

        # Payment delay / credit days
        payment_days = None
        pm = re.search(r"(\d+)\s*(?:day|days|din)\b", low)
        if pm:
            try:
                payment_days = int(pm.group(1))
            except ValueError:
                pass
        elif re.search(r"\b(credit|udhar|delayed payment|after delivery)\b", low):
            payment_days = 15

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
            "payment_days": payment_days,
            "urgency": urgency,
        }

    def _pick_best_state_for_commodity(self, commodity: str | None, candidate_states: list[str]) -> str:
        if not candidate_states:
            return ""
        if len(candidate_states) == 1 or not commodity or not self.bundle:
            return candidate_states[0]
        c_low = commodity.lower()
        cs_stats = self.bundle.get("commodity_state_stats", {})
        best_state = candidate_states[0]
        best_count = -1
        for st in candidate_states:
            cnt = cs_stats.get(f"{c_low}||{st.lower()}", {}).get("count", 0)
            if cnt > best_count:
                best_count = cnt
                best_state = st
        return best_state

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
        payment_days: int | None = None,
    ) -> dict[str, Any] | None:
        """Compute fair mandi benchmark, MSP floor, bridge price, and seller counter-offer."""
        if not self.bundle or not commodity:
            return None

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

        recent_med = float(stats_entry.get("recent_median") or stats_entry["median"])
        components = [recent_med]
        weights = [0.5]
        if seasonal_anchor:
            components.append(float(seasonal_anchor))
            weights.append(0.25)
        if ml_pred_quintal:
            components.append(ml_pred_quintal)
            weights.append(0.25)
        modal_quintal = sum(c * w for c, w in zip(components, weights)) / sum(weights)

        p25_quintal = float(stats_entry["p25"])
        p75_quintal = float(stats_entry["p75"])
        trend = stats_entry.get("trend", "stable")
        trend_pct = float(stats_entry.get("trend_pct", 0.0))

        # Infer unit if user provided an offered price without an explicit unit
        resolved_unit = unit
        if offered_price is not None and not resolved_unit:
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

        # Official Government MSP check
        msp_quintal = CROP_MSP_QUINTAL.get(canonical)
        msp_unit = (msp_quintal / divisor) if msp_quintal else None

        # Bridge price (middle-ground fair settlement), respecting MSP floor when available
        if trend == "rising" and urgency != "high":
            bridge_price = market_unit_price * 1.02
        elif trend == "falling" or urgency == "high":
            bridge_price = market_unit_price * 0.98
        else:
            bridge_price = market_unit_price

        if msp_unit is not None:
            bridge_price = max(bridge_price, msp_unit)

        # Delayed credit risk premium (15+ days delayed payment adds financing risk for seller)
        credit_premium = 1.02 if (payment_days is not None and payment_days >= 15) else 1.0

        # Seller's opening counter-offer is ALWAYS >= bridge_price (gives negotiation room)
        if trend == "rising" and urgency != "high":
            margin = 1.04
        elif trend == "falling" or urgency == "high":
            margin = 1.02
        else:
            margin = 1.03

        opening_counter = bridge_price * margin * credit_premium
        if p75_unit > bridge_price:
            opening_counter = max(opening_counter, min(p75_unit, bridge_price * 1.06))

        if offered_price is not None and offered_price >= opening_counter:
            opening_counter = offered_price

        fair_low = max(bridge_price * 0.98, msp_unit) if msp_unit is not None else min(bridge_price, max(p25_unit, market_unit_price * 0.94))
        fair_high = max(opening_counter, bridge_price)

        diff_pct = None
        improvement_pct = None
        below_msp = False
        if offered_price is not None and offered_price > 0:
            diff_pct = ((offered_price - market_unit_price) / market_unit_price) * 100.0
            improvement_pct = ((opening_counter - offered_price) / offered_price) * 100.0
            if msp_unit is not None and offered_price < msp_unit:
                below_msp = True

        return {
            "commodity": canonical,
            "state": canonical_state or "All India",
            "district": district or "",
            "unit": resolved_unit,
            "market_price": round(market_unit_price, 2),
            "p25_price": round(p25_unit, 2),
            "p75_price": round(p75_unit, 2),
            "msp_price": round(msp_unit, 2) if msp_unit is not None else None,
            "below_msp": below_msp,
            "fair_low": round(min(fair_low, fair_high), 2),
            "fair_high": round(max(fair_low, fair_high), 2),
            "bridge_price": round(bridge_price, 2),
            "suggested_price": round(opening_counter, 2),
            "offered_price": round(offered_price, 2) if offered_price is not None else None,
            "difference_pct": round(diff_pct, 2) if diff_pct is not None else None,
            "improvement_pct": round(improvement_pct, 2) if improvement_pct is not None else None,
            "trend": trend,
            "trend_pct": trend_pct,
            "urgency": urgency,
            "payment_days": payment_days,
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

    def get_known_locations(self) -> tuple[set[str], set[str]]:
        """Return lowercase sets of known states and districts for hallucination checks."""
        if not self.bundle:
            return set(), set()
        states = {s.lower() for s in self.bundle.get("states", [])}
        districts = {
            d.lower()
            for dists in self.bundle.get("districts_by_state", {}).values()
            for d in dists
            if len(d) >= 5
        }
        return states, districts

    def format_prompt_context(self, analysis: dict[str, Any]) -> str:
        """Format verified Agmarknet data into an LLM grounding block."""
        unit = analysis["unit"]
        loc = analysis["state"] + (f" ({analysis['district']})" if analysis["district"] else "")
        lines = [
            "[Verified Agmarknet Crop & Mandi Model Data]",
            f"- Commodity: {analysis['commodity']}",
            f"- Region: {loc}",
            f"- Unit: {unit}",
            f"- Mandi Modal Benchmark: Rs {analysis['market_price']:,.2f} {unit}",
            f"- Typical Mandi Spread (25th-75th pct): Rs {analysis['p25_price']:,.2f} - Rs {analysis['p75_price']:,.2f} {unit}",
            f"- Bridge Settlement Target: Rs {analysis['bridge_price']:,.2f} {unit}",
            f"- Recommended Opening Counter-Offer: Rs {analysis['suggested_price']:,.2f} {unit}",
            f"- Fair Counter-Offer Range: Rs {analysis['fair_low']:,.2f} - Rs {analysis['fair_high']:,.2f} {unit}",
            f"- Market Trend (60d): {analysis['trend']} ({analysis['trend_pct']:+.1f}%)",
            f"- Sample Support: {analysis['sample_count']:,} mandi records",
        ]
        if analysis.get("msp_price") is not None:
            lines.append(f"- Official 2026-27 Government MSP Floor: Rs {analysis['msp_price']:,.2f} {unit}")
        if analysis["offered_price"] is not None:
            lines.append(
                f"- Buyer Offered Price: Rs {analysis['offered_price']:,.2f} {unit} "
                f"({analysis['difference_pct']:+.2f}% vs mandi modal)"
            )
        if analysis.get("payment_days"):
            lines.append(f"- Mentioned Payment Delay: {analysis['payment_days']} days (increases seller credit risk)")
        return "\n".join(lines)

    def build_fallback_analyze_response(self, text: str, analysis: dict[str, Any] | None) -> AnalyzeResponse:
        """Deterministic fallback response grounded in Agmarknet, MSP floor, and practical mandi rules."""
        if not analysis:
            return AnalyzeResponse(
                risk_score=50,
                risk_level="medium",
                risks=[
                    RiskItem(
                        title="Incomplete Crop or Deal Details",
                        severity="medium",
                        description="Mention the crop name, state or mandi, quality/moisture grade, quantity, and offered price for an accurate mandi comparison.",
                        clause_ref="Input Context",
                    )
                ],
                summary="Could not identify a specific crop or market details. Please specify the commodity, state/mandi, and offered rate.",
                confidence="low",
            )

        diff = analysis["difference_pct"]
        below_msp = analysis.get("below_msp", False)
        pdays = analysis.get("payment_days")

        risk_score = 25
        if below_msp:
            risk_score = max(risk_score, 85)
        if diff is not None:
            if diff <= -12:
                risk_score = max(risk_score, 80)
            elif diff <= -4:
                risk_score = max(risk_score, 60)
            elif diff < 0:
                risk_score = max(risk_score, 45)
        if pdays and pdays >= 15:
            risk_score = min(95, risk_score + 15)

        risk_level = "high" if risk_score >= 70 else ("medium" if risk_score >= 40 else "low")
        unit = analysis["unit"]
        loc = f"{analysis['district']}, {analysis['state']}" if analysis["district"] else analysis["state"]

        risks: list[RiskItem] = []
        if below_msp and analysis.get("msp_price") is not None:
            risks.append(
                RiskItem(
                    title="Below Government MSP Floor",
                    severity="high",
                    description=(
                        f"Offered price (Rs {analysis['offered_price']:,.2f} {unit}) is below the official 2026-27 "
                        f"Government MSP of Rs {analysis['msp_price']:,.2f} {unit}. Check nearby procurement centers before accepting."
                    ),
                    clause_ref="MSP Floor",
                )
            )
        if diff is not None and diff < -2:
            risks.append(
                RiskItem(
                    title="Below-Mandi Offer Price",
                    severity="high" if diff <= -12 else "medium",
                    description=(
                        f"Offered rate (Rs {analysis['offered_price']:,.2f} {unit}) is {abs(diff):.1f}% below the "
                        f"{loc} Agmarknet modal benchmark (Rs {analysis['market_price']:,.2f} {unit})."
                    ),
                    clause_ref="Price Benchmark",
                )
            )
        if pdays and pdays >= 15:
            risks.append(
                RiskItem(
                    title="Delayed Payment Credit Risk",
                    severity="high" if pdays >= 30 else "medium",
                    description=(
                        f"A {pdays}-day payment window transfers working-capital financing and default risk to the seller. "
                        "Delayed settlement should carry a higher price or an immediate advance."
                    ),
                    clause_ref="Payment Terms",
                )
            )
        if analysis["trend"] != "stable":
            risks.append(
                RiskItem(
                    title=f"{analysis['trend'].title()} Mandi Price Trend",
                    severity="medium",
                    description=(
                        f"Recent 60-day {analysis['commodity']} prices in {analysis['state']} show a {analysis['trend']} trend "
                        f"({analysis['trend_pct']:+.1f}%). Confirm morning auction bids at 2-3 nearby mandis."
                    ),
                    clause_ref="Market Trend",
                )
            )
        if not risks:
            risks.append(
                RiskItem(
                    title="Grade and Realization Verification",
                    severity="low",
                    description=(
                        f"Price aligns with {loc} Agmarknet data (spread Rs {analysis['p25_price']:,.2f}-Rs {analysis['p75_price']:,.2f}). "
                        "Verify moisture content, FAQ grade, weighing, and net freight/commission deductions."
                    ),
                    clause_ref="Quality & Deductions",
                )
            )

        offered_str = f"Rs {analysis['offered_price']:,.2f}" if analysis["offered_price"] is not None else "Not specified"
        diff_str = f"{analysis['difference_pct']:+.2f}%" if analysis["difference_pct"] is not None else "N/A"
        imp_str = f"{analysis['improvement_pct']:+.2f}%" if analysis["improvement_pct"] is not None else ""

        reasoning = [
            f"Agmarknet {loc} modal benchmark is Rs {analysis['market_price']:,.2f} {unit} (25th-75th pct spread: Rs {analysis['p25_price']:,.2f} - Rs {analysis['p75_price']:,.2f}) across {analysis['sample_count']:,} records.",
            f"Recent 60-day trend is {analysis['trend']} ({analysis['trend_pct']:+.1f}%); opening counter-offer is set at Rs {analysis['suggested_price']:,.2f} {unit} above the Rs {analysis['bridge_price']:,.2f} settlement target.",
        ]
        if analysis.get("msp_price") is not None:
            reasoning.append(
                f"Anchored above the official 2026-27 Government MSP floor of Rs {analysis['msp_price']:,.2f} {unit}."
            )

        points = [
            f"Open with Rs {analysis['suggested_price']:,.2f} {unit} (aiming to settle within Rs {analysis['fair_low']:,.2f} - Rs {analysis['fair_high']:,.2f} {unit} around the Rs {analysis['bridge_price']:,.2f} bridge rate).",
            "Verify lot moisture/FAQ grade, clean grading, and digital weighment first so quality deductions cannot cut your net realization.",
            "Tie payment terms directly to price: require immediate UPI/RTGS at pickup for the bridge rate, or add a credit premium for delayed payment.",
        ]
        if analysis.get("msp_price") is not None:
            points.append(
                f"Check nearby FCI/NAFED/state MSP procurement centers (MSP Rs {analysis['msp_price']:,.2f} {unit}) as leverage against low private bids."
            )

        summary = (
            f"For {analysis['commodity']} in {loc}, the Agmarknet modal benchmark is Rs {analysis['market_price']:,.2f} {unit} "
            f"({analysis['trend']} trend, {analysis['trend_pct']:+.1f}%). "
            f"Open your counter-offer at Rs {analysis['suggested_price']:,.2f} {unit} to settle within the fair range of "
            f"Rs {analysis['fair_low']:,.2f} - Rs {analysis['fair_high']:,.2f} {unit} (bridge target: Rs {analysis['bridge_price']:,.2f})."
        )
        if analysis.get("msp_price") is not None:
            summary += f" Protected above the 2026-27 Government MSP floor of Rs {analysis['msp_price']:,.2f} {unit}."

        return AnalyzeResponse(
            risk_score=risk_score,
            risk_level=risk_level,
            risks=risks,
            market_comparison=MarketComparison(
                commodity=analysis["commodity"],
                unit=unit,
                market_price=f"Rs {analysis['market_price']:,.2f}",
                offered_price=offered_str,
                difference=diff_str,
            ),
            suggested_price=f"Rs {analysis['suggested_price']:,.2f}",
            improvement_pct=imp_str,
            confidence="high",
            price_reasoning=reasoning,
            negotiation_points=points,
            summary=summary,
        )

    def build_fallback_negotiate_response(self, analysis: dict[str, Any] | None) -> NegotiateResponse:
        if not analysis:
            return NegotiateResponse(
                advice="Please provide crop name, state or mandi, quantity, and offered price so I can compute Agmarknet benchmarks and MSP floors.",
                confidence="low",
            )
        unit = analysis["unit"]
        loc = f"{analysis['district']}, {analysis['state']}" if analysis["district"] else analysis["state"]
        msp_note = (
            f" Official 2026-27 Government MSP floor is Rs {analysis['msp_price']:,.2f} {unit}."
            if analysis.get("msp_price") is not None
            else ""
        )
        return NegotiateResponse(
            advice=(
                f"For {analysis['commodity']} in {loc}, Agmarknet data shows a modal benchmark of Rs {analysis['market_price']:,.2f} {unit} "
                f"(60-day trend: {analysis['trend']} {analysis['trend_pct']:+.1f}%).{msp_note} "
                f"Open your counter-offer at Rs {analysis['suggested_price']:,.2f} {unit} and aim to settle near the "
                f"bridge price of Rs {analysis['bridge_price']:,.2f} {unit} (fair range: Rs {analysis['fair_low']:,.2f} - Rs {analysis['fair_high']:,.2f})."
            ),
            suggested_price=f"Rs {analysis['suggested_price']:,.2f} {unit}",
            negotiation_tips=[
                f"Quote the {loc} mandi benchmark (Rs {analysis['market_price']:,.2f} {unit}) and counter at Rs {analysis['suggested_price']:,.2f} {unit}.",
                "Verify moisture level, FAQ quality grade, and freight/mandi charges before comparing net realization across nearby mandis.",
                "Require same-day UPI/RTGS at delivery; delayed credit should require a higher per-quintal rate.",
            ],
            market_insights=(
                f"{analysis['sample_count']:,} Agmarknet records | Spread (p25-p75): Rs {analysis['p25_price']:,.2f} - Rs {analysis['p75_price']:,.2f} {unit} | "
                f"Trend: {analysis['trend']} ({analysis['trend_pct']:+.1f}%)."
            ),
            confidence="high",
        )


market_price_service = MarketPriceService()
