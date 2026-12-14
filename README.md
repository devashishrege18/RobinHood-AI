# Robin-Hood AI

An open-source agricultural market intelligence and negotiation platform that bridges farmers, direct buyers, retailers, and small businesses.

Robin-Hood AI pairs a locally trained Indian mandi price prediction model (built on 6.28 million Agmarknet records) with a custom QLoRA fine-tuned `Qwen2.5-1.5B` negotiation mediator. It analyzes voice transcripts, text queries, and uploaded deal documents to surface contract risks, verify offered rates against regional market benchmarks, and generate actionable English and Hinglish counter-offer strategies without relying on proprietary third-party LLM APIs.

---

## Live Deployment

| Service | Platform | URL |
| :--- | :--- | :--- |
| Frontend Web App | Vercel | https://robin-hood-ai.vercel.app |
| Backend API | Render | https://robinhood-ai-backend.onrender.com |
| Interactive API Docs | Render (Swagger UI) | https://robinhood-ai-backend.onrender.com/docs |
| Fine-Tuned LLM Endpoint | Modal Serverless | Deployed via `backend/ml/modal_serve.py` |
| Model Weights & GGUF | Hugging Face Hub | https://huggingface.co/DevashishEncodes/robinhood-negotiator-qwen2.5-1.5b |

---

## System Architecture

Robin-Hood AI uses a two-model hybrid architecture so the language model never hallucinates crop prices:

```text
User (Browser — Voice / Text / Document Upload)
  |
  v
Frontend (Vercel — React, Vite, TailwindCSS)
  |  HTTPS JSON
  v
Backend API (Render — FastAPI)
  |
  |-- 1. MarketPriceService (backend/app/services/market_price_service.py)
  |        - Extracts crop, state, district, quantity, urgency, offered price
  |        - Runs HistGradientBoostingRegressor + Agmarknet lookup tables
  |        - Computes fair modal price, bargaining band, 60-day trend, counter-offer
  |
  |-- 2. LLM Router (backend/app/services/llm_service.py)
           - openai_compatible -> Modal / llama-cpp-python (Qwen2.5-1.5B Q4_K_M)
           - ollama            -> Local desktop inference (robinhood-negotiator)
           - local_only        -> Deterministic Agmarknet + rule-based fallback
           - gemini            -> Optional Google Gemini fallback (if configured)
```

Before returning any response to the client, the backend deterministically anchors `market_comparison`, `suggested_price`, and `improvement_pct` to the Agmarknet model output.

---

## Models and Benchmarks

Detailed charts and methodology are also archived in `RobinHood_AI_Model_Report.pdf`.

### 1. Crop and Mandi Fair-Price Model (`crop_price_bundle.joblib`, 0.59 MB)

- **Source Dataset:** `Devapriyaraja/mandi-india-daily-prices-2001-2026` (2025 + 2026 Agmarknet daily records)
- **Dataset Scale:** 6,409,914 raw rows cleaned to **6,280,461 rows** (`2025-01-01` to `2026-04-21`) across **334 commodities**, **31 states/UTs**, and **542 districts** (2026)
- **Algorithm:** `HistGradientBoostingRegressor` with `TargetEncoder` (Commodity, State, District, Variety, `Commodity||State` interaction, cyclic Month sin/cos, Year; target `log1p(Modal_Price)`) blended with hierarchical Agmarknet lookup medians and 60-day trend calculations
- **Validation Split:** 350,000 training records (prior to `2026-03-01`) evaluated on 80,000 chronological holdout records (`2026-03-01` to `2026-04-21`)

#### Overall Holdout Accuracy (`n = 80,000`)

| Model Variant | R^2 | MAE (INR/qtl) | Median AE (INR/qtl) | Mean Accuracy (100 - MAPE) | Median Accuracy (100 - MdAPE) | Within +/-20% | Within +/-30% |
| :--- | :---: | :---: | :---: | :---: | :---: | :---: | :---: |
| Standalone ML Regressor (strict future holdout) | 0.7940 | 988.01 | 528.97 | 75.96% | 82.47% | 55.5% | 72.4% |
| Full Hybrid Service (Agmarknet Stats + ML) | 0.8800 | 817.04 | 453.53 | 79.04% | 85.40% | 61.9% | 77.1% |

Note: The standalone regressor was strictly trained on records prior to `2026-03-01`. The Full Hybrid Service blends that regressor with hierarchical lookup statistics aggregated across the full `2025-01-01` to `2026-04-21` window.

