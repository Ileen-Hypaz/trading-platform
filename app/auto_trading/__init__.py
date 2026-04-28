"""Auto-trading execution pipeline.

Exposes :class:`AutoTradingService` which orchestrates the full
signal-fetch → guardrail-check → broker-execute pipeline and the
:data:`AUTO_TRADE_SETTINGS_ID` singleton used by the API layer.
"""

from app.auto_trading.service import AutoTradingService

__all__ = ["AutoTradingService"]
