"""
Crop & Agmarknet Mandi Fair-Price Analysis Service (v2).

Combines:
  1. RuntimePriceEngine v2 (price_bundle.joblib, <1 ms, zero sklearn/pandas at runtime)
  2. Optional Live data.gov.in Agmarknet Daily Mandi API lookup (6h in-memory TTL cache)
  3. Official 2026-27 Government of India MSP Floors, Hindi/English crop aliases,
     reverse district->state lookup, and contradiction-free counter-offer math.
"""

from __future__ import annotations

import logging
import math
import re
from pathlib import Path
from typing import Any

from app.models.schemas import (
    AnalyzeResponse,
    MarketComparison,
    NegotiateResponse,
    RiskItem,
)
from app.services.live_mandi_service import live_mandi_service
from app.services.price_engine import RuntimePriceEngine

logger = logging.getLogger(__name__)

BUNDLE_PATH = Path(__file__).resolve().parent.parent / "artifacts" / "price_bundle.joblib"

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

CROP_ALIASES: dict[str, str] = {
    "wheat": "Wheat",
    "gehun": "Wheat",
    "gehu": "Wheat",
    "kanak": "Wheat",
    "rice": "Rice",
    "chawal": "Rice",
    "paddy": "Paddy (Common)",
    "dhan": "Paddy (Common)",
    "basmati": "Paddy (Basmati)",
    "onion": "Onion",
    "pyaz": "Onion",
    "pyaj": "Onion",
    "kanda": "Onion",
    "tomato": "Tomato",
    "tamatar": "Tomato",
    "potato": "Potato",
    "aloo": "Potato",
    "alu": "Potato",
    "mustard": "Mustard",
    "sarson": "Mustard",
    "arhar": "Arhar (Tur/Red Gram)(Whole)",
    "tur": "Arhar (Tur/Red Gram)(Whole)",
    "toor": "Arhar (Tur/Red Gram)(Whole)",
    "tur dal": "Arhar Dal (Tur Dal)",
    "arhar dal": "Arhar Dal (Tur Dal)",
    "chana": "Bengal Gram (Gram)(Whole)",
    "gram": "Bengal Gram (Gram)(Whole)",
    "chana dal": "Bengal Gram Dal (Chana Dal)",
    "chickpea": "Kabuli Chana (Chickpeas-White)",
    "kabuli chana": "Kabuli Chana (Chickpeas-White)",
    "green chilli": "Green Chilli",
    "chilli": "Green Chilli",
    "mirch": "Green Chilli",
    "hari mirch": "Green Chilli",
    "lal mirch": "Dry Chillies",
    "dry chilli": "Dry Chillies",
    "garlic": "Garlic",
    "lahsun": "Garlic",
    "ginger": "Ginger (Green)",
    "adrak": "Ginger (Green)",
    "cabbage": "Cabbage",
    "patta gobhi": "Cabbage",
    "band gobhi": "Cabbage",
    "cauliflower": "Cauliflower",
    "phool gobhi": "Cauliflower",
    "gobhi": "Cauliflower",
    "brinjal": "Brinjal",
    "baingan": "Brinjal",
    "eggplant": "Brinjal",
    "bhindi": "Bhindi (Ladies Finger)",
    "okra": "Bhindi (Ladies Finger)",
    "ladies finger": "Bhindi (Ladies Finger)",
    "lady finger": "Bhindi (Ladies Finger)",
    "cotton": "Cotton",
    "kapas": "Cotton",
    "soybean": "Soyabean",
    "soyabean": "Soyabean",
    "soya": "Soyabean",
    "maize": "Maize",
    "corn": "Maize",
    "makka": "Maize",
    "bhutta": "Maize",
    "sugarcane": "Sugarcane",
    "ganna": "Sugarcane",
    "turmeric": "Turmeric",
    "haldi": "Turmeric",
    "banana": "Banana",
    "kela": "Banana",
    "apple": "Apple",
    "seb": "Apple",
    "mango": "Mango",
    "aam": "Mango",
    "coconut": "Coconut",
    "nariyal": "Coconut",
    "bajra": "Bajra (Pearl Millet/Cumbu)",
    "pearl millet": "Bajra (Pearl Millet/Cumbu)",
    "peas": "Peas Wet",
    "matar": "Peas Wet",
    "green peas": "Green Peas",
    "carrot": "Carrot",
    "gajar": "Carrot",
    "groundnut": "Groundnut",
    "moongfali": "Groundnut",
    "mungfali": "Groundnut",
    "capsicum": "Capsicum",
    "shimla mirch": "Capsicum",
    "pumpkin": "Pumpkin",
    "kaddu": "Pumpkin",
    "cucumber": "Cucumbar (Kheera)",
    "kheera": "Cucumbar (Kheera)",
    "bitter gourd": "Bitter gourd",
    "karela": "Bitter gourd",
    "bottle gourd": "Bottle gourd",
    "lauki": "Bottle gourd",
    "radish": "Raddish",
    "mooli": "Raddish",
    "lemon": "Lemon",
    "nimbu": "Lemon",
    "coriander": "Coriander (Leaves)",
    "dhaniya": "Coriander (Leaves)",
}

