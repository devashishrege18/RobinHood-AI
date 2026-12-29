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
import os
import re
import tempfile
from pathlib import Path
from typing import Any

import httpx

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


def _unit_short(unit: str) -> str:
    return "/kg" if unit == "per kg" else ("/ton" if unit == "per ton" else "/quintal")


def _unit_hi(unit: str) -> str:
    return "प्रति किलो" if unit == "per kg" else ("प्रति टन" if unit == "per ton" else "प्रति क्विंटल")


def _fmt_rate(amount: float, unit: str) -> str:
    return f"₹{amount:,.2f}{_unit_short(unit)}"


def _describe_market_source(analysis: dict[str, Any]) -> str:
    """Human-readable market source & geographic coverage with zero internal ML jargon."""
    state = analysis.get("state") or "your region"
    district = analysis.get("district") or ""
    loc = f"{district}, {state}" if district else state
    tier = analysis.get("tier", "")
    age = analysis.get("anchor_age_days")
    is_live = bool(analysis.get("is_live"))

    if is_live:
        if tier == "mandi":
            return f"today's live mandi reports from {loc}"
        if tier == "district":
            return f"today's live district mandi reports for {loc}"
        return f"today's live state-level mandi reports for {state}"

    if state == "All India":
        return "all-India mandi averages (no recent local or state-level data matched)"
    if tier == "stale" or (age is not None and age > 14):
        return f"older mandi records from {loc} (no very recent daily arrivals reported)"
    if tier == "mandi" and age is not None and age <= 2:
        return f"recent local mandi price data from {loc}"
    if tier in ("mandi", "district"):
        return f"recent district-level mandi price data from {loc}"
    return f"recent state-level mandi price data from {state}"


def _describe_confidence(analysis: dict[str, Any]) -> str:
    """Return a concise farmer-facing confidence level + plain-language reason."""
    conf = str(analysis.get("confidence", "medium")).lower()
    state = analysis.get("state") or ""
    district = analysis.get("district") or ""
    tier = analysis.get("tier", "")
    age = analysis.get("anchor_age_days")

    if conf == "high":
        loc = f"{district}, {state}" if district else state
        return f"High — backed by recent daily mandi trades in {loc}."
    if conf == "medium":
        return "Medium — based on district or multi-day mandi data in your region rather than a single active mandi."
    if state == "All India":
        return "Low — based on all-India averages rather than a specific state or local mandi."
    if tier == "stale" or (age is not None and age > 14):
        return "Low — based on older mandi records because recent daily trades were not available."
    if tier in ("state", "national") or not district:
        return f"Low — based on {state}-wide averages rather than your local mandi, and price spread is wide."
    return "Low — local daily price reports are limited or show a wide range."


def _describe_msp_line(analysis: dict[str, Any]) -> str:
    """Clearly separate MSP from market price and label procurement verification honestly."""
    unit = analysis["unit"]
    msp_ref = analysis.get("msp_reference")
    if not analysis.get("msp_eligible") or msp_ref is None:
        return f"MSP information: Not applicable ({analysis['commodity']} has no government MSP)."
    rate = _fmt_rate(msp_ref, unit)
    status = analysis.get("procurement_status", "seasonal_unverified")
    if status == "verified_active":
        return f"MSP information: Official MSP is {rate} (government procurement verified active for eligible FAQ lots)."
    if status == "off_season_unverified":
        return (
            f"MSP information: Official MSP is {rate} (reference only — procurement unverified and outside main harvest window; "
            "it does not guarantee private-market buyers will pay this rate)."
        )
    return (
        f"MSP information: Official MSP is {rate} (reference only — local government procurement availability and FAQ grade are unverified, "
        "so private mandi sales are not guaranteed at MSP)."
    )


