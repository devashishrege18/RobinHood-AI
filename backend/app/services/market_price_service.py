"""
Crop & Agmarknet Mandi Fair-Price Analysis Service (v2).

Combines:
  1. RuntimePriceEngine v2 (price_bundle.joblib, <1 ms, zero sklearn/pandas at runtime)
  2. Optional Live data.gov.in Agmarknet Daily Mandi API lookup (6h in-memory TTL cache)
  3. Separate Official CACP MSP Reference vs Verified Procurement vs Configurable Seller Policy
  4. Unit-safe offer extraction, strictly monotonic negotiation hierarchy, null-safe
     potential_improvement math, and contradiction-free English/Hindi/Hinglish scripts.
"""

from __future__ import annotations

import datetime as dt
import logging
import math
import re
from pathlib import Path
from typing import Any

from app.config import settings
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
    "bihar": "Bihar",
    "rajasthan": "Rajasthan",
    "punjab": "Punjab",
    "haryana": "Haryana",
    "gujarat": "Gujarat",
    "karnataka": "Karnataka",
    "मध्य प्रदेश": "Madhya Pradesh",
    "महाराष्ट्र": "Maharashtra",
    "उत्तर प्रदेश": "Uttar Pradesh",
    "आंध्र प्रदेश": "Andhra Pradesh",
    "राजस्थान": "Rajasthan",
    "पंजाब": "Punjab",
    "हरियाणा": "Haryana",
    "बिहार": "Bihar",
    "गुजरात": "Gujarat",
    "कर्नाटक": "Karnataka",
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
    "गेहूँ": "Wheat",
    "गेहूं": "Wheat",
    "धान": "Paddy (Common)",
    "चावल": "Rice",
    "प्याज": "Onion",
    "प्याज़": "Onion",
    "टमाटर": "Tomato",
    "आलू": "Potato",
    "सरसों": "Mustard",
    "चना": "Bengal Gram (Gram)(Whole)",
    "अरहर": "Arhar (Tur/Red Gram)(Whole)",
    "तूर": "Arhar (Tur/Red Gram)(Whole)",
    "मूंग": "Green Gram (Moong)(Whole)",
    "उड़द": "Black Gram (Urd Beans)(Whole)",
    "मूंगफली": "Groundnut",
    "मक्का": "Maize",
    "कपास": "Cotton",
    "सोयाबीन": "Soyabean",
    "बाजरा": "Bajra (Pearl Millet/Cumbu)",
    "ज्वार": "Jowar (Sorghum)",
}

_DEVANAGARI_DIGITS = str.maketrans("०१२३४५६७८९", "0123456789")

_NUMBER_WORD_PAIRS: tuple[tuple[str, float], ...] = (
    ("twenty five hundred", 2500.0),
    ("twenty four hundred", 2400.0),
    ("twenty three hundred", 2300.0),
    ("twenty two hundred", 2200.0),
    ("twenty one hundred", 2100.0),
    ("two thousand six hundred", 2600.0),
    ("two thousand five hundred", 2500.0),
    ("two thousand four hundred", 2400.0),
    ("two thousand three hundred", 2300.0),
    ("two thousand two hundred", 2200.0),
    ("two thousand one hundred", 2100.0),
    ("two thousand", 2000.0),
    ("eighteen hundred", 1800.0),
    ("nineteen hundred", 1900.0),
    ("पच्चीस सौ", 2500.0),
    ("चौबीस सौ", 2400.0),
    ("तेईस सौ", 2300.0),
    ("बाईस सौ", 2200.0),
    ("इक्कीस सौ", 2100.0),
    ("अठारह सौ", 1800.0),
    ("दो हजार पांच सौ", 2500.0),
    ("दो हजार दो सौ", 2200.0),
    ("दो हजार", 2000.0),
)


def _replace_spoken_numbers(text: str) -> str:
    out = text
    for phrase, num in _NUMBER_WORD_PAIRS:
        out = out.replace(phrase, str(int(num)))
    return out


def _match_alias_in_text(alias: str, text_low: str) -> bool:
    """Word-boundary match that safely handles Unicode Devanagari vowel matras."""
    if alias.isascii():
        return bool(re.search(rf"\b{re.escape(alias)}\b", text_low))
    return bool(re.search(rf"(?:^|[\s,.;:!?()\[\]/\"'₹-]){re.escape(alias)}(?=$|[\s,.;:!?()\[\]/\"'₹-])", text_low))

