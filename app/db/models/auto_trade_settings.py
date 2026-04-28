import uuid
from datetime import datetime

from sqlalchemy import Boolean, DateTime, func
from sqlalchemy.dialects.postgresql import UUID
from sqlalchemy.orm import Mapped, mapped_column

from app.db.base import Base

# Fixed UUID used as the singleton row identifier so seeding is idempotent.
AUTO_TRADE_SETTINGS_ID = uuid.UUID("00000000-0000-0000-0000-000000000001")


class AutoTradeSettings(Base):
    """Singleton row that persists the auto-trading enable/disable toggle.

    Only one row with id == AUTO_TRADE_SETTINGS_ID should ever exist.
    Code always queries by this well-known PK so the read is a simple point
    lookup rather than a full-table scan.
    """

    __tablename__ = "auto_trade_settings"

    id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), primary_key=True, default=uuid.uuid4
    )
    enabled: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False)
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        nullable=False,
        server_default=func.now(),
        onupdate=func.now(),
    )
