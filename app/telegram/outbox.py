from __future__ import annotations

import json
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any

import httpx

from app.vault.frontmatter import atomic_write_text
from app.utils.clock import now


def load_state(path: Path) -> dict[str, Any]:
    if not path.exists():
        return {"jobs": {}, "updated_at": None}
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        if not isinstance(data, dict) or not isinstance(data.get("jobs"), dict):
            raise ValueError("invalid delivery ledger")
        return data
    except (OSError, json.JSONDecodeError) as error:
        raise ValueError("invalid delivery ledger") from error


def set_delivery(path: Path, job_id: str, state: str, *, fingerprint: str | None = None, detail: str | None = None, **fields) -> None:
    data = load_state(path)
    record_delivery(data, job_id, state, fingerprint=fingerprint, detail=detail, **fields)
    save_state(path, data)


def record_delivery(data, job_id, state, *, fingerprint=None, detail=None, **fields):
    previous = data["jobs"].get(job_id, {})
    row = {"state": state, "updated_at": now().isoformat(), **fields}
    if previous.get("fingerprint") == fingerprint and "attempts" in previous:
        row.setdefault("attempts", previous["attempts"])
    if fingerprint:
        row["fingerprint"] = fingerprint
    if detail:
        row["detail"] = detail
    data.setdefault("jobs", {})[job_id] = row
    data["updated_at"] = row["updated_at"]


def save_state(path, data):
    atomic_write_text(path, json.dumps(data, ensure_ascii=False, indent=2) + "\n")


def delivery_is_reserved(row: dict[str, Any], *, as_of: datetime | None = None) -> bool:
    if row.get("state") in {"delivered", "sending", "delivery_unknown", "rejected", "cancelled"}:
        return True
    return bool(row.get("next_retry_at") and datetime.fromisoformat(row["next_retry_at"]) > (as_of or now()))


def classify_delivery_error(error):
    if isinstance(error, (httpx.ConnectError, httpx.ConnectTimeout, httpx.PoolTimeout)):
        return "failed"
    if isinstance(error, httpx.HTTPStatusError):
        code = error.response.status_code
        if code == 429:
            return "failed"
        if 400 <= code < 500:
            return "rejected"
    return getattr(error, "delivery_state", "delivery_unknown")


def failure_receipt(error, attempts, stamp):
    state = classify_delivery_error(error)
    if state == "failed" and attempts >= 3:
        state = "rejected"
    result = {"state": state, "attempts": attempts}
    if state == "failed":
        response = getattr(error, "response", None)
        delay = getattr(error, "retry_after", 0)
        if response is not None:
            header = response.headers.get("Retry-After", "")
            if header.isdigit():
                delay = int(header)
            try:
                delay = max(delay, int(response.json().get("parameters", {}).get("retry_after", 0)))
            except (ValueError, TypeError, AttributeError):
                pass
        result["next_retry_at"] = (stamp + timedelta(seconds=max(300, delay))).isoformat()
    return result