#### Per-Crop Accuracy Breakdown (Hybrid Service on 2026 Holdout)

| Commodity | Test Samples | MAE (INR/qtl) | Median % Error | Median Accuracy | Within +/-20% |
| :--- | :---: | :---: | :---: | :---: | :---: |
| Cotton | 353 | 437 | 4.8% | 95.2% | 97.7% |
| Mustard | 1,251 | 369 | 4.9% | 95.1% | 99.7% |
| Wheat | 3,560 | 132 | 5.1% | 94.9% | 99.3% |
| Maize | 986 | 198 | 10.2% | 89.8% | 85.3% |
| Paddy (Common) | 1,227 | 363 | 10.5% | 89.5% | 73.8% |
| Onion | 2,734 | 395 | 17.7% | 82.3% | 55.0% |
| Tomato | 2,608 | 390 | 18.8% | 81.2% | 51.8% |
| Potato | 2,649 | 337 | 19.9% | 80.1% | 50.7% |

### 2. Negotiation Mediator LLM (`Qwen2.5-1.5B-Instruct` QLoRA)

- **Base Model:** `unsloth/Qwen2.5-1.5B-Instruct-bnb-4bit` (1,562,179,072 parameters)
- **LoRA Configuration:** `r = 16`, `lora_alpha = 16`, 18,464,768 trainable parameters (1.18% of base weights)
- **SFT Dataset:** 10,000 structured ChatML JSON examples (9,500 train / 500 eval) generated from `StackOverflowed512/indian-farmer-negotiation-data` (5,000 deals across 30 crops and 18 states)
- **Training Run:** Tesla T4 GPU, 2 epochs (1,188 steps), effective batch size 16, runtime 4,948.15s, Step 100 validation loss `0.1155`, final training loss `0.1365`
- **Exported Artifact:** `Qwen2.5-1.5B-Instruct.Q4_K_M.gguf` (986 MB)
- **CPU Inference Benchmark (Ollama Q4_K_M on Intel i5-1135G7, n = 16 unseen samples):**
  - Valid JSON generation rate: **93.8%** (15/16)
  - Average CPU latency: **12.42s per turn**
  - Verified end-to-end on `POST /api/analyze` and `POST /api/negotiate` with `CONTRACT_ANALYSIS_PROMPT` schema grounding

---

## Project Structure

```text
robinhood-ai/
├── LICENSE
├── README.md
├── RobinHood_AI_Model_Report.pdf
├── frontend/                              # React + Vite + TailwindCSS web client
│   ├── public/
│   │   ├── logo.png
│   │   └── logo-avatar.png
│   └── src/
│       ├── components/                    # VoiceMic, FileUpload, RiskGauge, ContractAnalysis, NegotiationStrategy
│       ├── hooks/                         # useAnalysis (with cold-start retry handling)
│       ├── pages/                         # HomePage (6-language animated prompts), NegotiatePage, AboutPage
│       └── services/                      # Axios API client
└── backend/                               # FastAPI backend + ML pipeline
    ├── .env.example
    ├── requirements.txt
    ├── app/
    │   ├── main.py                        # FastAPI entrypoint and CORS configuration
    │   ├── config.py                      # Environment-driven LLM & model configuration
    │   ├── artifacts/
    │   │   └── crop_price_bundle.joblib   # Trained Agmarknet regressor + lookup bundle (0.59 MB)
    │   ├── models/
    │   │   └── schemas.py                 # Pydantic request/response contracts
    │   ├── prompts/
    │   │   └── negotiation.py             # Role-aware prompt templates (farmer, customer, buyer, retailer, SMB)
    │   ├── routers/
    │   │   └── negotiate.py               # /api/analyze, /api/negotiate, /api/crop-analysis, /api/market-stats, /api/health
    │   └── services/
    │       ├── market_price_service.py    # Entity extraction, Agmarknet ML inference, deterministic fallback
    │       ├── llm_service.py             # Provider router (openai_compatible, ollama, gemini, local_only, auto)
    │       └── gemini_service.py          # Backward-compatible shim
    └── ml/
        ├── fetch_datasets.py              # Streams Agmarknet parquet & negotiation JSONL from Hugging Face
        ├── prepare_training_data.py       # Cleans 6.4M+ rows and builds hierarchical lookup stats + train/test split
        ├── train_crop_price_model.py      # Trains HistGradientBoostingRegressor and exports crop_price_bundle.joblib
        ├── build_negotiation_sft_dataset.py # Generates 10,000 ChatML SFT training pairs
        ├── train_negotiation_lora_colab.ipynb # Unsloth QLoRA training & GGUF export notebook
        ├── Modelfile                      # Ollama model definition for Qwen2.5-1.5B Q4_K_M
        ├── modal_serve.py                 # Modal serverless OpenAI-compatible inference deployment
        └── upload_to_hf.py                # Hugging Face Hub uploader for GGUF artifacts
```

