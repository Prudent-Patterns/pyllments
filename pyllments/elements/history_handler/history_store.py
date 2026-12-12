"""
Backend-neutral persistence contract for HistoryHandler raw ledger records.
"""

from __future__ import annotations

import json
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional, Protocol, Type
from uuid import uuid4

from pyllments.payloads import MessagePayload, StructuredPayload, ToolUsePayload
from loguru import logger

logger = logger.bind(name=__name__)

PayloadSerializer = Callable[[Any], dict]
PayloadDeserializer = Callable[[dict], Any]

_SERIALIZERS: Dict[str, PayloadSerializer] = {}
_DESERIALIZERS: Dict[str, PayloadDeserializer] = {}


def _payload_timestamp(payload: Any) -> float:
    data = getattr(getattr(payload, "model", None), "data", None)
    if isinstance(data, dict) and data.get("timestamp") is not None:
        return float(data["timestamp"])
    return float(getattr(payload.model, "timestamp", 0) or 0)


def register_payload_serializer(
    payload_type: Type,
    serializer: PayloadSerializer,
    deserializer: PayloadDeserializer,
) -> None:
    """Register serialize/deserialize helpers for a payload class name."""
    key = payload_type.__name__
    _SERIALIZERS[key] = serializer
    _DESERIALIZERS[key] = deserializer


def _serialize_message(payload: MessagePayload) -> dict:
    model = payload.model
    data = {
        "role": model.role,
        "content": model.content,
        "mode": model.mode,
        "timestamp": model.timestamp,
    }
    # Tool fields are what pairs a call with its answer on replay; a message
    # without them stays as small as before.
    if model.tool_calls:
        data["tool_calls"] = list(model.tool_calls)
    if model.tool_call_id:
        data["tool_call_id"] = model.tool_call_id
    if model.tool_name:
        data["tool_name"] = model.tool_name
    if model.tokens is not None:
        data["tokens"] = int(model.tokens)
    if model.tokens_source is not None:
        data["tokens_source"] = model.tokens_source
    if model.usage is not None:
        data["usage"] = model.usage.to_dict()
    if model.model_name is not None:
        data["model_name"] = model.model_name
    # Kept so a window rebuilt from its records sends the bytes it sent before.
    if model.reasoning:
        data["reasoning"] = model.reasoning
    if model.lifetime != "durable":
        data["lifetime"] = model.lifetime
    if model.band != "history":
        data["band"] = model.band
    if model.parts:
        data["parts"] = [dict(part) for part in model.parts]
    return data


def _deserialize_message(data: dict) -> MessagePayload:
    mode = data.get("mode", "atomic")
    kwargs: dict[str, Any] = {
        "role": data["role"],
        "content": data["content"],
        "mode": mode,
        "timestamp": data["timestamp"],
        "tool_calls": list(data.get("tool_calls") or []),
        "tool_call_id": data.get("tool_call_id"),
        "tool_name": data.get("tool_name"),
    }
    if mode == "stream":
        # A serialized history message has already finished streaming.
        kwargs["streamed"] = True
        kwargs["ready"] = True
    if data.get("tokens") is not None:
        kwargs["tokens"] = int(data["tokens"])
    if data.get("tokens_source") is not None:
        kwargs["tokens_source"] = data["tokens_source"]
    if data.get("usage") is not None:
        kwargs["usage"] = data["usage"]
    if data.get("model_name") is not None:
        kwargs["model_name"] = data["model_name"]
    for key in ("reasoning", "lifetime", "band", "parts"):
        if data.get(key) is not None:
            kwargs[key] = data[key]
    return MessagePayload(**kwargs)


def _serialize_tool_use(payload: ToolUsePayload) -> dict:
    data: dict[str, Any] = {
        "flow_id": payload.model.flow_id,
        "flow_version": payload.model.flow_version,
        "executor_element_name": payload.model.executor_element_name,
        "status": payload.model.status,
        "tool_calls": payload.model.tool_calls,
        "metadata": payload.model.metadata,
        "timestamp": payload.model.timestamp,
        "updated_at": payload.model.updated_at,
    }
    if payload.model.tokens is not None:
        data["tokens"] = int(payload.model.tokens)
    if payload.model.tokens_source is not None:
        data["tokens_source"] = payload.model.tokens_source
    if payload.model.usage is not None:
        usage = payload.model.usage
        data["usage"] = usage.to_dict() if hasattr(usage, "to_dict") else usage
    return data


