<div align="center">

<img src="frontend/public/logo-avatar.png" alt="Robin-Hood AI Logo" width="84" />

# Robin-Hood AI

**Open-Source Agricultural Market Intelligence, MSP Governance, and Multilingual Negotiation Platform**

[![License: MIT](https://img.shields.io/badge/License-MIT-16a34a.svg?style=for-the-badge)](LICENSE)
[![Live Web App](https://img.shields.io/badge/Live%20App-Vercel-0f172a?style=for-the-badge&logo=vercel)](https://robin-hood-ai.vercel.app)
[![Backend API](https://img.shields.io/badge/FastAPI-Render-46E3B7?style=for-the-badge&logo=render&logoColor=0f172a)](https://robinhood-ai-backend.onrender.com/docs)
[![Model Weights](https://img.shields.io/badge/HuggingFace-Qwen2.5--1.5B%20QLoRA-f59e0b?style=for-the-badge&logo=huggingface&logoColor=0f172a)](https://huggingface.co/DevashishEncodes/robinhood-negotiator-qwen2.5-1.5b)
[![Tests](https://img.shields.io/badge/Backend%20Tests-24%2F24%20Passing-22c55e?style=for-the-badge)](backend/tests)
[![Rolling Bundle Sync](https://img.shields.io/badge/Nightly%20Bundle-Rolling%20Release-2563eb?style=for-the-badge&logo=githubactions&logoColor=white)](.github/workflows/refresh-mandi.yml)

<br/>

<img src="docs/assets/hero-banner.svg" alt="Robin-Hood AI Animated Platform Overview" width="100%" />

<br/>

[Live App](https://robin-hood-ai.vercel.app) · [Swagger Docs](https://robinhood-ai-backend.onrender.com/docs) · [Architecture](#system-architecture) · [Benchmarks](#models-and-benchmarks) · [Safeguards](#deterministic-safeguards-and-msp-governance) · [API Playground](#api-playground) · [Setup](#local-development-setup) · [Contributing](#contributing)

</div>

---

> [!IMPORTANT]
> **Price Truth Separated From Language Generation:** Language models never invent mandi prices or procurement guarantees in Robin-Hood AI. Every market rate comes from **PriceEngine v2** and live **data.gov.in** Agmarknet feeds, passes through explicit MSP & unit rules, and is audited post-generation by a deterministic Python validator before reaching the farmer.

---

## Live Deployment

| Component | Platform | Endpoint / Resource | Runtime Notes |
| :--- | :--- | :--- | :--- |
| **Web Frontend** | Vercel | https://robin-hood-ai.vercel.app | React + Vite + TailwindCSS; voice, text, & document upload |
| **Backend API** | Render | https://robinhood-ai-backend.onrender.com | FastAPI with `<1 ms` pure-NumPy pricing (zero `pandas`/`sklearn`) |
| **Swagger Playground** | Render Docs | https://robinhood-ai-backend.onrender.com/docs | Interactive OpenAPI schema tester |
| **Engine Telemetry** | Render Metrics | https://robinhood-ai-backend.onrender.com/api/market-stats | Live engine version, `data_through` date, crop/state counts |
| **Fine-Tuned Mediator** | Modal Serverless | `backend/ml/modal_serve.py` | OpenAI-compatible `Qwen2.5-1.5B-Instruct` Q4_K_M endpoint |
| **Model Weights & GGUF** | Hugging Face Hub | [`DevashishEncodes/robinhood-negotiator-qwen2.5-1.5b`](https://huggingface.co/DevashishEncodes/robinhood-negotiator-qwen2.5-1.5b) | Exported `986 MB` GGUF + Ollama `Modelfile` |
| **Nightly Data Asset** | GitHub Releases | [`latest-price-bundle`](https://github.com/devashishrege18/RobinHood-AI/releases/tag/latest-price-bundle) | Rolling asset overwritten daily; **zero daily commits on `main`** |

---

## System Architecture

<div align="center">
  <img src="docs/assets/architecture-flow.svg" alt="Robin-Hood AI Animated Architecture Pipeline" width="100%" />
</div>

<details>
<summary><strong>Interactive Inspection: Explore End-to-End Request Lifecycle & Fallback Ladder</strong></summary>

1. **Multilingual Entity & Unit Extraction (`market_price_service.py`):**
   - Normalizes Devanagari digits (`०-९` -> `0-9`), English/Hindi spoken numbers (`twenty two hundred`, `पच्चीस सौ`), currency symbols (`Rs`, `INR`, `₹`, `रु`), and regional aliases across Latin and Devanagari scripts.
   - Rejects quantity tokens (`50 quintals`, `100 kg`) and durations (`15 days`) from being misread as price offers (eliminating the `+2562.55%` quantity-capture failure mode).
2. **Real-Time Live Overlay + PriceEngine v2 (`live_mandi_service.py` + `price_engine.py`):**
   - When `DATA_GOV_API_KEY` is configured, queries `api.data.gov.in` resource `9ef84268-d588-465a-a308-a864a43d0070` with browser-compatible headers and a 6-hour in-memory TTL cache.
   - Filters API outliers against `6x` commodity-state log-median bounds learned from `1,159,412` cleaned Agmarknet rows.
   - Uses a validation-tuned fallback ladder (`L0..L6` internal tiers mapped cleanly to district/state/all-India explanations in user prose).
3. **Structured Farmer Presentation (`_describe_market_source`, `build_negotiation_scripts`):**
   - Strips all internal ML identifiers (`PriceEngine v2`, `L0..L6`, `p25/p75`, `joblib`) from farmer-facing output and presents four scannable sections: **Negotiation Recommendation**, **Market Situation**, **MSP Information**, and **Confidence & Limitations**, plus natural English, Hindi, and Hinglish scripts.

</details>

---

## Deterministic Safeguards and MSP Governance

> [!NOTE]
> An official **Minimum Support Price (MSP)** is **not** automatically the clearing price of a private mandi trade. Robin-Hood AI strictly separates **Actual Mandi Price**, **Official MSP Reference**, **Verified Government Procurement**, and **Configurable Seller Protection Policy**.

| Safeguard Layer | What It Guarantees | Where Enforced |
| :--- | :--- | :--- |
| **Unit Normalization** | Converts `Rs/kg`, `Rs/quintal`, and `Rs/ton` before any comparison; rejects >8x cross-unit corruption | [`market_price_service.py`](backend/app/services/market_price_service.py) |
| **Null-Safe Improvement %** | Calculates `((counter - offer) / offer) * 100` for sellers and `((offer - counter) / offer) * 100` for buyers; returns `null` if baseline is missing or `<= 0` | `compute_potential_improvement()` |
| **Undistorted Market Band** | `fair_low <= market_price <= fair_high` always reflects genuine local mandi spreads even when an MSP or policy floor sits higher | `predict_fair_price()` |
| **MSP Eligibility & Procurement Split** | Covers notified raw CACP crops (`Wheat`, `Paddy (Common)`, `Maize`, `Jowar`, `Bajra`, `Arhar`, `Moong`, `Urad`, `Groundnut`, `Soyabean`, `Mustard`, `Cotton`, `Bengal Gram`); excludes milled `Rice`, `Basmati`, and horticulture (`Tomato`, `Onion`, `Potato`); defaults MSP to advisory unless procurement & FAQ grade are verified | `_assess_msp()` |
| **Post-LLM Deterministic Validator** | Strips Markdown/JSON wrappers, normalizes Devanagari digits, catches bare price quotes (`1800 mein final`, `२१०० में फाइनल करें`), blocks below-floor advice, blocks invented mandis/trends, and replaces invalid EN/HI/HG scripts | [`negotiation_validator.py`](backend/app/services/negotiation_validator.py) |
| **Calibrated Confidence** | Downgrades confidence on `All India` fallbacks, stale/state-only data, low observation counts, or wide prediction intervals | [`price_engine.py`](backend/app/services/price_engine.py) |

---

## Models and Benchmarks

<div align="center">
  <img src="docs/assets/benchmark-bars.svg" alt="PriceEngine v2 Out-of-Time Benchmarks" width="100%" />
</div>

Full evaluation curves and dataset analysis are archived in [RobinHood_AI_Model_Report.pdf](RobinHood_AI_Model_Report.pdf).

### 1. PriceEngine v2 (`price_bundle.joblib`, 5.54 MB)

- **Corpus Scale:** `1,159,412` cleaned Agmarknet rows (`2025-10-01` to `2026-04-21`) across **332 commodities** and **31 states/UTs** (`0.50%` extreme typos rejected via `6x` historical bounds).
- **Chronological Zero-Leakage Split (`tune_pricing.py`):**
  - Bounds fit strictly on data `< 2026-01-18`
  - Anchor window (`3d`), freshness window (`14d`), ladder order, and 80% conformal bands tuned on `2026-01-18` to `2026-02-28`
  - Evaluated once on unseen future dates `2026-03-01` to `2026-04-21` using strict causal lookback `AsOf = Date - h`

| Evaluation Regime | Test Samples | `R^2` | Median Accuracy (`100 - MdAPE`) | Within +/-10% | Within +/-20% | 80% Band Coverage (Width) |
| :--- | :---: | :---: | :---: | :---: | :---: | :---: |
| **PriceEngine v2 (`h = 1` day replay)** | 59,986 | **0.950** | **97.30%** | **71.58%** | **86.65%** | **80.2%** (27%) |
| **PriceEngine v2 (`h = 7` days replay)** | 59,976 | **0.915** | **93.75%** | **61.73%** | **80.46%** | **80.6%** (37%) |
| **Prior Leaked Hybrid (honest test)** | 80,000 | `< 0.0` | -- | -- | -- | Uncalibrated |

### 2. Negotiation Mediator LLM (`Qwen2.5-1.5B-Instruct` QLoRA)

| Attribute | Verified Value |
| :--- | :--- |
| **Base Architecture** | `unsloth/Qwen2.5-1.5B-Instruct-bnb-4bit` (`1,562,179,072` params) |
| **LoRA Adapter** | `r = 16`, `lora_alpha = 16`, `18,464,768` trainable params (`1.18%`) |
| **Fine-Tuning Dataset** | `10,000` ChatML JSON examples (`9,500` train / `500` eval) via [`StackOverflowed512/indian-farmer-negotiation-data`](https://huggingface.co/datasets/StackOverflowed512/indian-farmer-negotiation-data) |
| **T4 Training Metrics** | `2` epochs (`1,188` steps), Step 100 val loss `0.1155`, final train loss `0.1365` |
| **Exported GGUF & CPU Benchmark** | `986 MB` (`Q4_K_M`) · **93.8% valid JSON (`15/16`)** · `12.42s` avg CPU latency on Ollama |

---

## Interactive Farmer Response Showcase

<details>
<summary><strong>Click to inspect real validated outputs across Wheat (MP), Tomato (MH), Onion Buyer Role (KA), and Devanagari Paddy (AP)</strong></summary>

#### 1. Seller — Wheat in Narsinghpur, Madhya Pradesh (`POST /api/analyze`, Rs 2,200/quintal, 15d credit)

```text
Suggested Counter-Offer : Rs 2,354.62/quintal  |  Estimated Upside vs Offer : +7.03%  |  Confidence : medium

A. Negotiation Recommendation: Open at ₹2,354.62/quintal, aim to settle near ₹2,276.14/quintal,
   and keep ₹2,152.80/quintal as your recommended seller-protection floor.
B. Market Situation: Based on recent district-level mandi price data from Narsinghpur, Madhya Pradesh,
   Wheat benchmarks at ₹2,242.50/quintal (market range ₹2,103.22 - ₹2,391.01/quintal; trend: stable, -0.9%).
C. MSP information: Official MSP is ₹2,585.00/quintal (reference only — procurement unverified and outside
   main harvest window; it does not guarantee private-market buyers will pay this rate).
D. Confidence & Limitations: Medium — based on district or multi-day mandi data in your region.
```

#### 2. Hinglish & Hindi Negotiation Scripts Generated for Farmers

- **English:** *"Looking at recent Wheat prices around ₹2,242.50/quintal in Narsinghpur, Madhya Pradesh mandi, you can open at ₹2,354.62/quintal. Once lot quality and same-day payment terms are clear, aim to settle near ₹2,276.14/quintal."*
- **Hinglish:** *"Bhai sahab, mandi ka haal dekhte hue Wheat ke liye ₹2,354.62/quintal se baat shuru kar sakte hain. Quality aur payment terms clear karne ke baad ₹2,276.14/quintal ke aas-paas settlement ki koshish karein."*
- **Hindi:** *"भाई साहब, मंडी का हाल देखते हुए Wheat के लिए ₹2,354.62/quintal (प्रति क्विंटल) से बात शुरू कर सकते हैं। साफ़ गुणवत्ता और भुगतान की शर्तें साफ़ होने के बाद ₹2,276.14/quintal के आसपास सौदा पक्का करने की कोशिश करें।"*

#### 3. Multi-Role & Multi-Unit Verification (`POST /api/crop-analysis` & `POST /api/negotiate`)

- **Tomato Seller (`per kg`, Nashik, Maharashtra, Non-MSP):** Offer `14/kg` -> Modal `₹18.55/kg`, `msp_eligible: false`, Opening Counter `₹18.54/kg`, Settlement Target `₹18.18/kg`.
- **Onion Direct Buyer (`per ton`, Karnataka, `user_type: "customer"`):** Offer `14,000/ton` -> Buyer Counter `₹11,760.00/ton`, Settlement Target `₹12,250.00/ton`.
- **Devanagari Input (`"धान २३०० रुपये प्रति क्विंटल आंध्र प्रदेश, 15 दिन उधार"`):** Extracted `Paddy (Common)`, `2300/quintal`, `Andhra Pradesh`, `15 days` credit, flagged `"Below Official MSP Reference"` (`₹2,441.00/quintal`, unverified) & `"Below-Mandi Offer Price"`.

</details>

---

## Zero-Commit Nightly Refresh Pipeline

```mermaid
sequenceDiagram
    participant GHA as GitHub Actions (08:00 AM IST Daily)
    participant DG as data.gov.in Agmarknet API
    participant RLB as refresh_live_bundle.py
    participant REL as GitHub Release (latest-price-bundle)
    participant RND as Render FastAPI Backend

    GHA->>RLB: Download parquet + start refresh (concurrency guarded)
    RLB->>DG: Reusable Session + Browser UA + Split Timeout (10s, 60s)
    Note over RLB,DG: Retries ReadTimeout, 429 and 5xx up to 4x with backoff - aborts fast on 401 or 403
    DG-->>RLB: Paginated JSON records (up to 10,000)
    RLB->>RLB: Observation-key dedup & price corrections -> os.replace() CSV
    RLB->>RLB: Rebuild temp bundle -> Validate joblib schema -> os.replace()
    RLB-->>GHA: Exit 0 (retains prior bundle untouched on any failure)
    GHA->>REL: Overwrite price_bundle.joblib asset (--latest=false, ZERO commits to main)
    RND->>REL: Background startup & 24h sync -> hot-reload RuntimePriceEngine
```

> [!TIP]
> **Failure Recovery Built In:** If `data.gov.in` times out or returns malformed JSON, the existing CSV and `price_bundle.joblib` remain untouched. Even if a prior run appended CSV rows and crashed before building the bundle, the next run still rebuilds the bundle when `appended == 0`.

---

## API Playground

<details>
<summary><strong>Click to copy ready-to-run curl and PowerShell requests</strong></summary>

#### Contract & Deal Analysis (`POST /api/analyze`)

```bash
curl -X POST "https://robinhood-ai-backend.onrender.com/api/analyze" \
  -H "Content-Type: application/json" \
  -d '{
    "text": "Buyer offering Rs 2200 per quintal for Wheat in Narsinghpur Madhya Pradesh with 15 days delayed payment",
    "language": "en"
  }'
```

#### Direct Zero-LLM Crop Benchmark (`POST /api/crop-analysis`)

```bash
curl -X POST "https://robinhood-ai-backend.onrender.com/api/crop-analysis" \
  -H "Content-Type: application/json" \
  -d '{
    "commodity": "Wheat",
    "state": "Madhya Pradesh",
    "district": "Narsinghpur",
    "offered_price": 2200,
    "unit": "per quintal",
    "payment_days": 15
  }'
```

#### PowerShell Quick Check (`/api/health` & `/api/market-stats`)

```powershell
Invoke-RestMethod "https://robinhood-ai-backend.onrender.com/api/health"
Invoke-RestMethod "https://robinhood-ai-backend.onrender.com/api/market-stats"
```

| Endpoint | Method | Purpose |
| :--- | :---: | :--- |
| `/api/analyze` | `POST` | Full contract risk, market comparison, grounded EN/HI/HG scripts, and `price_breakdown` |
| `/api/negotiate` | `POST` | Multi-turn advisory supporting `farmer`, `customer`, `buyer`, `retailer`, and `small_business` roles |
| `/api/crop-analysis` | `POST` | Direct Agmarknet + live `data.gov.in` benchmark & floor breakdown (zero LLM latency) |
| `/api/market-stats` | `GET` | Live model metadata (`engine_version`, `data_through`, `live_mandi_api_enabled`, counts) |
| `/api/health` | `GET` | Service readiness & configured LLM provider |

</details>

---

## Local Development Setup

<details>
<summary><strong>Click for Backend, Frontend, Ollama Local Mode, and Cloud Deployment Guides</strong></summary>

### Prerequisites
- Python `3.11+`
- Node.js `18+`
- Optional: [Ollama](https://ollama.com) for 100% offline local LLM inference

### 1. Backend API

```bash
cd backend
python -m venv venv

# Windows PowerShell
.\venv\Scripts\Activate.ps1

# macOS / Linux
source venv/bin/activate

pip install -r requirements.txt
cp .env.example .env
uvicorn app.main:app --reload --host 0.0.0.0 --port 8000
```

### 2. Frontend Client

```bash
cd frontend
npm install
npm run dev
```

Set `VITE_API_URL=http://localhost:8000` in `frontend/.env` for local API calls.

### 3. Offline Fine-Tuned LLM via Ollama (Optional)

Download `Qwen2.5-1.5B-Instruct.Q4_K_M.gguf` from `DevashishEncodes/robinhood-negotiator-qwen2.5-1.5b` into `backend/ml/`, then register:

```bash
cd backend/ml
ollama create robinhood-negotiator -f Modelfile
```

Set `LLM_PROVIDER=ollama`, `OLLAMA_MODEL=robinhood-negotiator`, and optionally `DATA_GOV_API_KEY` in `backend/.env`.

### 4. Cloud Deployment (Modal + Render + Vercel)

```bash
# Deploy Modal Qwen2.5-1.5B inference server
pip install modal
modal setup
modal deploy backend/ml/modal_serve.py
```

Configure Render (`rootDirectory: backend`):

```env
LLM_PROVIDER=openai_compatible
CUSTOM_LLM_BASE_URL=https://<your-modal-endpoint>.modal.run/v1
CUSTOM_LLM_API_KEY=none
CUSTOM_LLM_MODEL=robinhood-negotiator
ENABLE_MARKET_MODEL=true
DATA_GOV_API_KEY=<your-data-gov-in-api-key>
PRICE_BUNDLE_URL=https://github.com/devashishrege18/RobinHood-AI/releases/download/latest-price-bundle/price_bundle.joblib
PRICE_BUNDLE_REFRESH_HOURS=24
```

To run Render at `$0/month` with zero external LLM servers, set `LLM_PROVIDER=local_only`.

</details>

---

## Testing and Retraining

```bash
# Run complete backend test suite (24 tests covering negotiation safeguards + nightly refresh reliability)
python -m unittest discover -s backend/tests -v

# Verify frontend production build
cd frontend && npm run build
```

<details>
<summary><strong>Click to view offline ML training, tuning, and bundle rebuild scripts</strong></summary>

```bash
pip install pandas pyarrow

# 1. Stream raw datasets into backend/ml/data/raw/
python backend/ml/fetch_datasets.py

# 2. Tune ladder order & bands on chronological validation window
python backend/ml/tune_pricing.py --data "backend/ml/data/raw/mandi_daily_*.parquet" --horizons 1,7

# 3. Rebuild PriceEngine v2 bundle manually
python backend/ml/robinhood_pricing.py build --data "backend/ml/data/raw/mandi_daily_*.parquet" --start 2025-10-01 --keep-days 365 --dayfirst --out backend/app/artifacts/price_bundle.joblib

# 4. Run live API fetch + atomic CSV/bundle rebuild
python backend/ml/refresh_live_bundle.py

# 5. Generate 10,000 ChatML SFT pairs for QLoRA fine-tuning
python backend/ml/build_negotiation_sft_dataset.py
```

</details>

---

## Project Structure

```text
robinhood-ai/
├── LICENSE
├── README.md
├── RobinHood_AI_Model_Report.pdf
├── docs/assets/
│   ├── hero-banner.svg                     # Animated multilingual hero showcase SVG
│   ├── architecture-flow.svg               # Animated SMIL data & safeguard flow diagram
│   └── benchmark-bars.svg                  # Animated out-of-time accuracy progress chart
├── .github/workflows/
│   └── refresh-mandi.yml                   # Nightly refresh -> rolling GitHub Release asset
├── frontend/                               # React + Vite + TailwindCSS web client
│   ├── public/
│   └── src/
│       ├── components/                     # VoiceMic, FileUpload, RiskGauge, ContractAnalysis, NegotiationStrategy
│       ├── hooks/                          # useAnalysis (cold-start retry handling)
│       ├── pages/                          # HomePage, NegotiatePage, AboutPage
│       └── services/                       # Axios API client
└── backend/                                # FastAPI backend + ML pipeline
    ├── .env.example
    ├── requirements.txt                    # Zero pandas / scikit-learn runtime
    ├── app/
    │   ├── main.py                         # FastAPI app + lifespan rolling-release bundle sync
    │   ├── config.py                       # LLM, PriceEngine, MSP policy & release sync config
    │   ├── artifacts/
    │   │   └── price_bundle.joblib         # PriceEngine v2 runtime bundle (5.54 MB)
    │   ├── models/
    │   │   └── schemas.py                  # Pydantic API request/response contracts
    │   ├── prompts/
    │   │   └── negotiation.py              # Role-aware prompt templates
    │   ├── routers/
    │   │   └── negotiate.py                # /api/analyze, /api/negotiate, /api/crop-analysis, /api/market-stats, /api/health
    │   └── services/
    │       ├── price_engine.py             # Pure-NumPy RuntimePriceEngine (v2)
    │       ├── live_mandi_service.py       # data.gov.in client (6h cache + browser UA + 6x typo bounds)
    │       ├── market_price_service.py     # Multilingual extraction, MSP rules, scripts & release refresh
    │       ├── negotiation_validator.py    # Post-LLM deterministic price, trend & script shield
    │       ├── llm_service.py              # Multi-provider LLM router
    │       └── gemini_service.py           # Backward-compatible shim
    ├── ml/
    │   ├── fetch_datasets.py               # Hugging Face parquet & SFT JSONL downloader
    │   ├── robinhood_pricing.py            # PriceEngine v2 trainer, calibrator & backtester
    │   ├── refresh_live_bundle.py          # Retry/backoff fetcher, atomic CSV & atomic bundle builder
    │   ├── tune_pricing.py                 # Chronological validation tuner
    │   ├── eval_leakage_free.py            # Strict leakage-free evaluation harness
    │   ├── eval_delta_model.py             # Multi-horizon change-model harness
    │   ├── build_negotiation_sft_dataset.py # 10,000-sample ChatML generator
    │   ├── train_negotiation_lora_colab.ipynb # Unsloth QLoRA Colab notebook
    │   ├── modal_serve.py                  # Modal serverless LLM serving
    │   ├── Modelfile                       # Ollama model manifest
    │   └── upload_to_hf.py                 # Hugging Face Hub uploader
    └── tests/
        ├── test_negotiation_consistency.py # 10 MSP, unit, role, Devanagari & validator bypass tests
        └── test_refresh_live_bundle.py     # 14 mocked API retry, dedup, atomic swap & release sync tests
```

---

## Contributing

Contributions are open across backend ML, agricultural policy coverage, regional language aliases, and frontend UX.

1. Fork the repository and create a branch from `main`: `git checkout -b feat/your-feature-name`
2. Run backend checks: `python -m unittest discover -s backend/tests -v`
3. Keep `backend/ml/data/` and `*.gguf` untracked (enforced via `.gitignore`).
4. Verify frontend builds cleanly: `cd frontend && npm run build`
5. Open a Pull Request describing your changes and test results.

### High-Impact Contribution Ideas
- **Good First Issues:** Add regional crop/mandi aliases in Marathi, Telugu, Tamil, Kannada, Gujarati, Punjabi, and Bengali inside `backend/app/services/market_price_service.py`; add automated GitHub Actions PR test workflows.
- **Agri-Domain:** Extend CACP MSP tables to cover `Ragi`, `Barley`, `Lentil`, `Sunflower`, `Sesamum`, `Copra`, `Jute`, and `Sugarcane` FRP; build transport, mandi cess, and moisture deduction calculators for net realization.
- **Live Telemetry & ML:** Log prospective `data.gov.in` predictions vs next-day actual mandi quotes; integrate daily arrival tonnage (`Arrivals`) into `PriceEngine v2`.

---

## License and Attribution

Released under the **MIT License** — see [LICENSE](LICENSE) for full terms.

- **Agmarknet Market Data:** Derived from [`Devapriyaraja/mandi-india-daily-prices-2001-2026`](https://huggingface.co/datasets/Devapriyaraja/mandi-india-daily-prices-2001-2026) and live `data.gov.in` Agmarknet feeds (original source: Agmarknet, Ministry of Agriculture and Farmers Welfare, Government of India, under the Government Open Data License - India).
- **Negotiation Base LLM:** `Qwen2.5-1.5B-Instruct` by Alibaba Cloud (Apache License 2.0).
- **Negotiation Corpus:** Derived from [`StackOverflowed512/indian-farmer-negotiation-data`](https://huggingface.co/datasets/StackOverflowed512/indian-farmer-negotiation-data).
