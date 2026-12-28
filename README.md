# Robin-Hood AI

[![License: MIT](https://img.shields.io/badge/License-MIT-green.svg)](LICENSE)
[![Live App](https://img.shields.io/badge/Frontend-Vercel-black)](https://robin-hood-ai.vercel.app)
[![Backend API](https://img.shields.io/badge/API-Render-46E3B7)](https://robinhood-ai-backend.onrender.com/docs)
[![Model Weights](https://img.shields.io/badge/HuggingFace-Qwen2.5--1.5B--QLoRA-yellow)](https://huggingface.co/DevashishEncodes/robinhood-negotiator-qwen2.5-1.5b)
[![Nightly Mandi Refresh](https://img.shields.io/badge/Data-Agmarknet%20%2B%20data.gov.in-blue)](.github/workflows/refresh-mandi.yml)

An open-source agricultural market intelligence and negotiation platform that bridges farmers, direct buyers, retailers, and small businesses across India.

Robin-Hood AI combines **PriceEngine v2** (an out-of-time validated Agmarknet pricing engine with **97.30% median accuracy / `R^2 = 0.950` at 1-day lag**), a **real-time `data.gov.in` Agmarknet API overlay**, **2026-27 Government MSP floors**, and a custom **QLoRA fine-tuned `Qwen2.5-1.5B` negotiation mediator** with an LLM contradiction sanitizer—running with zero proprietary LLM API dependencies.

---

## Live Deployment

| Service | Platform | URL |
| :--- | :--- | :--- |
| Frontend Web App | Vercel | https://robin-hood-ai.vercel.app |
| Backend API | Render | https://robinhood-ai-backend.onrender.com |
| Interactive API Docs | Render (Swagger UI) | https://robinhood-ai-backend.onrender.com/docs |
| Market Engine Status | Render (`GET /api/market-stats`) | https://robinhood-ai-backend.onrender.com/api/market-stats |
| Fine-Tuned LLM Endpoint | Modal Serverless | Deployed via `backend/ml/modal_serve.py` |
| Model Weights & GGUF | Hugging Face Hub | https://huggingface.co/DevashishEncodes/robinhood-negotiator-qwen2.5-1.5b |

---

## System Architecture

Robin-Hood AI separates **price truth** from **language generation** so the language model never invents mandi rates or contradicts market direction:

```mermaid
flowchart LR
    U["User (Voice / Text / Document)"] --> FE["Frontend (Vercel: React + Vite)"]
    FE -->|"HTTPS JSON"| API["FastAPI Backend (Render)"]
    API --> MP["MarketPriceService"]
    MP -->|"1. Live Lookup (6h cache)"| DG["data.gov.in Agmarknet API"]
    MP -->|"2. Fallback + Bounds + Trends"| PE["PriceEngine v2 (price_bundle.joblib, <1ms)"]
    MP -->|"3. MSP Floors & Rules"| GD["2026-27 MSP + Credit Risk"]
    GD -->|"Grounded Context"| LLM["LLM Router (llm_service.py)"]
    LLM -->|"openai_compatible"| MD["Modal QLoRA (Qwen2.5-1.5B)"]
    LLM -->|"ollama / local_only"| LOC["Local Ollama / Deterministic"]
    MD --> SAN["Contradiction Guard (_has_contradiction)"]
    SAN --> API
```

Every response passes through `_has_contradiction` and deterministic anchoring in `backend/app/services/llm_service.py` so hallucinated prices, mismatched mandi names, or inverted trends are rejected before reaching the client.

---

## Models and Benchmarks

Detailed training curves and architecture notes are archived in [RobinHood_AI_Model_Report.pdf](RobinHood_AI_Model_Report.pdf).

### 1. PriceEngine v2 (`price_bundle.joblib`, 5.54 MB) + Live `data.gov.in` Overlay

- **Runtime Footprint:** Pure `numpy` + `joblib` (`< 1 ms` per quote, **zero `pandas` or `scikit-learn`** in production).
- **Scale:** Built from **1,159,412 cleaned Agmarknet rows** (`2025-10-01` to `2026-04-21`) covering **332 commodities** and **31 states/UTs** (`0.50%` extreme typos rejected via `6x` commodity-state bounds).
- **Fallback Ladder (tuned on validation window):** `L0:fresh` (mandi+variety <=14d) -> `L1:fresh` (mandi <=14d) -> `L0:stale` -> `L1:stale` -> `L2:fresh` / `L3:fresh` (district) -> `L4..L6` (state/national), using a 3-day rolling median anchor and calibrated 80% uncertainty bands.
- **Live Overlay:** When `DATA_GOV_API_KEY` is configured, `live_mandi_service.py` queries resource `9ef84268-d588-465a-a308-a864a43d0070` (6-hour TTL cache), filters bad entries against `PriceEngine v2`'s `6x` typo bounds, and pairs live quotes with 30/60-day historical trends.

#### Leakage-Free Out-of-Time Evaluation (`tune_pricing.py`)

Evaluated strictly chronologically on unseen test records (`2026-03-01` to `2026-04-21`), after learning typo bounds (`< 2026-01-18`) and tuning ladder/bands (`2026-01-18` to `2026-02-28`):

| Horizon | Test Samples | `R^2` | Median Accuracy (`100 - MdAPE`) | Within +/-10% | Within +/-20% | 80% Band Coverage (Median Width) |
| :--- | :---: | :---: | :---: | :---: | :---: | :---: |
| **`h = 1` day** (live API / nightly target) | 59,986 | **0.950** | **97.30%** | **71.58%** | **86.65%** | **80.2%** (27%) |
| **`h = 7` days** (weekly fallback) | 59,976 | **0.915** | **93.75%** | **61.73%** | **80.46%** | **80.6%** (37%) |

*Note: `h = 1` and `h = 7` metrics measure out-of-time historical replay (`AsOf = Date - h`) on Agmarknet records. Prospective accuracy logging for live `data.gov.in` calls is an open contribution area.*

### 2. Negotiation Mediator LLM (`Qwen2.5-1.5B-Instruct` QLoRA)

- **Base Model:** `unsloth/Qwen2.5-1.5B-Instruct-bnb-4bit` (1,562,179,072 parameters)
- **LoRA Configuration:** `r = 16`, `lora_alpha = 16`, 18,464,768 trainable parameters (1.18% of base weights)
- **SFT Dataset:** 10,000 structured ChatML JSON examples (9,500 train / 500 eval) generated from `StackOverflowed512/indian-farmer-negotiation-data`
- **Training Run:** Tesla T4 GPU, 2 epochs (1,188 steps), Step 100 validation loss `0.1155`, final training loss `0.1365`
- **Exported Artifact:** `Qwen2.5-1.5B-Instruct.Q4_K_M.gguf` (986 MB)
- **CPU Inference Benchmark (Ollama Q4_K_M on Intel i5-1135G7, `n = 16` unseen samples):**
  - Valid JSON generation rate: **93.8%** (15/16)
  - Average CPU latency: **12.42s per turn**

---

## Project Structure

```text
robinhood-ai/
├── LICENSE
├── README.md
├── RobinHood_AI_Model_Report.pdf
├── .github/workflows/
│   └── refresh-mandi.yml                   # Nightly Agmarknet + data.gov.in bundle rebuild
├── frontend/                               # React + Vite + TailwindCSS web client
│   ├── public/
│   │   ├── logo.png
│   │   └── logo-avatar.png
│   └── src/
│       ├── components/                     # VoiceMic, FileUpload, RiskGauge, ContractAnalysis, NegotiationStrategy
│       ├── hooks/                          # useAnalysis (cold-start retry handling)
│       ├── pages/                          # HomePage (6-language animated prompts), NegotiatePage, AboutPage
│       └── services/                       # Axios API client
└── backend/                                # FastAPI backend + ML pipeline
    ├── .env.example
    ├── requirements.txt                    # Lightweight runtime (zero pandas/sklearn)
    ├── app/
    │   ├── main.py                         # FastAPI entrypoint and CORS configuration
    │   ├── config.py                       # Environment-driven LLM, PriceEngine, and data.gov.in config
    │   ├── artifacts/
    │   │   └── price_bundle.joblib         # PriceEngine v2 runtime bundle (5.54 MB)
    │   ├── models/
    │   │   └── schemas.py                  # Pydantic request/response contracts
    │   ├── prompts/
    │   │   └── negotiation.py              # Role-aware prompt templates
    │   ├── routers/
    │   │   └── negotiate.py                # /api/analyze, /api/negotiate, /api/crop-analysis, /api/market-stats, /api/health
    │   └── services/
    │       ├── price_engine.py             # Pure-NumPy RuntimePriceEngine (v2)
    │       ├── live_mandi_service.py       # data.gov.in Agmarknet API client + 6h cache
    │       ├── market_price_service.py     # Entity extraction, live overlay, MSP floors, counter-offer math
    │       ├── llm_service.py              # Provider router + _has_contradiction guard
    │       └── gemini_service.py           # Backward-compatible shim
    └── ml/
        ├── fetch_datasets.py               # Streams Agmarknet parquet & negotiation JSONL from Hugging Face
        ├── robinhood_pricing.py            # Builds & backtests PriceEngine v2 bundles
        ├── refresh_live_bundle.py          # Appends daily data.gov.in records & rebuilds price_bundle.joblib
        ├── tune_pricing.py                 # Validation-only tuning of window, freshness, and ladder order
        ├── eval_leakage_free.py            # Leakage-free evaluation harness
        ├── eval_delta_model.py             # Horizon-based delta evaluation harness
        ├── build_negotiation_sft_dataset.py # Generates 10,000 ChatML SFT training pairs
        ├── train_negotiation_lora_colab.ipynb # Unsloth QLoRA training & GGUF export notebook
        ├── Modelfile                       # Ollama model definition for Qwen2.5-1.5B Q4_K_M
        ├── modal_serve.py                  # Modal serverless OpenAI-compatible inference deployment
        └── upload_to_hf.py                 # Hugging Face Hub uploader for GGUF artifacts
```

---

## Local Development Setup

<details>
<summary>Expand backend, frontend, and local Ollama setup commands</summary>

### Prerequisites

- Python 3.11+
- Node.js 18+
- Optional: Ollama (for running the fine-tuned `Qwen2.5-1.5B` model completely offline)

### 1. Backend Setup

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

API documentation will be available at `http://localhost:8000/docs`.

### 2. Frontend Setup

```bash
cd frontend
npm install
npm run dev
```

Frontend will run at `http://localhost:5173`. Set `VITE_API_URL=http://localhost:8000` in `frontend/.env` for local development.

### 3. Running the Fine-Tuned Model Locally with Ollama (Optional)

Download `Qwen2.5-1.5B-Instruct.Q4_K_M.gguf` from `DevashishEncodes/robinhood-negotiator-qwen2.5-1.5b` into `backend/ml/`, then register and run it:

```bash
cd backend/ml
ollama create robinhood-negotiator -f Modelfile
```

In `backend/.env`, set:

```env
LLM_PROVIDER=ollama
OLLAMA_BASE_URL=http://localhost:11434
OLLAMA_MODEL=robinhood-negotiator
ENABLE_MARKET_MODEL=true
DATA_GOV_API_KEY=your_data_gov_in_key
```

</details>

---

## Retraining and Nightly Refresh

<details>
<summary>Expand PriceEngine v2 rebuild, tuning, and SFT commands</summary>

```bash
# Install offline ML/data dependencies (not needed in Render production)
pip install pandas pyarrow

# 1. Download raw datasets into backend/ml/data/raw/
python backend/ml/fetch_datasets.py

# 2. (Optional) Re-tune ladder order and windows on validation split
python backend/ml/tune_pricing.py --data "backend/ml/data/raw/mandi_daily_*.parquet" --horizons 1,7

# 3. Build PriceEngine v2 bundle
python backend/ml/robinhood_pricing.py build --data "backend/ml/data/raw/mandi_daily_*.parquet" --start 2025-10-01 --keep-days 90 --out backend/app/artifacts/price_bundle.joblib

# 4. Fetch latest data.gov.in rows and rebuild bundle
python backend/ml/refresh_live_bundle.py

# 5. Generate 10,000 ChatML SFT examples for QLoRA fine-tuning
python backend/ml/build_negotiation_sft_dataset.py
```

For automated nightly refreshes, `.github/workflows/refresh-mandi.yml` runs daily at `02:30 UTC` (`08:00 IST`) when the `DATA_GOV_API_KEY` repository secret is set. It rebuilds and validates `price_bundle.joblib`, then overwrites the rolling GitHub Release asset (`latest-price-bundle` -> `price_bundle.joblib`) so no daily binary commits are added to `main`. The FastAPI backend downloads that release asset on startup and refreshes it in the background every 24 hours without redeploying.

</details>

---

## Cloud Deployment

### LLM Inference Server (Modal)

```bash
pip install modal
modal setup
modal deploy backend/ml/modal_serve.py
```

### Backend (Render)

Set the following environment variables in Render (`rootDirectory: backend`):

```env
LLM_PROVIDER=openai_compatible
CUSTOM_LLM_BASE_URL=https://<your-modal-endpoint>.modal.run/v1
CUSTOM_LLM_API_KEY=none
CUSTOM_LLM_MODEL=robinhood-negotiator
ENABLE_MARKET_MODEL=true
DATA_GOV_API_KEY=<your-data-gov-in-api-key>
# Optional (defaults to this repository's rolling latest-price-bundle release asset)
PRICE_BUNDLE_URL=https://github.com/devashishrege18/RobinHood-AI/releases/download/latest-price-bundle/price_bundle.joblib
PRICE_BUNDLE_REFRESH_HOURS=24
```

To run Render with zero external LLM servers at $0/month, set `LLM_PROVIDER=local_only` to serve strictly from `PriceEngine v2` (`price_bundle.joblib`), `data.gov.in` live quotes, and the deterministic negotiation engine.

### Frontend (Vercel)

Deploy `frontend/` on Vercel and set `VITE_API_URL` to your Render backend URL.

---

## API Reference

| Endpoint | Method | Purpose |
| :--- | :---: | :--- |
| `/api/analyze` | `POST` | Analyze voice transcript, text deal, or uploaded contract document |
| `/api/negotiate` | `POST` | Structured multi-role negotiation advice (`farmer`, `customer`, `buyer`, `retailer`, `small_business`) |
| `/api/crop-analysis` | `POST` | Direct Agmarknet + live `data.gov.in` benchmark & bridge-price lookup (zero LLM latency) |
| `/api/market-stats` | `GET` | Returns `PriceEngine v2` status, `live_mandi_api_enabled`, commodity/state counts |
| `/api/health` | `GET` | Service health check (`market_model_ready` and active `llm_provider`) |

---

## Contributing

Contributions are open and welcome across backend ML, agricultural domain logic, NLP fine-tuning, and frontend UX.

### How to Contribute

1. Fork the repository on GitHub.
2. Create a feature branch from `main`:
   ```bash
   git checkout -b feat/your-feature-name
   ```
3. Verify your changes locally:
   - Backend: test `/api/health`, `/api/market-stats`, `/api/crop-analysis`, and `/api/analyze`.
   - ML: keep `backend/ml/data/` and `*.gguf` excluded via `.gitignore`.
   - Frontend: verify `npm run build` completes without errors.
4. Open a Pull Request against `main` with a clear description.

### Open Contribution Roadmap

- **Good First Issues:**
  - Expand regional crop and mandi aliases in `backend/app/services/market_price_service.py` (Marathi, Telugu, Tamil, Kannada, Gujarati, Punjabi, Bengali).
  - Add automated `pytest` CI checks covering `/api/analyze`, `/api/crop-analysis`, `/api/negotiate`, and `LiveMandiService`.
- **Agri-Domain & Backend:**
  - Make the MSP guard procurement-aware (factoring in active Kharif/Rabi procurement windows, state agency presence, and FAQ vs. high-moisture lots).
  - Add a net-realization calculator (transport cost, APMC mandi cess, commission, and moisture/quality deductions).
  - Add prospective accuracy logging comparing live `data.gov.in` quotes against next-day actuals.
- **ML & Datasets:**
  - Incorporate daily mandi arrival tonnage (`Arrivals`) into `PriceEngine v2` to capture harvest-peak supply gluts.
  - Expand multilingual Indian farmer-trader negotiation transcripts for QLoRA v2.

---

## License and Attribution

This project is licensed under the **MIT License** — see the [LICENSE](LICENSE) file for details.

Third-party model and dataset attributions:
- **Agmarknet Market Data:** Derived from `Devapriyaraja/mandi-india-daily-prices-2001-2026` and live `data.gov.in` Agmarknet feeds (original source: Agmarknet, Ministry of Agriculture and Farmers Welfare, Government of India, under the Government Open Data License - India).
- **Negotiation Fine-Tuning Base Model:** `Qwen2.5-1.5B-Instruct` by Alibaba Cloud, licensed under the Apache License 2.0.
- **Negotiation Dialogue Corpus:** Derived from `StackOverflowed512/indian-farmer-negotiation-data`.