def _deserialize_tool_use(data: dict) -> ToolUsePayload:
    from pyllments.payloads.message.usage import Usage

    kwargs: dict[str, Any] = {
        "flow_id": data.get("flow_id"),
        "flow_version": data.get("flow_version"),
        "executor_element_name": data.get("executor_element_name"),
        "status": data.get("status", "pending"),
        "tool_calls": data.get("tool_calls", []),
        "metadata": data.get("metadata", {}),
        "timestamp": data.get("timestamp"),
        "updated_at": data.get("updated_at"),
    }
    if data.get("tokens") is not None:
        kwargs["tokens"] = int(data["tokens"])
    if data.get("tokens_source") is not None:
        kwargs["tokens_source"] = data["tokens_source"]
    if data.get("usage") is not None:
        raw_usage = data["usage"]
        kwargs["usage"] = (
            raw_usage if isinstance(raw_usage, Usage) else Usage.from_dict(raw_usage)
        )
    return ToolUsePayload(**kwargs)


register_payload_serializer(MessagePayload, _serialize_message, _deserialize_message)
register_payload_serializer(
    ToolUsePayload,
    _serialize_tool_use,
    _deserialize_tool_use,
)


def _serialize_structured(payload: StructuredPayload) -> dict:
    data: dict[str, Any] = {"data": payload.model.data}
    if payload.model.tokens is not None:
        data["tokens"] = int(payload.model.tokens)
    if payload.model.tokens_source is not None:
        data["tokens_source"] = payload.model.tokens_source
    return data


def _deserialize_structured(data: dict) -> StructuredPayload:
    kwargs: dict[str, Any] = {"data": data.get("data", data)}
    if isinstance(data, dict):
        if data.get("tokens") is not None:
            kwargs["tokens"] = int(data["tokens"])
        if data.get("tokens_source") is not None:
            kwargs["tokens_source"] = data["tokens_source"]
    return StructuredPayload(**kwargs)


register_payload_serializer(
    StructuredPayload,
    _serialize_structured,
    _deserialize_structured,
)


def payload_to_record(
    entry_id: str,
    payload: Any,
    raw_token_count: int,
    summarized: bool = False,
    metadata: Optional[dict[str, Any]] = None,
) -> Optional["HistoryRecord"]:
    """Build a HistoryRecord from a payload, or None if unsupported."""
    payload_type = type(payload).__name__
    serializer = _SERIALIZERS.get(payload_type)
    if serializer is None:
        logger.warning("No serializer for payload type %s; skipping persistence.", payload_type)
        return None
    ts = _payload_timestamp(payload)
    merged_meta = dict(metadata or {})
    run_id = getattr(payload, "run_id", None)
    if run_id and "run_id" not in merged_meta:
        merged_meta["run_id"] = str(run_id)
    step = getattr(payload, "step", None)
    if step is not None and "step" not in merged_meta:
        merged_meta["step"] = int(step)
    return HistoryRecord(
        entry_id=entry_id,
        timestamp=ts,
        payload_type=payload_type,
        payload_data=serializer(payload),
        raw_token_count=raw_token_count,
        summarized=summarized,
        metadata=merged_meta,
    )


def record_to_payload(record: HistoryRecord) -> Optional[Any]:
    """Reconstruct a payload from a HistoryRecord."""
    deserializer = _DESERIALIZERS.get(record.payload_type)
    if deserializer is None:
        logger.warning("No deserializer for payload type %s", record.payload_type)
        return None
    payload = deserializer(record.payload_data)
    if payload is not None and isinstance(record.metadata, dict):
        if "run_id" in record.metadata:
            payload.run_id = record.metadata["run_id"]
        if "step" in record.metadata:
            payload.step = record.metadata["step"]
    return payload


def payload_to_dict(
    payload: Any,
    *,
    entry_id: Optional[str] = None,
    raw_token_count: Optional[int] = None,
    summarized: bool = False,
    metadata: Optional[dict[str, Any]] = None,
) -> dict[str, Any]:
    """Serialize a finished payload into the one canonical record dict (G12/2b)."""
    from pyllments.elements.history_handler.history_projection import payload_token_count

    tokens = raw_token_count
    if tokens is None:
        stored = getattr(getattr(payload, "model", None), "tokens", None)
        tokens = int(stored) if isinstance(stored, int) and stored > 0 else payload_token_count(payload)
    record = payload_to_record(
        entry_id or new_entry_id(),
        payload,
        int(tokens),
        summarized=summarized,
        metadata=metadata,
    )
    if record is None:
        raise ValueError(f"No record serializer registered for {type(payload).__name__}")
    return {
        "entry_id": record.entry_id,
        "timestamp": record.timestamp,
        "payload_type": record.payload_type,
        "payload_data": record.payload_data,
        "raw_token_count": record.raw_token_count,
        "summarized": record.summarized,
        "metadata": dict(record.metadata or {}),
    }


