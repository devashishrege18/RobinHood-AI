"""
Backward-compatible shim delegating to llm_service.
"""

from app.services.llm_service import analyze_contract, get_negotiation_advice

__all__ = ["analyze_contract", "get_negotiation_advice"]
