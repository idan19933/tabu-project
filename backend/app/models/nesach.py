import uuid
from datetime import datetime

from sqlalchemy import DateTime, String, func
from sqlalchemy.dialects.postgresql import JSON, UUID
from sqlalchemy.orm import Mapped, mapped_column

from app.database import Base


class Nesach(Base):
    """A land-registry extract (נסח טאבו) ordered for a parcel.

    One row per issued נסח, keyed by גוש/חלקה/תת-חלקה so the app can serve a cached
    PDF instead of re-ordering (and re-paying) the same parcel.
    """
    __tablename__ = "nesachim"

    id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), primary_key=True, default=uuid.uuid4
    )
    project_id: Mapped[uuid.UUID | None] = mapped_column(
        UUID(as_uuid=True), index=True, nullable=True
    )
    gush: Mapped[str] = mapped_column(String, nullable=False, index=True)
    helka: Mapped[str] = mapped_column(String, nullable=False, index=True)
    tat_helka: Mapped[str | None] = mapped_column(String, nullable=True, index=True)

    status: Mapped[str] = mapped_column(String(20), nullable=False, default="issued")
    fee: Mapped[str | None] = mapped_column(String, nullable=True)
    email: Mapped[str | None] = mapped_column(String, nullable=True)

    pdf_name: Mapped[str | None] = mapped_column(String, nullable=True)
    pdf_path: Mapped[str | None] = mapped_column(String, nullable=True)  # on-disk path
    pdf_bytes: Mapped[int | None] = mapped_column(nullable=True)

    report: Mapped[dict | None] = mapped_column(JSON, nullable=True, default=None)

    issued_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now()
    )

    @property
    def slug(self) -> str:
        s = f"{self.gush}_{self.helka}"
        return s + (f"_{self.tat_helka}" if self.tat_helka else "")
