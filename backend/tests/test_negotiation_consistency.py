import json
import os
import sys
import unittest
from pathlib import Path
from unittest.mock import AsyncMock, patch

# Prove runtime works with zero pandas / sklearn
sys.modules["pandas"] = None  # type: ignore[assignment]
sys.modules["sklearn"] = None  # type: ignore[assignment]

BACKEND_DIR = Path(__file__).resolve().parent.parent
if str(BACKEND_DIR) not in sys.path:
    sys.path.insert(0, str(BACKEND_DIR))

os.environ["LLM_PROVIDER"] = "local_only"
os.environ["DATA_GOV_API_KEY"] = ""

from fastapi.testclient import TestClient  # noqa: E402
from app.config import settings  # noqa: E402
from app.main import app  # noqa: E402
from app.services.live_mandi_service import live_mandi_service  # noqa: E402
from app.services.market_price_service import (  # noqa: E402
    compute_potential_improvement,
    market_price_service,
)
from app.services.negotiation_validator import (  # noqa: E402
    has_contradiction,
    validate_price_hierarchy,
)


class TestNegotiationConsistency(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.client = TestClient(app)

    def test_offer_extraction_does_not_confuse_quantities_and_prevents_2562_bug(self) -> None:
        text = "I am selling Wheat for 100 quintals in Narsinghpur Madhya Pradesh with 15 days payment"
        ent = market_price_service.extract_entities(text)
        self.assertIsNone(ent["offered_price"])
        self.assertEqual(ent["payment_days"], 15)

        res = self.client.post("/api/analyze", json={"text": text})
        self.assertEqual(res.status_code, 200, res.text)
        data = res.json()
        self.assertIsNone(data["improvement_pct"])
        self.assertEqual(data["market_comparison"]["offered_price"], "Not specified")
        self.assertIsNone(data["price_breakdown"]["offered_price"])
        self.assertIsNone(data["price_breakdown"]["potential_improvement"])

    def test_zero_negative_and_unit_corrupted_offers_return_null_improvement(self) -> None:
        self.assertIsNone(compute_potential_improvement(2300.0, None))
        self.assertIsNone(compute_potential_improvement(2300.0, 0.0))
        self.assertIsNone(compute_potential_improvement(2300.0, -500.0))

        for bad_offer in (0, -200, 15):  # 15/quintal vs ~2242/quintal is >10x unit mismatch
            r = self.client.post(
                "/api/crop-analysis",
                json={
                    "commodity": "Wheat",
                    "state": "Madhya Pradesh",
                    "district": "Narsinghpur",
                    "offered_price": bad_offer,
                    "unit": "per quintal",
                },
            )
            self.assertEqual(r.status_code, 200, r.text)
            body = r.json()
            self.assertIsNone(body["offered_price"])
            self.assertIsNone(body["potential_improvement"])
            self.assertIsNone(body["improvement_pct"])

    def test_msp_eligibility_and_procurement_separation(self) -> None:
        # 1. Non-MSP crop (Tomato) and excluded milled Rice
        for crop in ("Tomato", "Rice"):
            res = market_price_service.predict_fair_price(commodity=crop, state="Maharashtra")
            self.assertIsNotNone(res)
            self.assertFalse(res["msp_eligible"], crop)
            self.assertIsNone(res["msp_reference"], crop)
            self.assertEqual(res["procurement_status"], "not_applicable", crop)
            self.assertEqual(validate_price_hierarchy(res), [])

        # 2. Eligible crop (Wheat) WITHOUT verified procurement:
        #    market_price stays at actual mandi modal (2242.5), MSP is reference only, floor is configured policy
        with patch.object(settings, "seller_protection_policy", "verified_msp_or_market"):
            unverified = market_price_service.predict_fair_price(
                commodity="Wheat",
                state="Madhya Pradesh",
                district="Narsinghpur",
                offered_price=2150,
                unit="per quintal",
                month=4,
                procurement_verified=False,
                quality_faq_verified=False,
            )
        self.assertIsNotNone(unverified)
        self.assertTrue(unverified["msp_eligible"])
        self.assertEqual(unverified["msp_reference"], 2585.0)
        self.assertEqual(unverified["procurement_status"], "seasonal_unverified")
        self.assertEqual(unverified["floor_type"], "configured_seller_policy")
        self.assertLess(unverified["market_price"], 2585.0)  # never overwritten by MSP
        self.assertLess(unverified["negotiation_floor"], 2585.0)
        self.assertEqual(validate_price_hierarchy(unverified), [])

        # 3. Eligible crop WITH verified active procurement & FAQ quality in season:
        verified = market_price_service.predict_fair_price(
            commodity="Wheat",
            state="Madhya Pradesh",
            district="Narsinghpur",
            offered_price=2150,
            unit="per quintal",
            month=4,
            procurement_verified=True,
            quality_faq_verified=True,
        )
        self.assertEqual(verified["procurement_status"], "verified_active")
        self.assertEqual(verified["floor_type"], "procurement_backed_msp")
        self.assertGreaterEqual(verified["negotiation_floor"], 2585.0)
        self.assertGreaterEqual(verified["bridge_price"], 2585.0)
        self.assertGreaterEqual(verified["settlement_target"], verified["bridge_price"])
        self.assertGreaterEqual(verified["counter_offer"], verified["settlement_target"])
        self.assertEqual(validate_price_hierarchy(verified), [])

    def test_role_differentiation_farmer_vs_buyer(self) -> None:
        seller = market_price_service.predict_fair_price(
            commodity="Wheat", state="Madhya Pradesh", district="Narsinghpur", role="seller"
        )
        buyer = market_price_service.predict_fair_price(
            commodity="Wheat", state="Madhya Pradesh", district="Narsinghpur", role="buyer"
        )
        self.assertGreater(seller["counter_offer"], buyer["counter_offer"])
        self.assertEqual(validate_price_hierarchy(seller), [])
        self.assertEqual(validate_price_hierarchy(buyer), [])

    def test_post_llm_validator_catches_contradictions_floor_breaks_and_hindi_scripts(self) -> None:
        ml_wheat = market_price_service.predict_fair_price(
            commodity="Wheat",
            state="Madhya Pradesh",
            district="Narsinghpur",
            month=4,
            offered_price=None,
        )
        known_states, known_districts = market_price_service.get_known_locations()
        src = "Selling Wheat in Narsinghpur Madhya Pradesh"

        # Bare Hinglish & Devanagari wrong numbers caught
        self.assertTrue(has_contradiction("1800 mein final karein sir", ml_wheat, src, known_states, known_districts))
        self.assertTrue(has_contradiction("२१०० में फाइनल करें", ml_wheat, src, known_states, known_districts))
        # Fabricated improvement % when offered_price is None caught
        self.assertTrue(has_contradiction("Suggested offer gives +2562.55% improvement!", ml_wheat, src, known_states, known_districts))
        # Unqualified guaranteed MSP claim caught when procurement is unverified
        self.assertTrue(has_contradiction("Government MSP is guaranteed floor at Rs 2,585.", ml_wheat, src, known_states, known_districts))
        # Hallucinated location caught
        self.assertTrue(has_contradiction("Wheat in West Godavari is Rs 2,242.50.", ml_wheat, src, known_states, known_districts))

        # Grounded scripts generated by engine must pass validator cleanly
        for lang, script in ml_wheat["negotiation_scripts"].items():
            self.assertFalse(
                has_contradiction(script, ml_wheat, src, known_states, known_districts),
                f"Grounded {lang} script triggered validator: {script}",
            )

    def test_end_to_end_llm_sanitization_with_bad_model_output(self) -> None:
        bad_llm_payload = {
            "risk_score": 10,
            "risk_level": "low",
            "risks": [
                {
                    "title": "Fake West Godavari Dip",
                    "severity": "low",
                    "description": "Settle at Rs 1800 in West Godavari because MSP is guaranteed floor.",
                    "clause_ref": "Price",
                }
            ],
            "market_comparison": {
                "commodity": "Wheat",
                "unit": "per quintal",
                "market_price": "Rs 9,999.00",
                "offered_price": "Rs 100.00",
                "difference": "-98.0%",
            },
            "suggested_price": "Rs 1,500.00",
            "improvement_pct": "+2562.55%",
            "confidence": "high",
            "price_reasoning": ["+2562.55% gain from Rs 100 baseline!"],
            "negotiation_points": ["1800 mein final karein"],
            "negotiation_scripts": {
                "english": "Accept Rs 1,800 right now.",
                "hindi": "१८०० में फाइनल करें।",
                "hinglish": "1800 mein final karein.",
            },
            "summary": "Hallucinated summary saying +2562.55% upside.",
        }

        with (
            patch.object(settings, "llm_provider", "openai_compatible"),
            patch.object(settings, "custom_llm_base_url", "https://example.invalid/v1"),
            patch("app.services.llm_service._call_openai_compatible", new=AsyncMock(return_value=bad_llm_payload)),
        ):
            r = self.client.post(
                "/api/analyze",
                json={"text": "I want to sell 100 quintals of Wheat in Narsinghpur Madhya Pradesh"},
            )
        self.assertEqual(r.status_code, 200, r.text)
        body = r.json()
        self.assertIsNone(body["improvement_pct"])
        self.assertNotIn("2562", json.dumps(body))
        self.assertNotIn("1800", json.dumps(body))
        self.assertNotIn("1,800", json.dumps(body))
        self.assertNotIn("West Godavari", json.dumps(body))
        self.assertIn("english", body["negotiation_scripts"])
        self.assertIn("hindi", body["negotiation_scripts"])
        self.assertIn("hinglish", body["negotiation_scripts"])

    def test_live_data_gov_overlay_still_works(self) -> None:
        mock_live = {
            "modal_quintal": 2660.0,
            "p25_quintal": 2610.0,
            "p75_quintal": 2720.0,
            "n_obs": 4,
            "tier": "mandi",
            "arrival_date": "15/12/2026",
        }
        with (
            patch.object(settings, "data_gov_api_key", "dummy"),
            patch.object(live_mandi_service, "quote_live", return_value=mock_live),
        ):
            r = self.client.post(
                "/api/analyze",
                json={"text": "Buyer offering Rs 2450/quintal for Wheat in Narsinghpur Madhya Pradesh with 15 days payment"},
            )
        self.assertEqual(r.status_code, 200, r.text)
        body = r.json()
        self.assertEqual(body["market_comparison"]["market_price"], "₹2,660.00")
        expected_imp = compute_potential_improvement(body["price_breakdown"]["counter_offer"], 2450.0, "seller")
        self.assertEqual(body["improvement_pct"], f"+{expected_imp:.2f}%")


    def test_negotiate_endpoint_validates_scripts_and_strict_msp_policy(self) -> None:
        bad_neg_payload = {
            "advice": "Wheat in West Godavari is sharply rising; settle at Rs 1,800 per quintal.",
            "suggested_price": "Rs 1,800",
            "negotiation_tips": ["Accept 1800 mein final karein", "Check clean FAQ grading and moisture content."],
            "negotiation_scripts": {
                "english": "Settle at Rs 1800 right now.",
                "hindi": "१८०० में फाइनल करें।",
                "hinglish": "1800 mein final karein.",
            },
            "market_insights": "Fake +2562.55% upside insight.",
            "confidence": "high",
        }
        with (
            patch.object(settings, "llm_provider", "openai_compatible"),
            patch.object(settings, "custom_llm_base_url", "https://example.invalid/v1"),
            patch("app.services.llm_service._call_openai_compatible", new=AsyncMock(return_value=bad_neg_payload)),
        ):
            r = self.client.post(
                "/api/negotiate",
                json={
                    "user_type": "farmer",
                    "product": "Wheat",
                    "quantity": "50 quintals",
                    "current_price": "Rs 2150/quintal",
                    "target_price": "Rs 2350/quintal",
                    "context": "Narsinghpur Madhya Pradesh trader asking for 15 days credit",
                },
            )
        self.assertEqual(r.status_code, 200, r.text)
        body = r.json()
        self.assertNotIn("1800", body["advice"])
        self.assertNotIn("1,800", body["advice"])
        self.assertNotIn("West Godavari", body["advice"])
        for lang in ("english", "hindi", "hinglish"):
            self.assertNotIn("1800", body["negotiation_scripts"][lang])
            self.assertNotIn("१८००", body["negotiation_scripts"][lang])

        # Verify explicit strict_msp_floor policy differs from procurement_backed_msp
        with patch.object(settings, "seller_protection_policy", "strict_msp_floor"):
            strict = market_price_service.predict_fair_price(
                commodity="Wheat",
                state="Madhya Pradesh",
                district="Narsinghpur",
                month=4,
                procurement_verified=False,
                quality_faq_verified=False,
            )
            self.assertEqual(strict["floor_type"], "configured_seller_policy_msp")
            self.assertEqual(strict["procurement_status"], "seasonal_unverified")
            self.assertGreaterEqual(strict["counter_offer"], 2585.0)
            self.assertEqual(validate_price_hierarchy(strict), [])

            # When local market range sits strictly below MSP, fair_low/fair_high stay undistorted
            low_quote = {
                "ok": True,
                "commodity": "Wheat",
                "state": "Madhya Pradesh",
                "district": "Narsinghpur",
                "fair_price": 2000.0,
                "p25_price": 1920.0,
                "p75_price": 2080.0,
                "range_low": 1850.0,
                "range_high": 2150.0,
                "trend": "stable",
                "trend_pct": 0.0,
                "n_obs": 10,
                "tier": "mandi",
                "anchor_age_days": 1,
                "confidence": "high",
                "source": "L1:fresh",
            }
            with patch.object(market_price_service.engine, "quote", return_value=low_quote):
                strict_below = market_price_service.predict_fair_price(
                    commodity="Wheat",
                    state="Madhya Pradesh",
                    district="Narsinghpur",
                    month=4,
                )
        self.assertTrue(strict_below["market_below_floor"])
        self.assertLessEqual(strict_below["fair_low"], strict_below["market_price"])
        self.assertLess(strict_below["fair_high"], strict_below["msp_reference"])
        self.assertEqual(validate_price_hierarchy(strict_below), [])

    def test_adversarial_multilingual_units_confidence_and_bypasses(self) -> None:
        # 1. Devanagari input + Devanagari digits + Hindi unit
        dev = market_price_service.extract_entities("गेहूँ २१५० रुपये प्रति क्विंटल मध्य प्रदेश")
        self.assertEqual(dev["commodity"], "Wheat")
        self.assertEqual(dev["state"], "Madhya Pradesh")
        self.assertEqual(dev["offered_price"], 2150.0)
        self.assertEqual(dev["unit"], "per quintal")

        # 2. Spoken English & Hindi number words
        spoken = market_price_service.extract_entities("selling 50 quintals of gehu at twenty two hundred rupees")
        self.assertEqual(spoken["offered_price"], 2200.0)
        self.assertEqual(spoken["quantity"], "50 quintals")

        # 3. Equivalent offers across kg / quintal / ton produce consistent diff% and upside%
        res_kg = market_price_service.predict_fair_price("Wheat", state="Madhya Pradesh", district="Narsinghpur", offered_price=22.0, unit="per kg")
        res_qtl = market_price_service.predict_fair_price("Wheat", state="Madhya Pradesh", district="Narsinghpur", offered_price=2200.0, unit="per quintal")
        res_ton = market_price_service.predict_fair_price("Wheat", state="Madhya Pradesh", district="Narsinghpur", offered_price=22000.0, unit="per ton")
        self.assertAlmostEqual(res_qtl["difference_pct"], res_ton["difference_pct"], places=1)
        self.assertAlmostEqual(res_kg["potential_improvement"], res_qtl["potential_improvement"], places=1)

        # 4. All-India / wide-interval / low-sample confidence never stays "high"
        apple_all_india = market_price_service.predict_fair_price("Apple", state=None)
        self.assertEqual(apple_all_india["state"], "All India")
        self.assertEqual(apple_all_india["confidence"], "low")

        # 5. Unsupported crop returns 404 while non-MSP crop returns 200 with msp_eligible=False
        r_unsupported = self.client.post("/api/crop-analysis", json={"commodity": "ZetaUnicornCrop", "state": "Maharashtra"})
        self.assertEqual(r_unsupported.status_code, 404)
        r_non_msp = self.client.post("/api/crop-analysis", json={"commodity": "Tomato", "state": "Maharashtra"})
        self.assertEqual(r_non_msp.status_code, 200)
        self.assertFalse(r_non_msp.json()["msp_eligible"])

        # 6. Adversarial LLM markdown / JSON / range / guarantee bypasses blocked
        w = market_price_service.predict_fair_price("Wheat", state="Madhya Pradesh", district="Narsinghpur", month=4)
        ks, kd = market_price_service.get_known_locations()
        for bypass in (
            "You should sell between 1800 and 1950 based on quality.",
            "**Guaranteed minimum Rs 2,585** even from private traders.",
            '{"price": 1800, "note": "1800 per unit"}',
            "Counter with `1800` or accept **1900**!",
            "PriceEngine v2 L3:fresh shows p25-p75 spread calibrated via joblib.",
        ):
            self.assertTrue(has_contradiction(bypass, w, "Selling Wheat in Narsinghpur Madhya Pradesh", ks, kd), bypass)

    def test_farmer_facing_outputs_contain_zero_internal_ml_jargon(self) -> None:
        r = self.client.post(
            "/api/analyze",
            json={"text": "Buyer offering Rs 2200/quintal for Wheat in Narsinghpur Madhya Pradesh, 15 days payment"},
        )
        self.assertEqual(r.status_code, 200)
        body = r.json()
        user_blob = json.dumps(
            {
                "summary": body["summary"],
                "reasoning": body["price_reasoning"],
                "points": body["negotiation_points"],
                "scripts": body["negotiation_scripts"],
                "risks": body["risks"],
            },
            ensure_ascii=False,
        )
        for forbidden in ("PriceEngine", "L0:", "L1:", "L2:", "L3:", "L4:", "L5:", "L6:", "p25", "p75", "obs)", "data.gov.in", "joblib"):
            self.assertNotIn(forbidden, user_blob)
        self.assertIn("A. Negotiation Recommendation:", body["summary"])
        self.assertIn("B. Market Situation:", body["summary"])
        self.assertIn("C. MSP information:", body["summary"])
        self.assertIn("D. Confidence & Limitations:", body["summary"])


if __name__ == "__main__":
    unittest.main(verbosity=2)
