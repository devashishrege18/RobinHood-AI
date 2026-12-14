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

    # Custom / hosted OpenAI-compatible endpoint (HF Inference, Modal, vLLM, Groq, OpenRouter)
    custom_llm_base_url: str = ""
    custom_llm_api_key: str = ""
    custom_llm_model: str = ""
    llm_timeout_seconds: float = 120.0

    # Gemini fallback / primary settings
    gemini_api_key: str = ""
    gemini_model: str = "gemini-2.5-flash"
    gemini_temperature: float = 0.7

    # Trained local Crop & Mandi Fair-Price Model
    enable_market_model: bool = True

    class Config:
        env_file = ".env"
        env_file_encoding = "utf-8"
        extra = "ignore"


settings = Settings()
