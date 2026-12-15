"""
API routers for negotiation, contract analysis, and Agmarknet crop pricing.
"""

import logging

from fastapi import APIRouter, HTTPException

from app.config import settings
from app.models.schemas import (
    AnalyzeRequest,
    AnalyzeResponse,
    CropAnalysisRequest,
    CropAnalysisResponse,
    HealthResponse,
    NegotiateRequest,
    NegotiateResponse,
)
from app.services.llm_service import analyze_contract, get_negotiation_advice
from app.services.market_price_service import market_price_service

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/api", tags=["negotiate"])


@router.post("/analyze", response_model=AnalyzeResponse)
async def analyze(request: AnalyzeRequest) -> AnalyzeResponse:
    """
    Analyze a contract or deal from voice input and/or uploaded document.
    Returns risk analysis, Agmarknet market comparison, and negotiation strategy.
    """
    if not request.text.strip() and not request.file_content.strip():
        raise HTTPException(
            status_code=400,
            detail="Please provide either voice input or upload a document.",
        )

    try:
        return await analyze_contract(
            text=request.text,
            file_content=request.file_content,
            file_name=request.file_name,
            language=request.language,
        )
    except Exception as e:
        logger.error("Analysis error: %s", e)
        raise HTTPException(
            status_code=500,
            detail="Failed to analyze. Please try again.",
        ) from e


@router.post("/negotiate", response_model=NegotiateResponse)
async def negotiate(request: NegotiateRequest) -> NegotiateResponse:
    """Structured negotiation endpoint bridging farmers and customers."""
    valid_types = {"farmer", "customer", "buyer", "retailer", "small_business"}
    if request.user_type not in valid_types:
        raise HTTPException(status_code=400, detail="Invalid user_type.")
    if not request.product.strip():
        raise HTTPException(status_code=400, detail="Product field is required.")

    try:
        return await get_negotiation_advice(
            user_type=request.user_type,
            product=request.product,
            quantity=request.quantity,
            current_price=request.current_price,
            target_price=request.target_price,
            context=request.context,
            conversation_history=request.conversation_history,
        )
    except Exception as e:
        logger.error("Negotiation error: %s", e)
        raise HTTPException(status_code=500, detail="Failed to get advice.") from e


@router.post("/crop-analysis", response_model=CropAnalysisResponse)
async def crop_analysis(request: CropAnalysisRequest) -> CropAnalysisResponse:
    """Direct Agmarknet ML fair-price and trend analysis endpoint (zero LLM latency)."""
    if not market_price_service.is_ready:
        raise HTTPException(status_code=503, detail="Crop price model is not loaded.")
    result = market_price_service.predict_fair_price(
        commodity=request.commodity,
        state=request.state or None,
        district=request.district or None,
        offered_price=request.offered_price,
        unit=request.unit or None,
        urgency=request.urgency,
        month=request.month,
        payment_days=request.payment_days,
        procurement_verified=request.procurement_verified,
        quality_faq_verified=request.quality_faq_verified,
        role=request.role,
    )
    if not result:
        raise HTTPException(
            status_code=404,
            detail=f"Commodity '{request.commodity}' was not found in the Agmarknet dataset.",
        )
    return CropAnalysisResponse(**result)


@router.get("/market-stats")
async def market_stats() -> dict:
    """Return trained crop price model metrics and supported commodity coverage."""
    return market_price_service.get_metadata()


@router.get("/health", response_model=HealthResponse)
async def health_check() -> HealthResponse:
    return HealthResponse(
        status="ok",
        market_model_ready=market_price_service.is_ready,
        llm_provider=settings.llm_provider,
    )