---

## Local Development Setup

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
```

Start the FastAPI server:

```bash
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
```

---

## Retraining Pipeline

To refresh the crop pricing model or rebuild the negotiation SFT dataset from scratch:

```bash
# Install offline data prep dependencies if not in runtime venv
pip install pandas pyarrow

# 1. Download raw datasets into backend/ml/data/raw/
python backend/ml/fetch_datasets.py

# 2. Aggregate Agmarknet stats and build temporal train/test arrays
python backend/ml/prepare_training_data.py

# 3. Train HistGradientBoostingRegressor and export crop_price_bundle.joblib
python backend/ml/train_crop_price_model.py

# 4. Generate 10,000 ChatML SFT examples for QLoRA fine-tuning
python backend/ml/build_negotiation_sft_dataset.py
```

For LLM fine-tuning, open `backend/ml/train_negotiation_lora_colab.ipynb` in Google Colab with a T4 GPU runtime.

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
```

To run Render with zero external LLM servers at $0/month, set `LLM_PROVIDER=local_only` to serve strictly from `crop_price_bundle.joblib` and the deterministic negotiation engine.

### Frontend (Vercel)

Deploy `frontend/` on Vercel and set `VITE_API_URL` to your Render backend URL.

---

## API Reference

### `POST /api/analyze`

Analyze a voice transcript, text query, or uploaded contract document.

```json
{
  "text": "I am a farmer in Madhya Pradesh selling 40 quintal wheat. Buyer offered Rs 2150 per quintal with 45 days payment.",
  "file_content": "",
  "file_name": "",
  "language": "en"
}
```

### `POST /api/negotiate`

Structured negotiation endpoint supporting `farmer`, `customer`, `buyer`, `retailer`, and `small_business` roles.

### `POST /api/crop-analysis`

Direct Agmarknet ML benchmark lookup with zero LLM latency.

```json
{
  "commodity": "Wheat",
  "state": "Madhya Pradesh",
  "offered_price": 2150,
  "urgency": "medium"
}
```

### `GET /api/market-stats`

Returns loaded pricing model metrics, supported commodity count, and state coverage.

### `GET /api/health`

Returns service health, `market_model_ready` status, and active `llm_provider`.

---

## Contributing

Contributions are open and welcome across backend ML, NLP fine-tuning, frontend UX, and regional agricultural data coverage.

### How to Contribute

1. Fork the repository on GitHub.
2. Create a feature branch from `main`:
   ```bash
   git checkout -b feat/your-feature-name
   ```
3. Make your changes and verify locally:
   - Backend changes: run FastAPI endpoints against `/api/health`, `/api/crop-analysis`, and `/api/analyze`.
   - ML changes: ensure `backend/ml/data/` and `*.gguf` files remain excluded by `.gitignore`.
   - Frontend changes: verify `npm run build` completes without errors.
4. Commit with clear, descriptive messages and open a Pull Request against `main`.

### Areas Where Contributions Are Especially Helpful

- Expanding Hindi and regional crop aliases in `backend/ml/train_crop_price_model.py` (Tamil, Telugu, Bengali, Marathi, Punjabi, Kannada, Gujarati).
- Integrating live daily mandi feeds (e.g., Agmarknet / data.gov.in API sync).
- Adding multi-turn farmer-customer negotiation room UI flows and regional voice support.
- Expanding automated test coverage and evaluation benchmarks.

---

## License and Attribution

This project is licensed under the **MIT License** — see the [LICENSE](LICENSE) file for details.

Third-party model and dataset attributions:
- **Agmarknet Market Data:** Derived from `Devapriyaraja/mandi-india-daily-prices-2001-2026` (original source: Agmarknet, Ministry of Agriculture and Farmers Welfare, Government of India, under the Government Open Data License - India).
- **Negotiation Fine-Tuning Base Model:** `Qwen2.5-1.5B-Instruct` by Alibaba Cloud, licensed under the Apache License 2.0.
- **Negotiation Dialogue Corpus:** Derived from `StackOverflowed512/indian-farmer-negotiation-data`.