def build_negotiation_scripts(analysis: dict[str, Any], role: str = "seller") -> dict[str, str]:
    """Generate natural, respectful, contradiction-free negotiation scripts in English, Hindi, and Hinglish."""
    crop = analysis["commodity"]
    unit = analysis["unit"]
    u_short = _unit_short(unit)
    u_hi = _unit_hi(unit)
    loc = f"{analysis['district']}, {analysis['state']}" if analysis.get("district") else analysis["state"]
    loc_label = "the local mandi" if analysis.get("state") == "All India" else f"{loc} mandi"
    market = f"₹{analysis['market_price']:,.2f}{u_short}"
    counter = f"₹{analysis['counter_offer']:,.2f}{u_short}"
    target = f"₹{analysis['settlement_target']:,.2f}{u_short}"

    if role == "buyer":
        return {
            "english": (
                f"Considering current {crop} rates around {market} in {loc_label}, I can open with {counter} "
                f"for immediate UPI payment and aim to settle near {target} once quality is checked."
            ),
            "hindi": (
                f"भाई साहब, मंडी में {crop} का हाल देखते हुए मैं {counter} से बात शुरू कर सकता हूँ। "
                f"साफ़ गुणवत्ता और तुरंत UPI भुगतान के साथ {target} के आसपास सौदा तय किया जा सकता है।"
            ),
            "hinglish": (
                f"Bhai sahab, mandi ka haal dekhte hue {crop} ke liye {counter} se baat shuru kar sakte hain. "
                f"Quality check aur turant UPI payment ke saath {target} ke aas-paas settlement ki koshish karein."
            ),
        }

    msp_en = msp_hi = msp_hg = ""
    if analysis.get("msp_reference") is not None:
        msp_val = f"₹{analysis['msp_reference']:,.2f}{u_short}"
        if analysis.get("procurement_status") == "verified_active":
            msp_en = f" Active government MSP procurement at {msp_val} also supports this rate."
            msp_hi = f" सरकारी केंद्र पर {msp_val} की सक्रिय MSP खरीद भी उपलब्ध है।"
            msp_hg = f" Sarkari kendra par {msp_val} ki active MSP kharidi bhi chalu hai."

    return {
        "english": (
            f"Looking at recent {crop} prices around {market} in {loc_label}, you can open at {counter}. "
            f"Once lot quality and same-day payment terms are clear, aim to settle near {target}.{msp_en}"
        ),
        "hindi": (
            f"भाई साहब, मंडी का हाल देखते हुए {crop} के लिए {counter} ({u_hi}) से बात शुरू कर सकते हैं। "
            f"साफ़ गुणवत्ता और भुगतान की शर्तें साफ़ होने के बाद {target} के आसपास सौदा पक्का करने की कोशिश करें।{msp_hi}"
        ),
        "hinglish": (
            f"Bhai sahab, mandi ka haal dekhte hue {crop} ke liye {counter} se baat shuru kar sakte hain. "
            f"Quality aur payment terms clear karne ke baad {target} ke aas-paas settlement ki koshish karein.{msp_hg}"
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

    async def refresh_from_url(self, url: str, timeout: float = 30.0) -> bool:
        """
        Download and atomically swap a newer validated price_bundle.joblib from a
        rolling GitHub Release asset URL. Retains the current bundle on any failure.
        """
        target_url = (url or "").strip()
        if not target_url:
            return False

        self.bundle_path.parent.mkdir(parents=True, exist_ok=True)
        tmp_fd, tmp_name = tempfile.mkstemp(
            dir=self.bundle_path.parent,
            prefix=f".{self.bundle_path.stem}.",
            suffix=".dl.joblib",
        )
        os.close(tmp_fd)
        tmp_path = Path(tmp_name)

        try:
            async with httpx.AsyncClient(follow_redirects=True, timeout=timeout) as client:
                async with client.stream("GET", target_url) as resp:
                    if resp.status_code == 404:
                        logger.info("No rolling price bundle release found yet; keeping local bundle.")
                        return False
                    resp.raise_for_status()
                    with open(tmp_path, "wb") as f:
                        async for chunk in resp.aiter_bytes(chunk_size=1024 * 64):
                            if chunk:
                                f.write(chunk)

            if tmp_path.stat().st_size <= 0:
                logger.warning("Downloaded price bundle is empty; keeping local bundle.")
                return False

            candidate = RuntimePriceEngine.load(tmp_path)
            cand_meta = candidate.meta or {}
            cand_through = str(cand_meta.get("data_through", "")).strip()
            cand_rows = cand_meta.get("built_rows")
            cand_band = candidate.band or {}
            cand_bg = cand_band.get("base_global")
            cand_c = cand_band.get("c")
            if (
                not candidate.stores
                or not candidate.names.get("Commodity")
                or not cand_through
                or not isinstance(cand_bg, (int, float))
                or not math.isfinite(float(cand_bg))
                or not isinstance(cand_c, (int, float))
                or not math.isfinite(float(cand_c))
            ):
                logger.warning("Downloaded price bundle failed validation; keeping local bundle.")
                return False

            if self.engine is not None:
                cur_meta = self.engine.meta or {}
                cur_through = str(cur_meta.get("data_through", "")).strip()
                cur_rows = cur_meta.get("built_rows")
                if cand_through < cur_through:
                    logger.info(
                        "Remote bundle (%s) is older than local (%s); keeping local bundle.",
                        cand_through,
                        cur_through,
                    )
                    return False
                if cand_through == cur_through and cand_rows == cur_rows:
                    logger.info("Remote bundle matches local (%s, %s rows); no reload needed.", cand_through, cand_rows)
                    return False

            os.replace(tmp_path, self.bundle_path)
            self._load()
            logger.info(
                "Synced newer price bundle from release (data_through=%s, built_rows=%s)",
                cand_through,
                cand_rows,
            )
            return True
        except Exception as exc:
            logger.warning("Failed to refresh price bundle from %s (%r); keeping local bundle.", target_url, exc)
            return False
        finally:
            if tmp_path.exists():
                tmp_path.unlink(missing_ok=True)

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
        used_tier = str(q.get("tier", "state"))
        used_age = int(q.get("anchor_age_days", 0))
        is_live = False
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
            live_tier = str(live.get("tier", "state"))
            used_tier = live_tier
            used_age = 0
            is_live = True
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
            "tier": used_tier,
            "anchor_age_days": used_age,
            "is_live": is_live,
            "payment_days": payment_days,
            "sample_count": sample_count,
            "source_tag": source_tag,
            "modal_quintal": round(modal_quintal, 2),
        }
        result["market_source_label"] = _describe_market_source(result)
        result["confidence_explanation"] = _describe_confidence(result)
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
            "confidence_explanation": analysis.get("confidence_explanation", ""),
            "market_source": analysis.get("market_source_label", ""),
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
        loc = analysis["state"] + (f" ({analysis['district']})" if analysis.get("district") else "")
        lines = [
            "[Verified Mandi Benchmark Data]",
            f"- Commodity: {analysis['commodity']}",
            f"- Market Coverage: {loc} ({analysis.get('market_source_label', '')})",
            f"- Unit: {unit}",
            f"- Actual Mandi Market Price: {_fmt_rate(analysis['market_price'], unit)}",
            f"- Market Price Range: {_fmt_rate(analysis['fair_low'], unit)} to {_fmt_rate(analysis['fair_high'], unit)}",
            f"- Recommended Opening Price: {_fmt_rate(analysis['counter_offer'], unit)}",
            f"- Recommended Settlement Target: {_fmt_rate(analysis['settlement_target'], unit)}",
            f"- Bridge Price: {_fmt_rate(analysis['bridge_price'], unit)}",
            f"- Seller-Protection Floor ({analysis['floor_type']}): {_fmt_rate(analysis['negotiation_floor'], unit)}",
            f"- Recent Price Trend: {analysis['trend']} ({analysis['trend_pct']:+.1f}%)",
            f"- Price Confidence: {analysis.get('confidence_explanation', analysis['confidence'])}",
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
                    title="Below Government MSP" if proc_verified else "Below Official MSP Reference",
                    severity="high" if proc_verified else "medium",
                    description=(
                        f"Buyer's offer ({_fmt_rate(analysis['offered_price'], unit)}) is below the official Government MSP "
                        f"of {_fmt_rate(analysis['msp_reference'], unit)}. {_describe_msp_line(analysis)}"
                    ),
                    clause_ref="MSP Benchmark",
                )
            )
        if diff is not None and diff < -2:
            risks.append(
                RiskItem(
                    title="Below-Market Offer Price",
                    severity="high" if diff <= -12 else "medium",
                    description=(
                        f"Buyer's offer ({_fmt_rate(analysis['offered_price'], unit)}) is {abs(diff):.1f}% below the "
                        f"{loc} market benchmark ({_fmt_rate(analysis['market_price'], unit)})."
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
                        f"Waiting {pdays} days for payment puts financing and default risk on the farmer. "
                        "Ask for immediate UPI/bank settlement or a higher price for delayed credit."
                    ),
                    clause_ref="Payment Terms",
                )
            )
        if analysis["trend"] != "stable":
            risks.append(
                RiskItem(
                    title=f"{analysis['trend'].title()} Market Price Trend",
                    severity="medium",
                    description=(
                        f"Recent {analysis['commodity']} prices in {analysis['state']} have been {analysis['trend']} "
                        f"({analysis['trend_pct']:+.1f}%). Check morning bids at 2-3 nearby mandis before closing."
                    ),
                    clause_ref="Market Trend",
                )
            )
        if analysis.get("market_below_floor"):
            risks.append(
                RiskItem(
                    title="Mandi Range Below Configured Floor",
                    severity="medium",
                    description=(
                        f"Recent trades in {loc} ({_fmt_rate(analysis['fair_low'], unit)} - {_fmt_rate(analysis['fair_high'], unit)}) "
                        f"are below your seller-protection floor ({_fmt_rate(analysis['negotiation_floor'], unit)}). Private buyers may resist closing above the local market range."
                    ),
                    clause_ref="Floor vs Market",
                )
            )
        if not risks:
            risks.append(
                RiskItem(
                    title="Quality and Weighing Check",
                    severity="low",
                    description=(
                        f"This offer sits within the typical {loc} market range ({_fmt_rate(analysis['fair_low'], unit)} - {_fmt_rate(analysis['fair_high'], unit)}). "
                        "Confirm moisture limit, clean weighing, and deduction rules before finalizing."
                    ),
                    clause_ref="Quality & Deductions",
                )
            )

        u_short = _unit_short(unit)
        offered_str = f"₹{analysis['offered_price']:,.2f}" if analysis["offered_price"] is not None else "Not specified"
        diff_str = f"{analysis['difference_pct']:+.2f}%" if analysis["difference_pct"] is not None else "N/A"
        imp_str = f"+{analysis['potential_improvement']:.2f}%" if analysis["potential_improvement"] is not None else None
        source_desc = analysis.get("market_source_label") or _describe_market_source(analysis)
        conf_desc = analysis.get("confidence_explanation") or _describe_confidence(analysis)
        msp_line = _describe_msp_line(analysis)

        floor_label = (
            "verified government MSP floor"
            if analysis["floor_type"] == "procurement_backed_msp"
            else "recommended seller-protection floor"
        )
        loc_display = "across India" if analysis["state"] == "All India" else f"in {loc}"

        # Structured farmer-friendly reasoning (A -> B -> C -> E)
        reasoning = [
            f"Negotiation Recommendation: Quote ₹{analysis['counter_offer']:,.2f}{u_short} to open, target settlement near ₹{analysis['settlement_target']:,.2f}{u_short}, and avoid selling below your {floor_label} of ₹{analysis['negotiation_floor']:,.2f}{u_short}.",
            f"Market Situation: Based on {source_desc}, {analysis['commodity']} typically trades around ₹{analysis['market_price']:,.2f}{u_short} {loc_display} (market range ₹{analysis['fair_low']:,.2f} - ₹{analysis['fair_high']:,.2f}{u_short}, recent trend {analysis['trend']} at {analysis['trend_pct']:+.1f}%).",
            msp_line,
            f"Price Confidence: {conf_desc}",
        ]

        scripts = analysis["negotiation_scripts"]
        points = [
            scripts["english"],
            f"Hinglish script: \"{scripts['hinglish']}\"",
            f"Hindi script: \"{scripts['hindi']}\"",
            "Confirm moisture level, FAQ grain grade, digital weighing, and same-day UPI/RTGS payment before unloading.",
        ]

        summary = (
            f"A. Negotiation Recommendation: Open at ₹{analysis['counter_offer']:,.2f}{u_short}, aim to settle near "
            f"₹{analysis['settlement_target']:,.2f}{u_short}, and keep ₹{analysis['negotiation_floor']:,.2f}{u_short} as your {floor_label}.\n"
            f"B. Market Situation: Based on {source_desc}, {analysis['commodity']} benchmarks at ₹{analysis['market_price']:,.2f}{u_short} "
            f"(market range ₹{analysis['fair_low']:,.2f} - ₹{analysis['fair_high']:,.2f}{u_short}; trend: {analysis['trend']}, {analysis['trend_pct']:+.1f}%).\n"
            f"C. {msp_line}\n"
            f"D. Confidence & Limitations: {conf_desc}"
        )

        return AnalyzeResponse(
            risk_score=risk_score,
            risk_level=risk_level,
            risks=risks,
            market_comparison=MarketComparison(
                commodity=analysis["commodity"],
                unit=unit,
                market_price=f"₹{analysis['market_price']:,.2f}",
                offered_price=offered_str,
                difference=diff_str,
            ),
            suggested_price=f"₹{analysis['counter_offer']:,.2f}",
            improvement_pct=imp_str,
            confidence=analysis["confidence"],
            price_reasoning=reasoning,
            negotiation_points=points,
            negotiation_scripts=scripts,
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
                advice="Please share your crop name, state or district, quantity, and offered price so I can prepare a clear market comparison and negotiation plan.",
                confidence="low",
            )
        unit = analysis["unit"]
        u_short = _unit_short(unit)
        source_desc = analysis.get("market_source_label") or _describe_market_source(analysis)
        conf_desc = analysis.get("confidence_explanation") or _describe_confidence(analysis)
        msp_line = _describe_msp_line(analysis)
        scripts = build_negotiation_scripts(analysis, role=role)

        if role == "buyer":
            rec_line = (
                f"A. Negotiation Recommendation: Open your offer around ₹{analysis['counter_offer']:,.2f}{u_short} and aim to settle near "
                f"₹{analysis['settlement_target']:,.2f}{u_short} (fair mid-point: ₹{analysis['bridge_price']:,.2f}{u_short})."
            )
        else:
            rec_line = (
                f"A. Negotiation Recommendation: Open at ₹{analysis['counter_offer']:,.2f}{u_short}, target settlement near "
                f"₹{analysis['settlement_target']:,.2f}{u_short}, and protect a floor of ₹{analysis['negotiation_floor']:,.2f}{u_short}."
            )

        advice = (
            f"{rec_line}\n"
            f"B. Market Situation: Based on {source_desc}, {analysis['commodity']} benchmarks at ₹{analysis['market_price']:,.2f}{u_short} "
            f"(typical market range ₹{analysis['fair_low']:,.2f} - ₹{analysis['fair_high']:,.2f}{u_short}; trend: {analysis['trend']}, {analysis['trend_pct']:+.1f}%).\n"
            f"C. {msp_line}\n"
            f"D. Confidence & Limitations: {conf_desc}"
        )
        return NegotiateResponse(
            advice=advice,
            suggested_price=f"₹{analysis['counter_offer']:,.2f}{u_short}",
            negotiation_tips=[
                scripts["english"],
                f"Hinglish: {scripts['hinglish']}",
                f"Hindi: {scripts['hindi']}",
                "Confirm moisture content, clean weighing, and same-day UPI/bank payment before closing the deal.",
            ],
            negotiation_scripts=scripts,
            price_breakdown=self.build_price_breakdown(analysis),
            market_insights=f"Market range: ₹{analysis['fair_low']:,.2f} - ₹{analysis['fair_high']:,.2f}{u_short} | Trend: {analysis['trend']} ({analysis['trend_pct']:+.1f}%) | Confidence: {conf_desc}",
            confidence=analysis["confidence"],
        )


market_price_service = MarketPriceService()