def dict_to_payload(raw: dict[str, Any] | "HistoryRecord") -> Any:
    """Reconstruct a payload from the canonical record dict or HistoryRecord (G12/2b)."""
    if isinstance(raw, HistoryRecord):
        record = raw
    elif isinstance(raw, dict):
        record = HistoryRecord(
            entry_id=str(raw.get("entry_id") or new_entry_id()),
            timestamp=float(raw.get("timestamp") or 0.0),
            payload_type=str(raw.get("payload_type") or ""),
            payload_data=dict(raw.get("payload_data") or {}),
            raw_token_count=int(raw.get("raw_token_count") or 0),
            summarized=bool(raw.get("summarized", False)),
            metadata=dict(raw.get("metadata") or {}),
        )
    else:
        raise TypeError(f"Unsupported record type: {type(raw).__name__}")
    payload = record_to_payload(record)
    if payload is None:
        raise ValueError(f"Unsupported payload_type in record: {record.payload_type!r}")
    return payload


def new_entry_id() -> str:
    return str(uuid4())


@dataclass
class HistoryRecord:
    """Serialized raw ledger row; projection is never stored."""

    entry_id: str
    timestamp: float
    payload_type: str
    payload_data: dict
    raw_token_count: int
    summarized: bool = False
    metadata: dict = field(default_factory=dict)


class HistoryStore(Protocol):
    """Thin persistence contract for raw history records."""

    async def load_records(self) -> List[HistoryRecord]: ...

    async def append_records(self, records: List[HistoryRecord]) -> None: ...

    async def delete_records(self, entry_ids: List[str]) -> None: ...

    async def mark_summarized(self, entry_ids: List[str]) -> None: ...


class SQLiteHistoryStore:
    """Local SQLite implementation of HistoryStore."""

    TABLE_NAME = "history_records"

    def __init__(self, db_path: Optional[str] = None, name: str = "HistoryHandlerModel"):
        path = Path(db_path) if db_path else Path(f"{name}.db")
        if path.suffix != ".db":
            path = path / f"{name}.db"
        self.db_path = str(path)
        # Imported here: the light edition ships without sqlite-utils.
        from sqlite_utils import Database

        self.db = Database(self.db_path)
        self.table = self.db[self.TABLE_NAME]
        self._ensure_schema()

    def _ensure_schema(self) -> None:
        if self.table.exists():
            return
        self.table.create(
            {
                "entry_id": str,
                "timestamp": float,
                "payload_type": str,
                "payload_data": str,
                "raw_token_count": int,
                "summarized": int,
                "metadata": str,
            },
            pk="entry_id",
        )

    async def load_records(self) -> List[HistoryRecord]:
        rows = self.table.rows_where(order_by="timestamp")
        records: List[HistoryRecord] = []
        for row in rows:
            try:
                records.append(
                    HistoryRecord(
                        entry_id=row["entry_id"],
                        timestamp=float(row["timestamp"]),
                        payload_type=row["payload_type"],
                        payload_data=json.loads(row["payload_data"]),
                        raw_token_count=int(row["raw_token_count"]),
                        summarized=bool(row["summarized"]),
                        metadata=json.loads(row.get("metadata") or "{}"),
                    )
                )
            except Exception as exc:
                logger.warning("Failed to load history record %s: %s", row.get("entry_id"), exc)
        return records

    async def append_records(self, records: List[HistoryRecord]) -> None:
        if not records:
            return
        rows = [
            {
                "entry_id": r.entry_id,
                "timestamp": r.timestamp,
                "payload_type": r.payload_type,
                "payload_data": json.dumps(r.payload_data),
                "raw_token_count": r.raw_token_count,
                "summarized": int(r.summarized),
                "metadata": json.dumps(r.metadata),
            }
            for r in records
        ]
        with self.db.conn:
            self.table.insert_all(rows)

    async def delete_records(self, entry_ids: List[str]) -> None:
        if not entry_ids:
            return
        with self.db.conn:
            self.table.delete_where(
                "entry_id IN (" + ",".join("?" * len(entry_ids)) + ")",
                entry_ids,
            )

    async def mark_summarized(self, entry_ids: List[str]) -> None:
        if not entry_ids:
            return
        with self.db.conn:
            for entry_id in entry_ids:
                self.table.update(entry_id, {"summarized": 1})
