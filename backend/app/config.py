"""
Application configuration via pydantic-settings.
Reads from environment variables / .env file.
"""

from pydantic_settings import BaseSettings


class Settings(BaseSettings):
    """Application settings loaded from environment variables."""

    # LLM routing: "auto" (custom/ollama -> gemini -> market fallback),
    # "ollama", "openai_compatible", "gemini", or "local_only"
    llm_provider: str = "auto"

    # Local Ollama settings (for local desktop or tunnel inference)
    ollama_base_url: str = "http://localhost:11434"
    ollama_model: str = "robinhood-negotiator"

    # Custom / hosted OpenAI-compatible endpoint (Modal, HF Inference, vLLM, RunPod, Groq)
    custom_llm_base_url: str = ""
    custom_llm_api_key: str = ""
    custom_llm_model: str = ""
    llm_timeout_seconds: float = 120.0

    # Gemini optional fallback settings
    gemini_api_key: str = ""
    gemini_model: str = "gemini-2.5-flash"
    gemini_temperature: float = 0.7

    # Trained PriceEngine v2 + Optional Live data.gov.in Agmarknet API
    enable_market_model: bool = True
    data_gov_api_key: str = ""
    data_gov_resource_id: str = "9ef84268-d588-465a-a308-a864a43d0070"
    live_mandi_cache_ttl_seconds: int = 21600

    # Optional rolling GitHub Release asset URL for automatic startup/daily bundle sync
    # (keeps main commit history clean; leave empty to use local price_bundle.joblib only)
    price_bundle_url: str = (
        "https://github.com/devashishrege18/RobinHood-AI/releases/download/"
        "latest-price-bundle/price_bundle.joblib"
    )
    price_bundle_refresh_hours: float = 24.0

    # Seller protection & MSP floor policy:
    # - "verified_msp_or_market" (default): apply MSP as hard floor only when crop is eligible
    #   AND active procurement + FAQ quality are verified; otherwise use seller_protection_floor_ratio
    #   against mandi benchmark and show MSP strictly as a reference benchmark.
    # - "strict_msp_floor": always enforce MSP floor on eligible crops (explicit seller policy).
    # - "market_only": ignore MSP when setting negotiation floor; show MSP as reference only.
    seller_protection_policy: str = "verified_msp_or_market"
    seller_protection_floor_ratio: float = 0.96

    class Config:
        env_file = ".env"
        env_file_encoding = "utf-8"
        extra = "ignore"


settings = Settings()