# Official Government of India CACP MSP (INR per quintal) ONLY for eligible notified raw crops.
# Milled Rice, Basmati export varieties, and perishable horticulture crops are intentionally excluded.
CROP_MSP_ELIGIBILITY: dict[str, dict[str, Any]] = {
    "Wheat": {
        "msp_quintal": 2585.0,
        "season": "Rabi",
        "procurement_months": {3, 4, 5, 6},
        "agencies": "FCI / state procurement agencies",
        "quality_req": "FAQ grade, <=12% moisture",
    },
    "Paddy (Common)": {
        "msp_quintal": 2441.0,
        "season": "Kharif",
        "procurement_months": {10, 11, 12, 1, 2},
        "agencies": "FCI / state civil supplies",
        "quality_req": "FAQ grade, <=17% moisture",
    },
    "Paddy (Dhan)(Common)": {
        "msp_quintal": 2441.0,
        "season": "Kharif",
        "procurement_months": {10, 11, 12, 1, 2},
        "agencies": "FCI / state civil supplies",
        "quality_req": "FAQ grade, <=17% moisture",
    },
    "Maize": {
        "msp_quintal": 2410.0,
        "season": "Kharif",
        "procurement_months": {10, 11, 12, 1},
        "agencies": "NAFED / state agencies",
        "quality_req": "FAQ grade, <=14% moisture",
    },
    "Jowar (Sorghum)": {
        "msp_quintal": 4023.0,
        "season": "Kharif",
        "procurement_months": {10, 11, 12, 1},
        "agencies": "NAFED / state agencies",
        "quality_req": "FAQ grade, <=14% moisture",
    },
    "Bajra (Pearl Millet/Cumbu)": {
        "msp_quintal": 2900.0,
        "season": "Kharif",
        "procurement_months": {10, 11, 12, 1},
        "agencies": "NAFED / state agencies",
        "quality_req": "FAQ grade, <=14% moisture",
    },
    "Arhar (Tur/Red Gram)(Whole)": {
        "msp_quintal": 8450.0,
        "season": "Kharif",
        "procurement_months": {12, 1, 2, 3},
        "agencies": "NAFED / NCCF (PSS)",
        "quality_req": "FAQ grade, <=12% moisture",
    },
    "Red Gram": {
        "msp_quintal": 8450.0,
        "season": "Kharif",
        "procurement_months": {12, 1, 2, 3},
        "agencies": "NAFED / NCCF (PSS)",
        "quality_req": "FAQ grade, <=12% moisture",
    },
    "Green Gram (Moong)(Whole)": {
        "msp_quintal": 8780.0,
        "season": "Kharif",
        "procurement_months": {10, 11, 12},
        "agencies": "NAFED / NCCF (PSS)",
        "quality_req": "FAQ grade, <=12% moisture",
    },
    "Black Gram (Urd Beans)(Whole)": {
        "msp_quintal": 8200.0,
        "season": "Kharif",
        "procurement_months": {10, 11, 12, 1},
        "agencies": "NAFED / NCCF (PSS)",
        "quality_req": "FAQ grade, <=12% moisture",
    },
    "Groundnut": {
        "msp_quintal": 7517.0,
        "season": "Kharif",
        "procurement_months": {10, 11, 12, 1},
        "agencies": "NAFED / state agencies (PSS)",
        "quality_req": "FAQ pods, <=8% moisture",
    },
    "Groundnut pods (raw)": {
        "msp_quintal": 7517.0,
        "season": "Kharif",
        "procurement_months": {10, 11, 12, 1},
        "agencies": "NAFED / state agencies (PSS)",
        "quality_req": "FAQ pods, <=8% moisture",
    },
    "Soyabean": {
        "msp_quintal": 5708.0,
        "season": "Kharif",
        "procurement_months": {10, 11, 12, 1},
        "agencies": "NAFED / state agencies (PSS)",
        "quality_req": "FAQ grade, <=12% moisture",
    },
    "Cotton": {
        "msp_quintal": 8267.0,
        "season": "Kharif",
        "procurement_months": {10, 11, 12, 1, 2, 3},
        "agencies": "Cotton Corporation of India (CCI)",
        "quality_req": "FAQ grade, <=8-12% moisture",
    },
    "Mustard": {
        "msp_quintal": 6200.0,
        "season": "Rabi",
        "procurement_months": {3, 4, 5, 6},
        "agencies": "NAFED / HAFED (PSS)",
        "quality_req": "FAQ grade, <=8% moisture",
    },
    "Bengal Gram (Gram)(Whole)": {
        "msp_quintal": 5875.0,
        "season": "Rabi",
        "procurement_months": {3, 4, 5, 6},
        "agencies": "NAFED / state agencies (PSS)",
        "quality_req": "FAQ grade, <=12% moisture",
    },
}

CROP_MSP_QUINTAL: dict[str, float] = {
    k: float(v["msp_quintal"]) for k, v in CROP_MSP_ELIGIBILITY.items()
}

_NON_PRICE_UNIT_FOLLOW = (
    r"(?!\s*(?:quintals?|qtls?|kwintals?|kgs?|kilos?|kilograms?|tons?|tonnes?|mt|"
    r"bags?|bori|days?|din|%|percent|acres?|bighas?|hectares?|kms?|months?)\b)"
)


def compute_potential_improvement(
    counter_offer: float,
    offered_price: float | None,
    role: str = "seller",
) -> float | None:
    """
    Explicit percentage improvement formula vs a valid buyer/counterparty offer.

    - Seller role: ((counter_offer - offered_price) / offered_price) * 100
      Returns None if offered_price is missing, <= 0, or non-finite.
      If buyer already offered >= counter_offer, seller improvement is 0.0%.
    - Buyer role: ((offered_price - counter_offer) / offered_price) * 100
      Returns None if offered_price is missing, <= 0, or non-finite.
      If asking price is already <= counter_offer, buyer saving is 0.0%.
    """
    if offered_price is None or not math.isfinite(offered_price) or offered_price <= 0:
        return None
    if not math.isfinite(counter_offer) or counter_offer <= 0:
        return None
    if role == "buyer":
        pct = max(0.0, ((offered_price - counter_offer) / offered_price) * 100.0)
    else:
        pct = max(0.0, ((counter_offer - offered_price) / offered_price) * 100.0)
    return round(pct, 2)


