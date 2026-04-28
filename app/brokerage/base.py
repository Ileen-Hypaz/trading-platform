from abc import ABC, abstractmethod
from typing import Any


class BrokerBase(ABC):
    @abstractmethod
    async def place_order(
        self,
        symbol: str,
        qty: float,
        side: str,
        order_type: str,
    ) -> dict[str, Any]:
        ...

    @abstractmethod
    async def get_positions(self) -> list[dict[str, Any]]:
        ...

    @abstractmethod
    async def get_balance(self) -> dict[str, Any]:
        ...

    @abstractmethod
    async def get_trade_history(
        self,
        page: int,
        page_size: int,
    ) -> dict[str, Any]:
        ...

    @abstractmethod
    async def get_order_status(self, order_id: str) -> dict[str, Any]:
        ...