# Official Government of India MSP (INR per quintal) for 2026-27 marketing seasons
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
    """Predicts fair crop prices using PriceEngine v2 + optional live data.gov.in feed."""

    def __init__(self, bundle_path: Path = BUNDLE_PATH) -> None:
        self.bundle_path = bundle_path
        self.engine: RuntimePriceEngine | None = None
        self._sorted_aliases: list[tuple[str, str]] = []
        self._sorted_states: list[tuple[str, str]] = []
        self._sorted_districts: list[tuple[str, list[str]]] = []
        self._load()

    def _load(self) -> None:
        if not self.bundle_path.exists():
            logger.warning("Price bundle not found at %s; market model inactive.", self.bundle_path)
            return
        try:
            self.engine = RuntimePriceEngine.load(self.bundle_path)
            commodities = self.engine.names.get("Commodity", [])
            aliases = dict(CROP_ALIASES)
            for comm in commodities:
                low = comm.lower()
                aliases.setdefault(low, comm)
                base = low.split("(")[0].strip()
                if base:
                    aliases.setdefault(base, comm)
            self._sorted_aliases = sorted(
                ((k.lower(), v) for k, v in aliases.items() if len(k) >= 3),
                key=lambda x: len(x[0]),
                reverse=True,
            )

            states = self.engine.names.get("State", [])
            state_map = {s.lower(): s for s in states}
            state_map.update({k.lower(): v for k, v in STATE_ALIASES.items()})
            self._sorted_states = sorted(state_map.items(), key=lambda x: len(x[0]), reverse=True)

            dist_to_states: dict[str, list[str]] = {}
            for st, dists in self.engine.names.get("districts_by_state", {}).items():
                for d in dists:
                    d_low = d.strip().lower()
                    if len(d_low) >= 4:
                        dist_to_states.setdefault(d_low, []).append(st)
            self._sorted_districts = sorted(dist_to_states.items(), key=lambda x: len(x[0]), reverse=True)

            logger.info(
                "Loaded PriceEngine v2 (%d commodities, %d states, data_through=%s, live_api=%s)",
                len(commodities),
                len(states),
                self.engine.meta.get("data_through", "unknown"),
                live_mandi_service.is_enabled,
            )
        except Exception as exc:
            logger.error("Failed to load PriceEngine v2 bundle: %s", exc)
            self.engine = None

    @property
    def is_ready(self) -> bool:
        return self.engine is not None

    def get_metadata(self) -> dict[str, Any]:
        if not self.engine:
            return {"ready": False}
        commodities = self.engine.names.get("Commodity", [])
        states = self.engine.names.get("State", [])
        return {
            "ready": True,
            "engine_version": "v2",
            "live_mandi_api_enabled": live_mandi_service.is_enabled,
            "data_through": self.engine.meta.get("data_through"),
            "built_rows": self.engine.meta.get("built_rows"),
            "commodities_count": len(commodities),
            "states_count": len(states),
            "sample_commodities": commodities[:20],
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
        if self.engine:
            dbs = self.engine.names.get("districts_by_state", {})
            if state:
                for d in sorted(dbs.get(state, []), key=len, reverse=True):
                    if len(d) >= 4 and re.search(rf"\b{re.escape(d.lower())}\b", low):
                        district = d
                        break
            else:
                for d_low, candidate_states in self._sorted_districts:
                    if re.search(rf"\b{re.escape(d_low)}\b", low):
                        district = d_low.title()
                        state = self._pick_best_state(commodity, candidate_states)
                        break

        unit = None
        if re.search(r"(/|\bper\b)\s*(kg|kilo|kilogram)\b", low):
            unit = "per kg"
        elif re.search(r"(/|\bper\b)\s*(quintal|qtl|kwintal)\b", low):
            unit = "per quintal"
        elif re.search(r"(/|\bper\b)\s*(ton|tonne|mt)\b", low):
            unit = "per ton"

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

        quantity = ""
        qm = re.search(r"(\d+(?:\.\d+)?)\s*(kg|kilo|quintal|qtl|ton|tonne|bags?)\b", low)
        if qm:
            quantity = f"{qm.group(1)} {qm.group(2)}"

        payment_days = None
        pm = re.search(r"(\d+)\s*(?:day|days|din)\b", low)
        if pm:
            try:
                payment_days = int(pm.group(1))
            except ValueError:
                pass
        elif re.search(r"\b(credit|udhar|delayed payment|after delivery)\b", low):
            payment_days = 15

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

    def _pick_best_state(self, commodity: str | None, candidate_states: list[str]) -> str:
        if not candidate_states:
            return ""
        if len(candidate_states) == 1 or not commodity or not self.engine:
            return candidate_states[0]
        # Prefer the candidate state where the commodity has a fresh quote
        best_state = candidate_states[0]
        best_obs = -1
        for st in candidate_states:
            q = self.engine.quote(commodity, state=st)
            if q.get("ok") and q.get("n_obs", 0) > best_obs:
                best_obs = q["n_obs"]
                best_state = st
        return best_state

    def predict_fair_price(
        self,
        commodity: str,
        state: str | None = None,
        district: str | None = None,
        market: str | None = None,
        variety: str = "Other",
        month: int | None = None,
        year: int | None = None,
        offered_price: float | None = None,
        unit: str | None = None,
        urgency: str = "medium",
        payment_days: int | None = None,
    ) -> dict[str, Any] | None:
        """Compute fair mandi benchmark using live data.gov.in (if enabled) + PriceEngine v2 + MSP floor."""
        if not self.engine or not commodity:
            return None

        canonical = self._resolve_commodity(commodity)
        if not canonical:
            return None
        canonical_state = self._resolve_state(state) if state else None

        # 1. Offline tuned PriceEngine v2 quote (gives calibrated 80% halfwidth & 60d trend)
        q = self.engine.quote(
            commodity=canonical,
            state=canonical_state,
            district=district,
            market=market,
            variety=variety if variety != "Other" else None,
        )
        if not q.get("ok"):
            # Retry without district/variety if narrow match didn't trigger
            q = self.engine.quote(commodity=canonical, state=canonical_state)
        if not q.get("ok"):
            return None

        modal_quintal = float(q["fair_price"])
        p25_quintal = float(q["p25_price"])
        p75_quintal = float(q["p75_price"])
        range_lo_q = float(q["range_low"])
        range_hi_q = float(q["range_high"])
        sample_count = int(q["n_obs"])
        source_tag = f"PriceEngine v2 ({q['source']})"

        # 2. Live data.gov.in Agmarknet API overlay (when DATA_GOV_API_KEY is set)
        live = live_mandi_service.quote_live(
            commodity=canonical,
            state=canonical_state,
            district=q.get("district") or district,
            market=market,
            price_validator=self.engine.is_valid_price,
        )
        if live:
            modal_quintal = live["modal_quintal"]
            p25_quintal = live["p25_quintal"]
            p75_quintal = live["p75_quintal"]
            sample_count = live["n_obs"]
            hw = max(0.05, math.log(max(range_hi_q, modal_quintal) / max(q["fair_price"], 1.0)))
            range_lo_q = modal_quintal * math.exp(-hw)
            range_hi_q = modal_quintal * math.exp(hw)
            source_tag = f"data.gov.in live ({live['tier']}, {live['arrival_date'] or 'latest'})"

        trend = q["trend"]
        trend_pct = float(q["trend_pct"])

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
        band_lo_unit = range_lo_q / divisor
        band_hi_unit = range_hi_q / divisor

        # Official 2026-27 Government MSP floor
        msp_quintal = CROP_MSP_QUINTAL.get(canonical)
        msp_unit = (msp_quintal / divisor) if msp_quintal else None

        # Bridge price (fair middle-ground settlement), protected by MSP floor
        if trend == "rising" and urgency != "high":
            bridge_price = market_unit_price * 1.02
        elif trend == "falling" or urgency == "high":
            bridge_price = market_unit_price * 0.98
        else:
            bridge_price = market_unit_price

        if msp_unit is not None:
            bridge_price = max(bridge_price, msp_unit)

        credit_premium = 1.02 if (payment_days is not None and payment_days >= 15) else 1.0
        margin = 1.04 if (trend == "rising" and urgency != "high") else (1.02 if (trend == "falling" or urgency == "high") else 1.03)
        opening_counter = bridge_price * margin * credit_premium
        if p75_unit > bridge_price:
            opening_counter = max(opening_counter, min(p75_unit, bridge_price * 1.06))

        if offered_price is not None and offered_price >= opening_counter:
            opening_counter = offered_price

        fair_low = (
            max(bridge_price * 0.98, msp_unit)
            if msp_unit is not None
            else max(band_lo_unit, min(bridge_price, p25_unit))
        )
        fair_high = max(opening_counter, bridge_price, min(band_hi_unit, opening_counter * 1.05))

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
            "state": q["state"],
            "district": q.get("district") or (district or ""),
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
            "sample_count": sample_count,
            "source_tag": source_tag,
            "modal_quintal": round(modal_quintal, 2),
        }

    def _resolve_commodity(self, name: str) -> str | None:
        if not self.engine or not name:
            return None
        low = name.strip().lower()
        for alias, canonical in self._sorted_aliases:
            if alias == low:
                return canonical
        for alias, canonical in self._sorted_aliases:
            if alias in low or low in alias:
                return canonical
        return self.engine._resolve("Commodity", name)

    def _resolve_state(self, name: str) -> str | None:
        if not self.engine or not name:
            return None
        low = name.strip().lower()
        for s_alias, canonical in self._sorted_states:
            if s_alias == low or s_alias in low:
                return canonical
        return self.engine._resolve("State", name)

    def get_known_locations(self) -> tuple[set[str], set[str]]:
        if not self.engine:
            return set(), set()
        states = {str(s).lower() for s in self.engine.names.get("State", [])}
        districts = {
            str(d).lower()
            for dists in self.engine.names.get("districts_by_state", {}).values()
            for d in dists
            if len(str(d)) >= 5
        }
        return states, districts

    def format_prompt_context(self, analysis: dict[str, Any]) -> str:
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
            f"- Source: {analysis['source_tag']} ({analysis['sample_count']:,} observations)",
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
                        f"{loc} Agmarknet benchmark (Rs {analysis['market_price']:,.2f} {unit})."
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
            f"{analysis['source_tag']} benchmark for {loc} is Rs {analysis['market_price']:,.2f} {unit} (25th-75th pct spread: Rs {analysis['p25_price']:,.2f} - Rs {analysis['p75_price']:,.2f}).",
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
            f"For {analysis['commodity']} in {loc}, the {analysis['source_tag']} benchmark is Rs {analysis['market_price']:,.2f} {unit} "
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
                f"For {analysis['commodity']} in {loc}, {analysis['source_tag']} shows a modal benchmark of Rs {analysis['market_price']:,.2f} {unit} "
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
                f"Source: {analysis['source_tag']} ({analysis['sample_count']:,} obs) | Spread (p25-p75): Rs {analysis['p25_price']:,.2f} - Rs {analysis['p75_price']:,.2f} {unit} | "
                f"Trend: {analysis['trend']} ({analysis['trend_pct']:+.1f}%)."
            ),
            confidence="high",
        )


market_price_service = MarketPriceService()
