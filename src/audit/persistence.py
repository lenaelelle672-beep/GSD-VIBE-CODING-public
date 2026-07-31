"""Audit log persistence layer — interface definitions and in-memory defaults."""

from __future__ import annotations

import logging
import threading
import time
from abc import ABC, abstractmethod
from dataclasses import dataclass, field
from enum import Enum
from typing import Any, Dict, List, Optional

logger = logging.getLogger(__name__)


class AuditType(str, Enum):
    CREATE = "CREATE"
    READ = "READ"
    UPDATE = "UPDATE"
    DELETE = "DELETE"
    APPROVE = "APPROVE"
    REJECT = "REJECT"
    TRANSFER = "TRANSFER"
    LOGIN = "LOGIN"
    EXPORT = "EXPORT"


@dataclass
class AuditLogRecordDO:
    audit_id: str = ""
    trace_id: str = ""
    entity_type: str = ""
    entity_id: str = ""
    action: str = ""
    operator: str = ""
    tenant_id: str = ""
    before_snapshot: Optional[Dict[str, Any]] = None
    after_snapshot: Optional[Dict[str, Any]] = None
    metadata: Optional[Dict[str, Any]] = None
    audit_type: AuditType = AuditType.CREATE
    timestamp: float = field(default_factory=time.time)


class AuditLogPersistenceService(ABC):
    @abstractmethod
    async def persist(self, record: AuditLogRecordDO) -> None:
        ...

    @abstractmethod
    async def query(self, filters: Dict[str, Any]) -> List[AuditLogRecordDO]:
        ...


class InMemoryPersistenceService(AuditLogPersistenceService):
    def __init__(self):
        self._store: List[AuditLogRecordDO] = []
        self._lock = threading.Lock()

    async def persist(self, record: AuditLogRecordDO) -> None:
        with self._lock:
            self._store.append(record)

    async def query(self, filters: Dict[str, Any]) -> List[AuditLogRecordDO]:
        with self._lock:
            return list(self._store)


class LoggingPersistenceService(AuditLogPersistenceService):
    async def persist(self, record: AuditLogRecordDO) -> None:
        logger.info(f"[AuditPersist] {record.action} {record.entity_type}/{record.entity_id} by {record.operator}")

    async def query(self, filters: Dict[str, Any]) -> List[AuditLogRecordDO]:
        return []


class LocalFilePersistenceService(AuditLogPersistenceService):
    def __init__(self, path: str = "audit_log.jsonl"):
        self._path = path

    async def persist(self, record: AuditLogRecordDO) -> None:
        import json
        try:
            with open(self._path, "a", encoding="utf-8") as f:
                f.write(json.dumps(record.__dict__, default=str, ensure_ascii=False) + "\n")
        except Exception as e:
            logger.error(f"LocalFile persist failed: {e}")

    async def query(self, filters: Dict[str, Any]) -> List[AuditLogRecordDO]:
        return []


class DatabasePersistenceService(AuditLogPersistenceService):
    async def persist(self, record: AuditLogRecordDO) -> None:
        logger.warning("DatabasePersistenceService.persist() not configured — using logging fallback")
        await LoggingPersistenceService().persist(record)

    async def query(self, filters: Dict[str, Any]) -> List[AuditLogRecordDO]:
        return []


class MessageQueuePersistenceService(AuditLogPersistenceService):
    async def persist(self, record: AuditLogRecordDO) -> None:
        logger.debug(f"MQ persist skipped (not configured): {record.audit_id}")

    async def query(self, filters: Dict[str, Any]) -> List[AuditLogRecordDO]:
        return []


class FallbackPersistenceService(AuditLogPersistenceService):
    def __init__(self, primary: AuditLogPersistenceService, fallback: AuditLogPersistenceService):
        self._primary = primary
        self._fallback = fallback

    async def persist(self, record: AuditLogRecordDO) -> None:
        try:
            await self._primary.persist(record)
        except Exception as e:
            logger.warning(f"Primary persist failed ({e}), falling back")
            await self._fallback.persist(record)

    async def query(self, filters: Dict[str, Any]) -> List[AuditLogRecordDO]:
        try:
            return await self._primary.query(filters)
        except Exception:
            return await self._fallback.query(filters)


_current_persistence: Optional[AuditLogPersistenceService] = None


def configure_persistence(service: AuditLogPersistenceService) -> None:
    global _current_persistence
    _current_persistence = service


def get_persistence() -> Optional[AuditLogPersistenceService]:
    return _current_persistence


def reset_persistence() -> None:
    global _current_persistence
    _current_persistence = None
