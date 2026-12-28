"""HTTP extension for Hindsight 1.4.1. Run on a single API worker.

Only explicitly bound banks may request manual consolidation. The caller
answers native model requests on its paired device. No inference endpoint,
device credentials or changed defaults are installed on the shared engine.
"""
import asyncio
import hashlib
import hmac
import json
import os
from copy import copy
from types import SimpleNamespace
from uuid import UUID, uuid4

from fastapi import APIRouter, Header, HTTPException
from hindsight_api.extensions.http import HttpExtension
from hindsight_api.models import RequestContext
from pydantic import BaseModel, ConfigDict, Field


class RoleScope(BaseModel):
    """Verify the exact role key under an operator-approved namespace."""
    model_config = ConfigDict(extra="forbid")
    namespace: str = Field(min_length=1, max_length=1024)
    id: UUID

    def allows(self, bank: str) -> bool:
        approved = os.getenv("HUTIAN_CURATION_ROLE_NAMESPACES", "").split(",")
        if hashlib.sha256(self.namespace.encode()).hexdigest() not in approved:
            return False
        value = [self.namespace, {"kind": "role", "id": str(self.id)}]
        raw = json.dumps(value, ensure_ascii=False, separators=(",", ":"))
        return bank == "hw-" + hashlib.sha256(raw.encode()).hexdigest()[:40]


class Step(BaseModel):
    model_config = ConfigDict(extra="forbid")
    role_scope: RoleScope | None = None
    step: UUID | None = None
    answer: dict | None = None


class ScopedConfig:
    def __init__(self, base, bank):
        self.base = base
        self.bank = bank

    def __getattr__(self, key):
        return getattr(self.base, key)

    async def resolve_full_config(self, bank_id, *args, **kwargs):
        if bank_id != self.bank:
            raise ValueError("wrong bank")
        cfg = copy(await self.base.resolve_full_config(bank_id, *args, **kwargs))
        cfg.enable_observations = True
        cfg.consolidation_llm_parallelism = 1
        cfg.consolidation_llm_batch_size = 4
        return cfg


class BankJob:
    def __init__(self, memory, bank, key):
        self.bank = bank
        self.queue = asyncio.Queue()
        self.pending = {}
        self.task = asyncio.create_task(self.run(memory, key))

    def with_config(self, config, *, bank_id, operation, **kwargs):
        if bank_id != self.bank or operation not in {"consolidation", "consolidation_dedup"}:
            raise ValueError("wrong scope")
        return self

    async def call(self, *, messages, response_format, skip_validation=False, **kwargs):
        step = uuid4()
        future = asyncio.get_running_loop().create_future()
        self.pending[step] = future
        try:
            self.queue.put_nowait({"step": step, "messages": messages,
                                   "format": response_format.model_json_schema()})
            data = await asyncio.wait_for(future, 105)
            parsed = data if skip_validation else response_format.model_validate(data)
            return SimpleNamespace(content=parsed)
        finally:
            self.pending.pop(step, None)

    async def run(self, memory, key):
        # Only the two per-job dependencies are replaced. Native code owns
        # locking, retrieval, observation edits, history and provenance.
        try:
            engine = copy(memory)
            engine._config_resolver = ScopedConfig(memory._config_resolver, self.bank)
            engine._consolidation_llm_config = self
            async with asyncio.timeout(230):
                result = await engine.run_consolidation(
                    bank_id=self.bank, request_context=RequestContext(api_key=key))
            self.queue.put_nowait({"result": result})
        except Exception as exc:
            self.queue.put_nowait({"error": type(exc).__name__})


class BankConsolidation(HttpExtension):
    def get_router(self, memory):
        router = APIRouter()
        raw = os.getenv("HINDSIGHT_API_HTTP_BANKS")
        if raw is None:
            selected = [self.config["bank"]] if self.config.get("bank") else []
        else:
            selected = json.loads(raw)
        if (not isinstance(selected, list) or
                not all(isinstance(b, str) and b and b == b.strip() for b in selected) or
                len(set(selected)) != len(selected)):
            raise ValueError("Invalid consolidation bank list")
        banks = frozenset(selected)
        key = os.getenv("HINDSIGHT_API_TENANT_API_KEY")
        jobs: dict[str, BankJob] = {}

        @router.post("/consolidation/{bank_id}")
        async def advance(bank_id: str, body: Step, authorization: str = Header(default="")):
            if not key or not hmac.compare_digest(
                authorization.encode(), ("Bearer " + key).encode()
            ):
                raise HTTPException(403)
            if bank_id not in banks and not (body.role_scope and body.role_scope.allows(bank_id)):
                raise HTTPException(403)
            current = jobs.get(bank_id)
            if body.step is None and body.answer is None:
                if current and not current.task.done():
                    raise HTTPException(409)
                current = jobs[bank_id] = BankJob(memory, bank_id, key)
            else:
                reply = current.pending.get(body.step) if current else None
                if reply is None or reply.done() or body.answer is None:
                    raise HTTPException(409)
                reply.set_result(body.answer)
            job = current
            try:
                result = await asyncio.wait_for(job.queue.get(), 38)
            except TimeoutError:
                job.task.cancel()
                raise HTTPException(504) from None
            finally:
                if job.task.done() and jobs.get(bank_id) is job:
                    del jobs[bank_id]
            if "error" in result:
                raise HTTPException(503, result["error"])
            return result

        return router
