"""Read-only source browsing. Sources are not inferred memories."""
from __future__ import annotations
import asyncio
import base64
import json
from datetime import datetime, timezone, timedelta
from urllib.parse import urlencode
from pydantic import BaseModel, ConfigDict, Field
from .policy import AccessDenied
from .providers import HindsightProvider


class CatalogQuery(BaseModel):
    model_config = ConfigDict(extra="forbid")
    query: str = Field(default="", max_length=2000)
    cursor: str | None = Field(default=None, max_length=2000)
    limit: int = Field(default=50, ge=1, le=100)


def timestamp(value):
    if not value:
        return ""
    return datetime.fromisoformat(value.replace("Z", "+00:00")).astimezone(timezone.utc).isoformat(timespec="milliseconds").replace("+00:00", "Z")


def decode(value):
    if not value:
        return None
    try:
        row = json.loads(base64.urlsafe_b64decode(value + "=" * (-len(value) % 4)))
        if set(row) != {"at", "id"} or not isinstance(row["id"], str) or len(row["id"]) > 600 or not isinstance(row["at"], str):
            raise ValueError()
        return timestamp(row["at"]), row["id"]
    except (ValueError, TypeError, KeyError):
        raise AccessDenied(400, "Invalid source cursor") from None


def encode(at, source_id):
    return base64.urlsafe_b64encode(json.dumps({"at": at, "id": source_id}).encode()).decode().rstrip("=")


async def source_catalog(gateway, token, resource_id, value):
    _, resource, provider, _ = gateway.resource(token, resource_id, "read")
    before = decode(value.cursor)
    limited = False
    rows = []
    if isinstance(provider, HindsightProvider):
        # Use native browsing rather than the legacy, truncated sources() list.
        offset = 0
        while True:
            params = {"limit": 100, "offset": offset, "time_field": "created_at"}
            if value.query:
                params["q"] = value.query
            if before and before[0]:
                params["end_date"] = (datetime.fromisoformat(before[0].replace("Z", "+00:00")) + timedelta(milliseconds=1)).isoformat()
            raw = await gateway.backend(provider.request("GET", provider.bank(resource.bank_id) + "/documents?" + urlencode(params)))
            batch = raw.get("items", raw.get("documents", []))
            limited = limited or raw.get("total_is_estimate", False)
            for row in batch:
                key = (timestamp(row.get("created_at", "")), row.get("id", row.get("document_id", "")))
                if key[1] and (not before or key < before):
                    rows.append({"source_id": key[1], "created_at": key[0]})
            rows.sort(key=lambda r: (r["created_at"], r["source_id"]), reverse=True)
            offset += len(batch)
            if not batch or offset >= raw.get("total", offset + (len(batch) == 100)):
                break
            # Consume timestamp ties before deciding the page boundary.
            if len(rows) > value.limit and timestamp(batch[-1].get("created_at", "")) < rows[value.limit - 1]["created_at"]:
                break
        gate = asyncio.Semaphore(5)
        async def hydrate(row):
            async with gate:
                source = await gateway.backend(provider.source(resource.bank_id, row["source_id"]))
                content = source.get("content") or ""
                at = content.lower().find(value.query.lower()) if value.query else 0
                return {**row, "heading": content[:1200], "excerpt": content[max(0, at - 60):max(0, at - 60) + 360]}
        items = await asyncio.gather(*(hydrate(row) for row in rows[:value.limit]))
    else:
        # Gateway-owned originals for providers without a native source API.
        with gateway.database() as db:
            originals = db.execute("SELECT id,payload FROM sources WHERE resource=?", (resource_id,)).fetchall()
        for row in originals:
            payload = json.loads(row["payload"])
            content = payload["content"]
            key = (timestamp(payload.get("saved_at", "")), row["id"])
            if before and key >= before:
                continue
            at = content.lower().find(value.query.lower())
            if value.query and at < 0:
                continue
            rows.append({"source_id": key[1], "created_at": key[0], "heading": content[:1200], "excerpt": content[max(0, at - 60):max(0, at - 60) + 360]})
        rows.sort(key=lambda r: (r["created_at"], r["source_id"]), reverse=True)
        items = rows[:value.limit]
    return {"items": items, "next_cursor": encode(items[-1]["created_at"], items[-1]["source_id"]) if len(rows) > value.limit and items else None, "limited": limited}
