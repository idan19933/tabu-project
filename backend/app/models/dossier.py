import uuid
from datetime import datetime

from sqlalchemy import DateTime, Integer, String, func
from sqlalchemy.dialects.postgresql import JSON, UUID
from sqlalchemy.orm import Mapped, mapped_column

from app.database import Base


class Dossier(Base):
    """An address/parcel dossier: the נסח טאבו + every applicable plan (תכנית חלה)
    with per-plot rights, produced by the address→dossier pipeline."""
    __tablename__ = "dossiers"

    id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), primary_key=True, default=uuid.uuid4
    )
    project_id: Mapped[uuid.UUID | None] = mapped_column(
        UUID(as_uuid=True), index=True, nullable=True
    )
    address: Mapped[str | None] = mapped_column(String, nullable=True)
    gush: Mapped[str | None] = mapped_column(String, index=True, nullable=True)
    helka: Mapped[str | None] = mapped_column(String, index=True, nullable=True)
    tat_helka: Mapped[str | None] = mapped_column(String, nullable=True)

    status: Mapped[str] = mapped_column(String(20), default="partial")
    cost_ils: Mapped[int] = mapped_column(Integer, default=0)
    payload: Mapped[dict | None] = mapped_column(JSON, nullable=True, default=None)

    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now()
    )
