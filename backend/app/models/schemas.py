"""
Pydantic models for API request and response schemas.
"""

from typing import Any

from pydantic import BaseModel, Field


# ─── Contract Analysis (new primary flow) ───

class RiskItem(BaseModel):
    """A single identified risk in the contract."""
    title: str = Field(..., description="Short risk title")
    severity: str = Field(..., description="'high', 'medium', or 'low'")
    description: str = Field(..., description="Explanation of the risk")
    clause_ref: str = Field("", description="Reference to the clause if available")


class MarketComparison(BaseModel):
    """Market price comparison data."""
    commodity: str = Field("", description="Name of the commodity/product")
    unit: str = Field("", description="Unit of measurement")
    market_price: str = Field("", description="Average market price")
    offered_price: str = Field("", description="Price offered in the contract")
    difference: str = Field("", description="Percentage difference")


class AnalyzeRequest(BaseModel):
    """Request body for /api/analyze endpoint."""
    text: str = Field("", description="Transcribed voice text or typed input")
    file_content: str = Field("", description="Base64-encoded file content")
    file_name: str = Field("", description="Original filename")
    language: str = Field("en", description="Language code")


class AnalyzeResponse(BaseModel):
    """Full contract analysis response."""
    risk_score: int = Field(50, description="Overall risk score 0-100")
    risk_level: str = Field("medium", description="'low', 'medium', or 'high'")
    risks: list[RiskItem] = Field(default_factory=list, description="Identified risks")
    market_comparison: MarketComparison = Field(
        default_factory=MarketComparison,
        description="Market price comparison",
    )
    suggested_price: str = Field("", description="AI-suggested opening counter offer")
    improvement_pct: str | None = Field(
        None,
        description="Potential improvement percentage (null when no valid offer baseline)",
    )
    confidence: str = Field("medium", description="'low', 'medium', 'high'")
    price_reasoning: list[str] = Field(
        default_factory=list, description="Why this price is suggested"
    )
    negotiation_points: list[str] = Field(
        default_factory=list, description="Talk track / negotiation points"
    )
    negotiation_scripts: dict[str, str] = Field(
        default_factory=dict,
        description="Validated negotiation scripts in English, Hindi, and Hinglish",
    )
    price_breakdown: dict[str, Any] | None = Field(
        None,
        description="Deterministic market, MSP reference, procurement status, floor, settlement target, and counter-offer breakdown",
    )
    summary: str = Field("", description="Brief summary of the analysis")


# ─── Legacy negotiate endpoint (kept for compatibility) ───

class ChatMessage(BaseModel):
    """A single message in the conversation history."""
    role: str = Field(..., description="'user' or 'assistant'")
    content: str = Field(..., description="Message text")


class NegotiateRequest(BaseModel):
    """Request body for the /api/negotiate endpoint."""
    user_type: str = Field(...)
    product: str = Field(...)
    quantity: str = Field("")
    current_price: str = Field("")
    target_price: str = Field("")
    context: str = Field("")
    conversation_history: list[ChatMessage] = Field(default_factory=list)


class NegotiateResponse(BaseModel):
    """Structured response from the AI negotiation advisor."""
    advice: str = Field(...)
    suggested_price: str = Field("")
    negotiation_tips: list[str] = Field(default_factory=list)
    negotiation_scripts: dict[str, str] = Field(default_factory=dict)
    price_breakdown: dict[str, Any] | None = None
    market_insights: str = Field("")
    confidence: str = Field("medium")


class CropAnalysisRequest(BaseModel):
    """Structured crop price and farmer-customer bridge request."""
    commodity: str = Field(..., description="Crop or commodity name (English or Hindi)")
    state: str = Field("", description="Indian state name")
    district: str = Field("", description="Optional district name")
    offered_price: float | None = Field(None, description="Current buyer/customer offer price")
    unit: str = Field("", description="'per kg', 'per quintal', or 'per ton' (auto-detected if empty)")
    urgency: str = Field("medium", description="'low', 'medium', or 'high'")
    month: int | None = Field(None, description="Month 1-12 for seasonal pricing")
    payment_days: int | None = Field(None, description="Payment credit period in days")
    procurement_verified: bool | None = Field(None, description="Whether active government procurement center availability is verified")
    quality_faq_verified: bool | None = Field(None, description="Whether crop meets FAQ/grade and moisture norms")
    role: str = Field("seller", description="'seller' (farmer) or 'buyer' (customer)")


class CropAnalysisResponse(BaseModel):
    """Deterministic Agmarknet ML crop analysis response."""
    commodity: str
    state: str
    district: str = ""
    unit: str
    market_price: float
    p25_price: float | None = None
    p75_price: float | None = None
    msp_eligible: bool = False
    msp_price: float | None = None
    msp_reference: float | None = None
    procurement_status: str = "not_applicable"
    procurement_note: str = ""
    negotiation_floor: float | None = None
    floor_type: str = "configured_seller_policy"
    below_msp: bool = False
    bridge_price: float | None = None
    settlement_target: float | None = None
    fair_low: float
    fair_high: float
    suggested_price: float
    counter_offer: float | None = None
    offered_price: float | None = None
    difference_pct: float | None = None
    improvement_pct: float | None = None
    potential_improvement: float | None = None
    trend: str
    trend_pct: float
    urgency: str
    confidence: str = "medium"
    sample_count: int
    ml_pred_quintal: float | None = None
    modal_quintal: float
    negotiation_scripts: dict[str, str] = Field(default_factory=dict)


class HealthResponse(BaseModel):
    """Health check response."""
    status: str = "ok"
    market_model_ready: bool = False
    llm_provider: str = "auto"
