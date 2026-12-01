"""Audit log repository for persisting and querying compliance audit events."""

from __future__ import annotations

import json
from typing import Any

from sqlalchemy import select

from app.core.enums import AuditAction
from app.models.orm import AuditLogModel
from app.repositories.base import BaseRepository, utc_now


class AuditRepository(BaseRepository):
    """Data-access operations for AuditLogModel records."""

    def log(
        self,
        *,
        entity_type: str,
        entity_id: str,
        action: AuditAction | str,
        actor: str = "system",
        status: str = "SUCCESS",
        details: dict[str, Any] | str | None = None,
    ) -> AuditLogModel:
        """Insert and flush an audit log entry."""
        action_str = (
            action.value if isinstance(action, AuditAction) else str(action).strip().upper()
        )
        if isinstance(details, dict):
            serialized_details: str | None = json.dumps(details, default=str, sort_keys=True)
        elif details is not None:
            serialized_details = str(details)
        else:
            serialized_details = None

        entry = AuditLogModel(
            entity_type=entity_type.strip(),
            entity_id=str(entity_id).strip(),
            action=action_str,
            actor=actor.strip() or "system",
            status=status.strip().upper(),
            details=serialized_details,
            created_at=utc_now(),
        )
        self.session.add(entry)
        self.session.flush()
        self.session.refresh(entry)
        return entry

    def list_for_entity(
        self,
        entity_type: str,
        entity_id: str,
        *,
        limit: int = 100,
        offset: int = 0,
    ) -> list[AuditLogModel]:
        """Return audit log entries for a specific entity ordered newest first."""
        stmt = (
            select(AuditLogModel)
            .where(
                AuditLogModel.entity_type == entity_type.strip(),
                AuditLogModel.entity_id == str(entity_id).strip(),
            )
            .order_by(AuditLogModel.created_at.desc(), AuditLogModel.id.desc())
            .offset(max(0, offset))
            .limit(max(1, limit))
        )
        return list(self.session.scalars(stmt).all())