def build_negotiation_scripts(analysis: dict[str, Any], role: str = "seller") -> dict[str, str]:
    """Generate contradiction-free negotiation scripts in English, Hindi, and Hinglish."""
    crop = analysis["commodity"]
    unit = analysis["unit"]
    loc = f"{analysis['district']}, {analysis['state']}" if analysis.get("district") else analysis["state"]
    market = f"Rs {analysis['market_price']:,.2f}"
    counter = f"Rs {analysis['counter_offer']:,.2f}"
    target = f"Rs {analysis['settlement_target']:,.2f}"
    low = f"Rs {analysis['fair_low']:,.2f}"
    high = f"Rs {analysis['fair_high']:,.2f}"

    if analysis.get("msp_reference") is not None:
        if analysis.get("procurement_status") == "verified_active":
            msp_en = f" Active government MSP procurement is Rs {analysis['msp_reference']:,.2f} {unit}."
            msp_hi = f" सक्रिय सरकारी MSP खरीदी Rs {analysis['msp_reference']:,.2f} {unit} है।"
            msp_hg = f" Active sarkari MSP kharidi Rs {analysis['msp_reference']:,.2f} {unit} hai."
        else:
            msp_en = (
                f" (For reference, CACP MSP is Rs {analysis['msp_reference']:,.2f} {unit} if local FAQ procurement is open.)"
            )
            msp_hi = (
                f" (जानकारी के लिए: यदि केंद्र चालू व FAQ गुणवत्ता हो तो सरकारी MSP Rs {analysis['msp_reference']:,.2f} {unit} है।)"
            )
            msp_hg = (
                f" (Reference ke liye: agar local FAQ procurement khula ho to CACP MSP Rs {analysis['msp_reference']:,.2f} {unit} hai.)"
            )
    else:
        msp_en = msp_hi = msp_hg = ""

    if role == "buyer":
        return {
            "english": (
                f"Based on {loc} mandi rates ({market} {unit} for {crop}), I can offer {counter} {unit} "
                f"for immediate UPI/cash pickup, settling up to {target} {unit} within the fair band ({low} - {high}).{msp_en}"
            ),
            "hindi": (
                f"{loc} मंडी में {crop} का औसत भाव {market} {unit} है। तुरंत UPI/नकद भुगतान के साथ मेरा ऑफर {counter} {unit} है, "
                f"और अच्छी गुणवत्ता पर {target} {unit} तक बात पक्की हो सकती है (उचित सीमा: {low} - {high})।{msp_hi}"
            ),
            "hinglish": (
                f"{loc} mandi mein {crop} ka bhav {market} {unit} chal raha hai. Turant UPI payment par main {counter} {unit} "
                f"de sakta hoon aur sahi quality par {target} {unit} tak settle kar sakte hain ({low} - {high} range mein).{msp_hg}"
            ),
        }

    return {
        "english": (
            f"The {loc} mandi benchmark for {crop} is {market} {unit}. My opening ask is {counter} {unit}, "
            f"and I can settle around {target} {unit} (fair range {low} - {high}) on clean FAQ weight and same-day UPI payment.{msp_en}"
        ),
        "hindi": (
            f"{loc} मंडी में {crop} का बाजार भाव {market} {unit} है। साफ FAQ माल व तुरंत UPI भुगतान पर मेरी शुरुआती मांग "
            f"{counter} {unit} है, और {target} {unit} के आसपास (सीमा: {low} - {high}) सौदा पक्का किया जा सकता है।{msp_hi}"
        ),
        "hinglish": (
            f"{loc} mandi mein {crop} ka rate {market} {unit} chal raha hai. Saaf FAQ maal aur turant UPI payment par "
            f"mera opening rate {counter} {unit} hai, aur {target} {unit} ke aas-paas ({low} - {high} range mein) final kar sakte hain.{msp_hg}"
        ),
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
        """Extract commodity, state, district, offered price, unit, quantity, payment days, procurement & quality signals."""
        if not text:
            return {}
        low = _replace_spoken_numbers(text.translate(_DEVANAGARI_DIGITS).lower())

        commodity = None
        for alias, canonical in self._sorted_aliases:
            if _match_alias_in_text(alias, low):
                commodity = canonical
                break

        state = None
        for s_alias, canonical_state in self._sorted_states:
            if _match_alias_in_text(s_alias, low):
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
        if re.search(r"(/|\bper\b|प्रति)\s*(kg|kilo|kilogram|kilograms|किलो|किलोग्राम)", low):
            unit = "per kg"
        elif re.search(r"(/|\bper\b|प्रति)\s*(quintal|quintals|qtl|qtls|kwintal|क्विंटल)", low):
            unit = "per quintal"
        elif re.search(r"(/|\bper\b|प्रति)\s*(ton|tons|tonne|tonnes|mt|टन)", low):
            unit = "per ton"

        # Unit-safe price extraction: support Devanagari rupees & reject quantities/durations.
        offered_price = None
        price_patterns = [
            rf"(?:rs\.?|inr|₹|रु\.?)\s*([0-9][0-9,]*(?:\.[0-9]+)?)\b{_NON_PRICE_UNIT_FOLLOW}",
            rf"\b([0-9][0-9,]*(?:\.[0-9]+)?)\s*(?:rs\.?|rupees|rupaye|रुपये|रुपए|रु\.?|inr|₹|/\s*(?:kg|qtl|quintal|ton|tonne|क्विंटल|किलो|टन))",
            rf"(?:offer(?:ed|ing)?|bid|asking|quote(?:d)?|price|rate|bhav|daam|भाव|दाम|दर)\s*(?:of|is|at|@|:)?\s*([0-9][0-9,]*(?:\.[0-9]+)?)\b{_NON_PRICE_UNIT_FOLLOW}",
        ]
        for pat in price_patterns:
            m = re.search(pat, low)
            if m:
                try:
                    val = float(m.group(1).replace(",", ""))
                    if math.isfinite(val) and 0.0 < val <= 500000.0:
                        offered_price = val
                        break
                except ValueError:
                    pass

        quantity = ""
        qm = re.search(r"(\d+(?:\.\d+)?)\s*(kgs?|kilos?|kilograms?|quintals?|qtls?|tons?|tonnes?|bags?|क्विंटल|किलो|टन)", low)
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

        procurement_verified = bool(
            re.search(
                r"\b(fci|nafed|cci|govt procurement|government procurement|msp center|procurement open|token mila|kharidi kendra)\b",
                low,
            )
            and not re.search(r"\b(no msp|procurement closed|no government center)\b", low)
        )
        quality_faq_verified = bool(
            re.search(r"\b(faq|fair average quality|grade a|clean dry|moisture\s*(?:ok|tested|within|below))\b", low)
            and not re.search(r"\b(high moisture|wet|damaged|broken|mixed variety|fungal)\b", low)
        )

        return {
            "commodity": commodity,
            "state": state,
            "district": district,
            "offered_price": offered_price,
            "unit": unit,
            "quantity": quantity,
            "payment_days": payment_days,
            "urgency": urgency,
            "procurement_verified": procurement_verified,
            "quality_faq_verified": quality_faq_verified,
        }

    def _pick_best_state(self, commodity: str | None, candidate_states: list[str]) -> str:
        if not candidate_states:
            return ""
        if len(candidate_states) == 1 or not commodity or not self.engine:
            return candidate_states[0]
        best_state = candidate_states[0]
        best_obs = -1
        for st in candidate_states:
            q = self.engine.quote(commodity, state=st)
            if q.get("ok") and q.get("n_obs", 0) > best_obs:
                best_obs = q["n_obs"]
                best_state = st
        return best_state

    def _assess_msp(
        self,
        canonical: str,
        divisor: float,
        month: int | None,
        procurement_verified: bool | None,
        quality_faq_verified: bool | None,
    ) -> dict[str, Any]:
        """Assess CACP MSP eligibility separately from active procurement availability."""
        spec = CROP_MSP_ELIGIBILITY.get(canonical)
        if not spec:
            return {
                "msp_eligible": False,
                "msp_reference": None,
                "procurement_status": "not_applicable",
                "procurement_note": f"{canonical} is not covered by official Government MSP; benchmarked purely on mandi trades.",
            }

        msp_unit = float(spec["msp_quintal"]) / divisor
        active_month = month if (month and 1 <= month <= 12) else dt.date.today().month
        in_season = active_month in spec["procurement_months"]
        proc_ok = bool(procurement_verified)
        faq_ok = bool(quality_faq_verified)

        if proc_ok and faq_ok and in_season:
            status = "verified_active"
            note = (
                f"Active {spec['season']} procurement ({spec['agencies']}) and FAQ specs ({spec['quality_req']}) "
                f"confirmed; Rs {msp_unit:,.2f} serves as an achievable procurement-backed floor."
            )
        elif in_season:
            status = "seasonal_unverified"
            note = (
                f"Official {spec['season']} CACP MSP is Rs {msp_unit:,.2f} ({spec['agencies']}, {spec['quality_req']}). "
                "Local procurement availability and lot FAQ compliance are unverified, so treat MSP as a reference benchmark rather than a guaranteed private-market price."
            )
        else:
            status = "off_season_unverified"
            note = (
                f"Official {spec['season']} CACP MSP reference is Rs {msp_unit:,.2f} ({spec['quality_req']}), "
                "currently outside the peak procurement window; private mandi bids clear on local demand."
            )

        return {
            "msp_eligible": True,
            "msp_reference": round(msp_unit, 2),
            "procurement_status": status,
            "procurement_note": note,
        }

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
        procurement_verified: bool | None = None,
        quality_faq_verified: bool | None = None,
        role: str = "seller",
    ) -> dict[str, Any] | None:
        """Compute fair mandi benchmark, MSP reference vs procurement floor, and monotonic negotiation levels."""
        if not self.engine or not commodity:
            return None

        canonical = self._resolve_commodity(commodity)
        if not canonical:
            return None
        canonical_state = self._resolve_state(state) if state else None
        norm_role = "buyer" if role in ("buyer", "customer", "retailer", "small_business") else "seller"

        # 1. Offline tuned PriceEngine v2 quote (NEVER mutated by MSP)
        q = self.engine.quote(
            commodity=canonical,
            state=canonical_state,
            district=district,
            market=market,
            variety=variety if variety != "Other" else None,
        )
        if not q.get("ok"):
            q = self.engine.quote(commodity=canonical, state=canonical_state)
        if not q.get("ok"):
            return None

        modal_quintal = float(q["fair_price"])
        p25_quintal = float(q["p25_price"])
        p75_quintal = float(q["p75_price"])
        range_lo_q = float(q["range_low"])
        range_hi_q = float(q["range_high"])
        sample_count = int(q["n_obs"])
        confidence = str(q.get("confidence", "medium"))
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
            live_tier = live.get("tier")
            spread_ratio = ((p75_quintal - p25_quintal) / modal_quintal) if modal_quintal > 0 else 1.0
            if live_tier in ("state", "national") or sample_count < 2 or hw >= 0.40 or spread_ratio > 0.50:
                confidence = "low"
            elif live_tier == "mandi" and sample_count >= 3 and hw <= 0.25 and spread_ratio <= 0.30:
                confidence = "high"
            else:
                confidence = "medium"
            source_tag = f"data.gov.in live ({live['tier']}, {live['arrival_date'] or 'latest'})"

        trend = q["trend"]
        trend_pct = float(q["trend_pct"])

        # 3. Validate offered_price and enforce consistent units
        valid_offer: float | None = None
        if offered_price is not None and math.isfinite(offered_price) and offered_price > 0:
            valid_offer = float(offered_price)

        resolved_unit = unit if unit in ("per kg", "per quintal", "per ton") else None
        if valid_offer is not None and not resolved_unit:
            modal_kg = modal_quintal / 100.0
            if valid_offer <= max(modal_kg * 3.0, 250.0) and modal_quintal > 400.0:
                resolved_unit = "per kg"
            elif valid_offer >= modal_quintal * 4.0:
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

        # Guard against cross-unit corruption (e.g., per-kg figure accidentally tagged per quintal)
        if valid_offer is not None and market_unit_price > 0:
            ratio = valid_offer / market_unit_price
            if ratio < 0.12 or ratio > 12.0:
                logger.warning(
                    "Rejecting implausible offer %.2f %s against modal %.2f %s (ratio=%.3f)",
                    valid_offer,
                    resolved_unit,
                    market_unit_price,
                    resolved_unit,
                    ratio,
                )
                valid_offer = None

        # 4. Separate MSP Reference vs Active Procurement vs Configurable Seller Policy
        msp_info = self._assess_msp(
            canonical=canonical,
            divisor=divisor,
            month=month,
            procurement_verified=procurement_verified,
            quality_faq_verified=quality_faq_verified,
        )
        msp_unit = msp_info["msp_reference"]

        policy = settings.seller_protection_policy.strip().lower()
        policy_ratio = min(max(float(settings.seller_protection_floor_ratio), 0.70), 1.0)
        configured_policy_floor = market_unit_price * policy_ratio

        if norm_role == "seller":
            if msp_unit is not None and msp_info["procurement_status"] == "verified_active" and policy != "market_only":
                negotiation_floor = max(configured_policy_floor, msp_unit)
                floor_type = "procurement_backed_msp"
            elif msp_unit is not None and policy == "strict_msp_floor":
                negotiation_floor = max(configured_policy_floor, msp_unit)
                floor_type = "configured_seller_policy_msp"
            else:
                negotiation_floor = configured_policy_floor
                floor_type = "configured_seller_policy"
        else:
            negotiation_floor = max(band_lo_unit, min(market_unit_price, p25_unit))
            floor_type = "market_band"

        # 5. Strictly monotonic negotiation hierarchy
        if trend == "rising" and urgency != "high":
            raw_bridge = market_unit_price * 1.02
        elif trend == "falling" or urgency == "high":
            raw_bridge = market_unit_price * 0.98
        else:
            raw_bridge = market_unit_price

        # Pure market-derived fair band (NEVER distorted by MSP or policy floor)
        market_fair_low = min(market_unit_price, band_lo_unit)
        market_fair_high = max(market_unit_price, band_hi_unit)

        if norm_role == "seller":
            bridge_price = max(raw_bridge, negotiation_floor)
            credit_premium = 0.02 if (payment_days is not None and payment_days >= 15) else 0.0
            ask_margin = 0.04 if (trend == "rising" and urgency != "high") else (0.02 if (trend == "falling" or urgency == "high") else 0.03)

            settlement_target = max(bridge_price, bridge_price * (1.0 + 0.75 * credit_premium))
            opening_counter = max(settlement_target * 1.015, bridge_price * (1.0 + ask_margin + credit_premium))
            if p75_unit > settlement_target:
                opening_counter = max(opening_counter, min(p75_unit, bridge_price * 1.06))

            if valid_offer is not None and valid_offer >= opening_counter:
                opening_counter = valid_offer

            # Strict negotiation policy monotonicity: negotiation_floor <= bridge_price <= settlement_target <= opening_counter
            settlement_target = max(bridge_price, min(settlement_target, opening_counter))
            opening_counter = max(settlement_target, opening_counter)
        else:
            bridge_price = raw_bridge
            settlement_target = min(bridge_price, market_unit_price * 0.99 if urgency != "high" else bridge_price)
            opening_counter = max(band_lo_unit, min(settlement_target * 0.96, p25_unit if p25_unit > 0 else settlement_target * 0.96))
            if valid_offer is not None and valid_offer <= opening_counter:
                opening_counter = valid_offer

        market_r = round(market_unit_price, 2)
        p25_r = round(p25_unit, 2)
        p75_r = round(p75_unit, 2)
        floor_r = round(negotiation_floor, 2)
        fair_low_r = min(market_r, round(market_fair_low, 2))
        fair_high_r = max(market_r, round(market_fair_high, 2))
        bridge_r = round(bridge_price, 2)
        target_r = round(settlement_target, 2)
        counter_r = round(opening_counter, 2)

        if norm_role == "seller":
            bridge_r = max(floor_r, bridge_r)
            target_r = max(bridge_r, target_r)
            counter_r = max(target_r, counter_r)
        market_below_floor = bool(norm_role == "seller" and floor_r > fair_high_r)

        diff_pct = None
        improvement_pct = None
        below_msp = False
        if valid_offer is not None:
            diff_pct = round(((valid_offer - market_r) / market_r) * 100.0, 2) if market_r > 0 else None
            improvement_pct = compute_potential_improvement(counter_r, valid_offer, role=norm_role)
            if msp_unit is not None and valid_offer < msp_unit:
                below_msp = True

        result: dict[str, Any] = {
            "commodity": canonical,
            "state": q["state"],
            "district": q.get("district") or (district or ""),
            "role": norm_role,
            "unit": resolved_unit,
            "market_price": market_r,
            "p25_price": p25_r,
            "p75_price": p75_r,
            "msp_eligible": msp_info["msp_eligible"],
            "msp_price": msp_unit,
            "msp_reference": msp_unit,
            "procurement_status": msp_info["procurement_status"],
            "procurement_note": msp_info["procurement_note"],
            "negotiation_floor": floor_r,
            "floor_type": floor_type,
            "market_below_floor": market_below_floor,
            "below_msp": below_msp,
            "fair_low": fair_low_r,
            "fair_high": fair_high_r,
            "bridge_price": bridge_r,
            "settlement_target": target_r,
            "suggested_price": counter_r,
            "counter_offer": counter_r,
            "offered_price": round(valid_offer, 2) if valid_offer is not None else None,
            "difference_pct": diff_pct,
            "improvement_pct": improvement_pct,
            "potential_improvement": improvement_pct,
            "trend": trend,
            "trend_pct": trend_pct,
            "urgency": urgency,
            "confidence": confidence,
            "payment_days": payment_days,
            "sample_count": sample_count,
            "source_tag": source_tag,
            "modal_quintal": round(modal_quintal, 2),
        }
        result["negotiation_scripts"] = build_negotiation_scripts(result, role=norm_role)
        return result

    def build_price_breakdown(self, analysis: dict[str, Any]) -> dict[str, Any]:
        return {
            "commodity": analysis["commodity"],
            "unit": analysis["unit"],
            "market_price": analysis["market_price"],
            "fair_low": analysis["fair_low"],
            "fair_high": analysis["fair_high"],
            "bridge_price": analysis["bridge_price"],
            "settlement_target": analysis["settlement_target"],
            "counter_offer": analysis["counter_offer"],
            "msp_eligible": analysis["msp_eligible"],
            "msp_reference": analysis["msp_reference"],
            "procurement_status": analysis["procurement_status"],
            "negotiation_floor": analysis["negotiation_floor"],
            "floor_type": analysis["floor_type"],
            "offered_price": analysis["offered_price"],
            "potential_improvement": analysis["potential_improvement"],
            "confidence": analysis["confidence"],
        }

    def _resolve_commodity(self, name: str) -> str | None:
        if not self.engine or not name:
            return None
        low = name.strip().lower()
        for alias, canonical in self._sorted_aliases:
            if alias == low:
                return canonical
        for alias, canonical in self._sorted_aliases:
            if _match_alias_in_text(alias, low):
                return canonical
        return self.engine._resolve("Commodity", name)

    def _resolve_state(self, name: str) -> str | None:
        if not self.engine or not name:
            return None
        low = name.strip().lower()
        for s_alias, canonical in self._sorted_states:
            if s_alias == low or _match_alias_in_text(s_alias, low):
                return canonical
        return self.engine._resolve("State", name)

    def get_known_locations(self) -> tuple[set[str], set[str]]:
        if not self.engine:
            return set(), set()
        generic_nouns = {"mandi", "market", "bazar", "bazaar"}
        states = {str(s).lower() for s in self.engine.names.get("State", [])}
        districts = {
            str(d).lower()
            for dists in self.engine.names.get("districts_by_state", {}).values()
            for d in dists
            if len(str(d)) >= 5 and str(d).lower() not in generic_nouns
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
            f"- Actual Mandi Modal Price: Rs {analysis['market_price']:,.2f} {unit}",
            f"- Typical Mandi Spread (25th-75th pct): Rs {analysis['p25_price']:,.2f} - Rs {analysis['p75_price']:,.2f} {unit}",
            f"- Bridge Price: Rs {analysis['bridge_price']:,.2f} {unit}",
            f"- Settlement Target: Rs {analysis['settlement_target']:,.2f} {unit}",
            f"- Recommended Opening Counter-Offer: Rs {analysis['counter_offer']:,.2f} {unit}",
            f"- Fair Price Range: Rs {analysis['fair_low']:,.2f} - Rs {analysis['fair_high']:,.2f} {unit}",
            f"- Active Floor Policy ({analysis['floor_type']}): Rs {analysis['negotiation_floor']:,.2f} {unit}",
            f"- Market Trend (60d): {analysis['trend']} ({analysis['trend_pct']:+.1f}%)",
            f"- Confidence: {analysis['confidence']} | Source: {analysis['source_tag']} ({analysis['sample_count']:,} observations)",
        ]
        if analysis.get("msp_reference") is not None:
            label = (
                "Verified Active Government MSP Floor"
                if analysis["procurement_status"] == "verified_active"
                else f"Official CACP MSP Reference ({analysis['procurement_status']}, NOT a guaranteed private-market floor)"
            )
            lines.append(f"- {label}: Rs {analysis['msp_reference']:,.2f} {unit}")
        if analysis["offered_price"] is not None:
            lines.append(
                f"- Buyer Offered Price: Rs {analysis['offered_price']:,.2f} {unit} "
                f"({analysis['difference_pct']:+.2f}% vs mandi modal)"
            )
            if analysis["potential_improvement"] is not None:
                lines.append(f"- Estimated Potential Upside vs Offer (not guaranteed): +{analysis['potential_improvement']:.2f}%")
        else:
            lines.append("- Buyer Offered Price: Not provided (do NOT fabricate an improvement percentage)")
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
        proc_verified = analysis["procurement_status"] == "verified_active"

        risk_score = 25
        if below_msp:
            risk_score = max(risk_score, 80 if proc_verified else 65)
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
        if below_msp and analysis.get("msp_reference") is not None:
            risks.append(
                RiskItem(
                    title="Below Government MSP Floor" if proc_verified else "Below Official MSP Reference",
                    severity="high" if proc_verified else "medium",
                    description=(
                        f"Offered price (Rs {analysis['offered_price']:,.2f} {unit}) is below the official Government MSP "
                        f"reference of Rs {analysis['msp_reference']:,.2f} {unit}. {analysis['procurement_note']}"
                    ),
                    clause_ref="MSP Benchmark",
                )
            )
        if diff is not None and diff < -2:
            risks.append(
                RiskItem(
                    title="Below-Mandi Offer Price",
                    severity="high" if diff <= -12 else "medium",
                    description=(
                        f"Offered rate (Rs {analysis['offered_price']:,.2f} {unit}) is {abs(diff):.1f}% below the "
                        f"{loc} actual mandi modal benchmark (Rs {analysis['market_price']:,.2f} {unit})."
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
        if analysis.get("market_below_floor"):
            risks.append(
                RiskItem(
                    title="Mandi Market Band Below Active Floor",
                    severity="medium",
                    description=(
                        f"The {loc} mandi band (Rs {analysis['fair_low']:,.2f} - Rs {analysis['fair_high']:,.2f} {unit}) trades "
                        f"entirely below your active floor policy (Rs {analysis['negotiation_floor']:,.2f} {unit}). Private buyers may not clear above the mandi band."
                    ),
                    clause_ref="Floor vs Market",
                )
            )
        if not risks:
            risks.append(
                RiskItem(
                    title="Grade and Realization Verification",
                    severity="low",
                    description=(
                        f"Price aligns with {loc} mandi data (spread Rs {analysis['p25_price']:,.2f}-Rs {analysis['p75_price']:,.2f}). "
                        "Verify moisture content, FAQ grade, weighing, and net freight/commission deductions."
                    ),
                    clause_ref="Quality & Deductions",
                )
            )

        offered_str = f"Rs {analysis['offered_price']:,.2f}" if analysis["offered_price"] is not None else "Not specified"
        diff_str = f"{analysis['difference_pct']:+.2f}%" if analysis["difference_pct"] is not None else "N/A"
        imp_str = f"+{analysis['potential_improvement']:.2f}%" if analysis["potential_improvement"] is not None else None

        floor_label = (
            "verified procurement-backed MSP floor"
            if analysis["floor_type"] == "procurement_backed_msp"
            else "configured seller-protection floor"
        )
        reasoning = [
            f"{analysis['source_tag']} actual mandi benchmark for {loc} is Rs {analysis['market_price']:,.2f} {unit} (25th-75th pct spread: Rs {analysis['p25_price']:,.2f} - Rs {analysis['p75_price']:,.2f}).",
            f"Recent 60-day trend is {analysis['trend']} ({analysis['trend_pct']:+.1f}%); opening counter-offer is Rs {analysis['counter_offer']:,.2f} {unit}, aiming for a settlement target of Rs {analysis['settlement_target']:,.2f} {unit} (bridge: Rs {analysis['bridge_price']:,.2f} {unit}, {floor_label}: Rs {analysis['negotiation_floor']:,.2f} {unit}).",
        ]
        if analysis.get("msp_reference") is not None:
            reasoning.append(analysis["procurement_note"])

        points = [
            f"Open with Rs {analysis['counter_offer']:,.2f} {unit} and aim to settle near Rs {analysis['settlement_target']:,.2f} {unit} (observed mandi band: Rs {analysis['fair_low']:,.2f} - Rs {analysis['fair_high']:,.2f} {unit}).",
            "Verify lot moisture/FAQ grade, clean grading, and digital weighment first so quality deductions cannot cut your net realization.",
            "Tie payment terms directly to price: require immediate UPI/RTGS at pickup for the settlement target, or add a credit premium for delayed payment.",
        ]
        if analysis.get("msp_reference") is not None:
            points.append(
                f"Official CACP MSP reference is Rs {analysis['msp_reference']:,.2f} {unit}; check whether nearby government procurement centers are actively buying FAQ lots before relying on it as an alternative floor."
            )

        summary = (
            f"For {analysis['commodity']} in {loc}, the {analysis['source_tag']} actual mandi benchmark is Rs {analysis['market_price']:,.2f} {unit} "
            f"({analysis['trend']} trend, {analysis['trend_pct']:+.1f}%). "
            f"Open your counter-offer at Rs {analysis['counter_offer']:,.2f} {unit} targeting a settlement around "
            f"Rs {analysis['settlement_target']:,.2f} {unit} (observed mandi band: Rs {analysis['fair_low']:,.2f} - Rs {analysis['fair_high']:,.2f} {unit}; "
            f"bridge: Rs {analysis['bridge_price']:,.2f} {unit}; {floor_label}: Rs {analysis['negotiation_floor']:,.2f} {unit})."
        )
        if analysis.get("msp_reference") is not None:
            if proc_verified:
                summary += f" Verified active Government MSP floor: Rs {analysis['msp_reference']:,.2f} {unit}."
            else:
                summary += f" Official MSP reference: Rs {analysis['msp_reference']:,.2f} {unit} (procurement unverified; advisory benchmark only)."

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
            suggested_price=f"Rs {analysis['counter_offer']:,.2f}",
            improvement_pct=imp_str,
            confidence=analysis["confidence"],
            price_reasoning=reasoning,
            negotiation_points=points,
            negotiation_scripts=analysis["negotiation_scripts"],
            price_breakdown=self.build_price_breakdown(analysis),
            summary=summary,
        )

    def build_fallback_negotiate_response(
        self,
        analysis: dict[str, Any] | None,
        role: str = "seller",
    ) -> NegotiateResponse:
        if not analysis:
            return NegotiateResponse(
                advice="Please provide crop name, state or mandi, quantity, and offered price so I can compute Agmarknet benchmarks and MSP references.",
                confidence="low",
            )
        unit = analysis["unit"]
        loc = f"{analysis['district']}, {analysis['state']}" if analysis["district"] else analysis["state"]
        if analysis.get("msp_reference") is not None:
            if analysis["procurement_status"] == "verified_active":
                msp_note = f" Verified active Government MSP floor is Rs {analysis['msp_reference']:,.2f} {unit}."
            else:
                msp_note = f" Official Government MSP reference is Rs {analysis['msp_reference']:,.2f} {unit} (local procurement & FAQ grade unverified)."
        else:
            msp_note = ""

        scripts = build_negotiation_scripts(analysis, role=role)
        advice = (
            f"For {analysis['commodity']} in {loc}, {analysis['source_tag']} shows an actual mandi modal benchmark of "
            f"Rs {analysis['market_price']:,.2f} {unit} (60-day trend: {analysis['trend']} {analysis['trend_pct']:+.1f}%).{msp_note} "
            f"Open at Rs {analysis['counter_offer']:,.2f} {unit} and aim for a settlement target of Rs {analysis['settlement_target']:,.2f} {unit} "
            f"(bridge price: Rs {analysis['bridge_price']:,.2f} {unit}; fair range: Rs {analysis['fair_low']:,.2f} - Rs {analysis['fair_high']:,.2f} {unit})."
        )
        return NegotiateResponse(
            advice=advice,
            suggested_price=f"Rs {analysis['counter_offer']:,.2f} {unit}",
            negotiation_tips=[
                scripts["english"],
                scripts["hindi"],
                scripts["hinglish"],
                "Verify moisture/FAQ grade, weighment, and same-day UPI/RTGS terms so quality or credit deductions do not erode net realization.",
            ],
            negotiation_scripts=scripts,
            price_breakdown=self.build_price_breakdown(analysis),
            market_insights=(
                f"Source: {analysis['source_tag']} ({analysis['sample_count']:,} obs) | Spread (p25-p75): Rs {analysis['p25_price']:,.2f} - Rs {analysis['p75_price']:,.2f} {unit} | "
                f"Trend: {analysis['trend']} ({analysis['trend_pct']:+.1f}%) | Confidence: {analysis['confidence']}."
            ),
            confidence=analysis["confidence"],
        )


market_price_service = MarketPriceService()
