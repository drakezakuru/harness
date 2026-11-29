"""Официальные домены сервисов (решение владельца): основа для `source_kind=official` у fetch-доказательств."""

from __future__ import annotations

from datetime import datetime

from sqlalchemy import DateTime, Text, func
from sqlalchemy.orm import Mapped, mapped_column

from swarmdeck.core.models.base import Base


class OfficialDomainRow(Base):
    __tablename__ = "official_domains"

    domain: Mapped[str] = mapped_column(Text, primary_key=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())
