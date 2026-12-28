"""Opt-in native operations for explicitly paired verbatim Hindsight resources."""
import asyncio
import hashlib
import json
import os
from typing import Literal
from urllib.parse import quote
from uuid import UUID

from fastapi import Depends
from pydantic import BaseModel, ConfigDict, Field

from .policy import AccessDenied


class Revision(BaseModel):
    model_config = ConfigDict(extra="forbid")
    fact: UUID
    id: UUID
    version: str = Field(pattern="^[0-9a-f]{64}$")


class Curation(BaseModel):
    model_config = ConfigDict(extra="forbid")
    action: Literal["state", "consolidate", "invalidate"]
    revisions: list[Revision] = Field(default_factory=list, max_length=100)
    step: UUID | None = None
    answer: dict | None = None


def _bindings():
    raw = os.getenv("MEMORY_CURATION_BINDINGS")
    if raw is None:
        resource, bank = os.getenv("MEMORY_CURATION_RESOURCE"), os.getenv("MEMORY_CURATION_BANK")
        return {resource: bank} if resource and bank else {}
    # A list preserves duplicate keys so that ambiguous assignments fail closed.
    try:
        pairs = json.loads(raw)
    except ValueError:
        return {}
    if not isinstance(pairs, list):
        return {}
    selected, banks = {}, set()
    for pair in pairs:
        if (not isinstance(pair, list) or len(pair) != 2 or
                not all(isinstance(x, str) and x and x == x.strip() for x in pair)):
            return {}
        resource, bank = pair
        if resource in selected or bank in banks:
            return {}
        selected[resource] = bank
        banks.add(bank)
    return selected


def enabled(resource_id, resource, provider, kind):
    return (kind == "hindsight" and provider.local_control_plane
            and provider.capabilities["write_modes"] == ["verbatim"]
            and bool(resource.bank_id) and _bindings().get(resource_id) == resource.bank_id)


async def state(provider, bank, resource_id):
    path = provider.bank(bank) + "/memories"
    page = await provider.request("GET", path + "/list?state=valid&limit=1000")
    if len(page["items"]) != page["total"]:
        raise AccessDenied(409, "Incomplete curation snapshot")
    facts, observations = [], {}
    for row in page["items"]:
        if row["state"] != "valid":
            raise AccessDenied(409, "Unexpected memory state")
        if row["fact_type"] == "observation":
            observations[row["id"]] = row["proof_count"]
            continue
        content = row["text"]
        version = hashlib.sha256(content.encode()).hexdigest()
        meta = row.get("metadata", {})
        if (meta.get("resource_id") != resource_id or meta.get("content_sha256") != version
                or not row.get("document_id")):
            raise AccessDenied(409, "Unverified verbatim source")
        facts.append(dict(id=row["document_id"], fact=row["id"], version=version, content=content,
                          consolidated=bool(row.get("consolidated_at")),
                          failed=bool(row.get("consolidation_failed_at"))))
    groups = []
    keys = list(observations)
    for i in range(0, len(keys), 100):
        ids = keys[i:i+100]
        data = await provider.request("POST", path + "/get", {"ids": ids})
        for key in ids:
            detail = data["items"][key]
            groups.append(dict(id=key, sources=detail.get("source_memory_ids") or [],
                               proofs=observations[key]))
    return {"facts": facts, "groups": groups}


async def curate(provider, bank, resource_id, request):
    if request.action == "consolidate":
        if len(json.dumps(request.answer)) > 65536:
            raise AccessDenied(422, "Oversized inference response")
        return await provider.request("POST", "/ext/consolidation/" + quote(bank, safe=""),
                                      request.model_dump(mode="json", include={"step", "answer"}))
    snapshot = await state(provider, bank, resource_id)
    if request.action == "state":
        return snapshot
    active = {r["fact"]: r for r in snapshot["facts"]}
    ids = []
    for ref in request.revisions:
        row = active.get(str(ref.fact))
        if not row or row["version"] != ref.version or row["id"] != str(ref.id):
            raise AccessDenied(409, "Source revision changed")
        ids.append(row["fact"])
    if not ids:
        raise AccessDenied(422, "An exact revision is required")
    return await provider.request("POST", provider.bank(bank) + "/memories/invalidate",
                                  {"memory_ids": ids, "reason": "Withdrawn or superseded source revision"})


def mount_curation(app, gateway, token_dependency):
    @app.post("/v2/resources/{resource_id}/curation")
    async def native(resource_id: str, value: Curation, raw_token: str = Depends(token_dependency)):
        permission = "read" if value.action == "state" else "write"
        _, resource, provider, kind = gateway.resource(raw_token, resource_id, permission)
        if not enabled(resource_id, resource, provider, kind):
            raise AccessDenied(403, "Curation unavailable")
        async with gateway.locks.setdefault(resource_id, asyncio.Lock()):
            return await gateway.backend(curate(provider, resource.bank_id, resource_id, value))
