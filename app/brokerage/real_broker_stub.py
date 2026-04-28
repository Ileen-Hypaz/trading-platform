from typing import Any

from app.brokerage.base import BrokerBase


class RealBrokerStub(BrokerBase):
    """Placeholder satisfying the BrokerBase interface for a live broker integration.

    Swap this class out when a real brokerage (e.g. Alpaca) is wired up.
    Every method raises NotImplementedError so callers fail fast with a clear message
    rather than silently executing against a real account with incomplete code.
    """

    _MSG = (
        "RealBrokerStub: live brokerage integration is not yet implemented. "
        "Set BROKER_TYPE=paper to use the paper trading simulator."
    )

    async def place_order(
        self,
        symbol: str,
        qty: float,
        side: str,
        order_type: str,
    ) -> dict[str, Any]:
        raise NotImplementedError(self._MSG)

    async def get_positions(self) -> list[dict[str, Any]]:
        raise NotImplementedError(self._MSG)

    async def get_balance(self) -> dict[str, Any]:
        raise NotImplementedError(self._MSG)

    async def get_trade_history(
        self,
        page: int,
        page_size: int,
    ) -> dict[str, Any]:
        raise NotImplementedError(self._MSG)

    async def get_order_status(self, order_id: str) -> dict[str, Any]:
        raise NotImplementedError(self._MSG)
