"""Native memory browsing, separate from the submitted-source archive."""
from __future__ import annotations

import asyncio
import json
from datetime import datetime, timedelta
from typing import Literal
from urllib.parse import quote, urlencode

from .catalog import CatalogQuery, decode, encode, timestamp
from .policy import AccessDenied
from .providers import HindsightProvider, FilesProvider


FactType = Literal["world", "experience", "observation"]


class EntryQuery(CatalogQuery):
    fact_type: FactType | None = None


def entry(row):
    return {
        "fact_type": row.get("fact_type"),
        "id": str(row["id"]), "text": row.get("text", ""),
        "updated_at": timestamp(row.get("updated_at")),
        "source_ids": [row["document_id"]] if row.get("document_id") else [],
    }


async def entry_catalog(gateway, token, resource_id, value):
    _, resource, provider, _ = gateway.resource(token, resource_id, "read")
    before = decode(value.cursor)
    rows = []
    if isinstance(provider, HindsightProvider):
        offset = 0
        while True:
            params = {"limit": 100, "offset": offset, "time_field": "updated_at", "state": "valid"}
            if value.fact_type:
                params["type"] = value.fact_type
            if value.query:
                params["q"] = value.query
            if before and before[0]:
                params["end_date"] = (datetime.fromisoformat(before[0].replace("Z", "+00:00")) + timedelta(milliseconds=1)).isoformat()
            raw = await gateway.backend(provider.request("GET", provider.bank(resource.bank_id) + "/memories/list?" + urlencode(params)))
            batch = raw.get("items", [])
            for row in batch:
                item = entry(row)
                if not before or (item["updated_at"], item["id"]) < before:
                    rows.append(item)
            rows.sort(key=lambda r: (r["updated_at"], r["id"]), reverse=True)
            offset += len(batch)
            if not batch or offset >= raw["total"]:
                break
            # Finish timestamp ties before returning a stable keyset boundary.
            if len(rows) > value.limit and timestamp(batch[-1].get("updated_at")) < rows[value.limit - 1]["updated_at"]:
                break
    elif value.fact_type:
        raise AccessDenied(422, "Memory type filtering is unavailable for this connection")
    elif isinstance(provider, FilesProvider):
        # These are explicitly verbatim notes, not inferred facts from the archive.
        for path in provider.folder(resource.bank_id).glob("*.json"):
            row = json.loads(path.read_text())
            item = {"id": row["source_id"], "text": row["content"], "updated_at": timestamp(row.get("saved_at")), "source_ids": [row["source_id"]]}
            if before and (item["updated_at"], item["id"]) >= before:
                continue
            if value.query.casefold() not in item["text"].casefold():
                continue
            rows.append(item)
        rows.sort(key=lambda r: (r["updated_at"], r["id"]), reverse=True)
    else:
        raise AccessDenied(422, "This connection does not support memory browsing; search and source reading remain available")
    items = rows[:value.limit]
    return {"items": items, "next_cursor": encode(items[-1]["updated_at"], items[-1]["id"]) if len(rows) > value.limit and items else None, "limited": False}


async def read_entry(gateway, token, resource_id, memory_id):
    _, resource, provider, _ = gateway.resource(token, resource_id, "read")
    if isinstance(provider, HindsightProvider):
        async def read(mid, missing=False):
            return await gateway.backend(provider.request("GET", provider.bank(resource.bank_id) + "/memories/" + quote(mid, safe=""), missing=missing))
        row = await read(memory_id)
        result = entry(row)
        # Resolve an observation's provenance on demand, inside the same authorized bank.
        gate = asyncio.Semaphore(4)
        async def source(mid):
            async with gate:
                fact = await read(mid, missing=True)
                return fact.get("document_id") if fact else None
        refs = await asyncio.gather(*(source(mid) for mid in dict.fromkeys(row.get("source_memory_ids") or [])))
        result["source_ids"] = list(dict.fromkeys(result["source_ids"] + [r for r in refs if r]))
        return result
    if isinstance(provider, FilesProvider):
        source = await gateway.backend(provider.source(resource.bank_id, memory_id))
        row = json.loads(provider.path(resource.bank_id, memory_id).read_text())
        return {"id": memory_id, "text": source["content"], "updated_at": timestamp(row.get("saved_at")), "source_ids": [memory_id]}
    raise AccessDenied(422, "This connection does not support memory detail reading")
