import logging
from typing import Annotated

from fastapi import APIRouter, Depends, HTTPException, status
from sqlalchemy import delete, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.deps.auth import require_api_key
from app.db.base import get_db
from app.db.models.watchlist import Watchlist
from app.market_data.schemas import WatchlistAdd, WatchlistItem, WatchlistListResponse

logger = logging.getLogger(__name__)

watchlist_router = APIRouter(prefix="/watchlist", tags=["watchlist"])


# ---------------------------------------------------------------------------
# List all watchlist entries
# ---------------------------------------------------------------------------


@watchlist_router.get("", response_model=WatchlistListResponse)
async def list_watchlist(
    db: Annotated[AsyncSession, Depends(get_db)],
) -> WatchlistListResponse:
    """Return all symbols currently on the watchlist, ordered by most-recently added."""
    result = await db.execute(
        select(Watchlist).order_by(Watchlist.added_at.desc())
    )
    rows = result.scalars().all()
    return WatchlistListResponse(
        items=[WatchlistItem.model_validate(row) for row in rows],
        total=len(rows),
    )


# ---------------------------------------------------------------------------
# Add a symbol to the watchlist (mutation — requires API key)
# ---------------------------------------------------------------------------


@watchlist_router.post(
    "",
    response_model=WatchlistItem,
    status_code=status.HTTP_201_CREATED,
    dependencies=[Depends(require_api_key)],
)
async def add_to_watchlist(
    body: WatchlistAdd,
    db: Annotated[AsyncSession, Depends(get_db)],
) -> WatchlistItem:
    """Add a ticker symbol to the watchlist.

    Returns 409 Conflict if the symbol is already present.
    """
    sym = body.symbol.upper()

    existing = await db.execute(select(Watchlist).where(Watchlist.symbol == sym))
    if existing.scalar_one_or_none() is not None:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail=f"{sym} is already on the watchlist",
        )

    entry = Watchlist(symbol=sym, name=body.name, notes=body.notes)
    db.add(entry)
    await db.commit()
    await db.refresh(entry)

    logger.info("Watchlist: added %s", sym)
    return WatchlistItem.model_validate(entry)


# ---------------------------------------------------------------------------
# Remove a symbol from the watchlist (mutation — requires API key)
# ---------------------------------------------------------------------------


@watchlist_router.delete(
    "/{symbol}",
    status_code=status.HTTP_204_NO_CONTENT,
    dependencies=[Depends(require_api_key)],
)
async def remove_from_watchlist(
    symbol: str,
    db: Annotated[AsyncSession, Depends(get_db)],
) -> None:
    """Remove a ticker symbol from the watchlist.

    Returns 404 Not Found if the symbol is not on the watchlist.
    """
    sym = symbol.upper()

    result = await db.execute(
        delete(Watchlist).where(Watchlist.symbol == sym).returning(Watchlist.id)
    )
    deleted_id = result.scalar_one_or_none()
    if deleted_id is None:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail=f"{sym} is not on the watchlist",
        )

    await db.commit()
    logger.info("Watchlist: removed %s", sym)
