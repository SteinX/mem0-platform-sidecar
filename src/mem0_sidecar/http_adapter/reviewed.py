"""Opt-in, fixture-only pass-through. Caller credential is checked on both hops."""
from urllib.parse import urlsplit
import httpx
from fastapi import APIRouter, Depends, HTTPException, Request
from pydantic import BaseModel, ConfigDict, Field
from .dependencies import require_client_principal

class SubmitNotSent(HTTPException):
    """The connection failed before the HTTP request could be sent."""

class GrowthBudgetExceeded(HTTPException):
    def __init__(self):
        super().__init__(409, {"code": "growth_budget_exceeded", "retryable": False})

class Reference(BaseModel):
    model_config=ConfigDict(extra="forbid")
    ref:str=Field(pattern="^[a-f0-9]{64}$")

def reviewed_router(settings):
    origin=urlsplit(settings.mem0_base_url)
    if (not settings.client_auth_enabled or origin.scheme!="http" or
        origin.hostname!="127.0.0.1" or not origin.port or origin.username or origin.password
        or origin.path not in ("","/") or origin.query or origin.fragment):
        raise ValueError("reviewed fixture requires authenticated loopback Core")
    router=APIRouter()
    async def forward(op,body,request):
        key=request.headers.get("X-API-Key")
        if len(request.headers.getlist("X-API-Key"))!=1 or not key or not key.startswith("rvw1_") or request.headers.get("Authorization"):raise HTTPException(403)
        async with httpx.AsyncClient(trust_env=False,timeout=5,follow_redirects=False) as client:
            try:
                reply=await client.post(f"{origin.scheme}://{origin.netloc}/reviewed/{op}",
                    json=body.model_dump() if body is not None else {},headers={"X-API-Key":key})
            except (httpx.ConnectError, httpx.ConnectTimeout, httpx.PoolTimeout):
                if op == "submit":
                    raise SubmitNotSent(503,"Submit not delivered") from None
                raise HTTPException(503,"Reviewed service unavailable") from None
            except httpx.HTTPError:
                raise HTTPException(503,"Outcome unknown") from None
        if op == "submit" and reply.status_code == 409:
            try:
                detail = reply.json()["detail"]
            except (ValueError, TypeError, KeyError):
                detail = None
            if detail == GrowthBudgetExceeded().detail and detail["retryable"] is False:
                raise GrowthBudgetExceeded()
        if reply.status_code!=200:
            raise HTTPException(reply.status_code if reply.status_code in (401,403,404,409) else 503,"Reviewed operation unavailable")
        return reply.json()
    from sqlalchemy import update
    from mem0_sidecar.store.models import MutationIntent
    from sqlalchemy.exc import IntegrityError
    from mem0_sidecar.store.repositories import MutationIntentRepository,EventRepository
    op="reviewed.submit"
    async def dispatch(body,request,write):
        observed=await forward("receipt",body,request)
        project,app=observed["project"],observed["app"]
        scope=dict(project_id=project,app_id=app,operation=op,operation_key=body.ref)
        fresh=False
        with request.app.state.session_factory() as session:
            repo=MutationIntentRepository(session)
            intent=repo.find_by_operation_key(**scope)
            if intent is None and write and observed["state"]=="unknown":
                try:
                    from .project_scope import ensure_project
                    ensure_project(session, settings, project, default_app_id=app)
                    event=EventRepository(session).create_event(project_id=project,app_id=app,operation=op)
                    intent=repo.create(**scope,event_id=event.id,payload={})
                    intent.status="UNKNOWN"
                    session.commit()
                    fresh=True
                except IntegrityError:
                    session.rollback()
                    intent=repo.find_by_operation_key(**scope)
                    if intent is None:raise HTTPException(503,"Intent unavailable")
            if intent is not None:
                intent_id = intent.id
                if write and not fresh and observed["state"]=="unknown":
                    if intent.status == "BUDGET_REJECTED":
                        raise GrowthBudgetExceeded()
                    claim = session.execute(update(MutationIntent).where(
                        MutationIntent.id==intent_id, MutationIntent.status=="NOT_SENT"
                    ).values(status="UNKNOWN"))
                    fresh = claim.rowcount == 1
                    session.commit()
        if fresh:
            try:
                await forward("submit",body,request)
            except GrowthBudgetExceeded:
                with request.app.state.session_factory() as session:
                    event = session.scalar(update(MutationIntent).where(
                        MutationIntent.id == intent_id, MutationIntent.status == "UNKNOWN"
                    ).values(status="BUDGET_REJECTED").returning(MutationIntent.event_id))
                    if event is not None:
                        EventRepository(session).mark_failed(event, error=GrowthBudgetExceeded().detail)
                    session.commit()
                raise
            except SubmitNotSent:
                with request.app.state.session_factory() as session:
                    session.execute(update(MutationIntent).where(
                        MutationIntent.id==intent_id, MutationIntent.status=="UNKNOWN"
                    ).values(status="NOT_SENT"))
                    session.commit()
                raise
            observed=await forward("receipt",body,request)
        if observed["state"]=="committed":
            with request.app.state.session_factory() as session:
                completed = session.execute(
                    update(MutationIntent).filter_by(**scope)
                    .where(MutationIntent.status != "COMPLETED")
                    .values(status="COMPLETED")
                    .returning(MutationIntent.id, MutationIntent.event_id)
                ).one_or_none()
                if completed is not None:
                    MutationIntentRepository(session).add_targets(completed.id,[observed["record"]["id"]])
                    EventRepository(session).mark_succeeded(completed.event_id,response={"state":"committed"})
                session.commit()
        return {k:v for k,v in observed.items() if k in ("state","record")}
    @router.post("/reviewed/submit")
    async def submit(body:Reference,request:Request):return await dispatch(body,request,True)
    @router.post("/reviewed/receipt")
    async def receipt(body:Reference,request:Request):return await dispatch(body,request,False)
    @router.post("/reviewed/discover")
    async def discover(request:Request):return await forward("discover",None,request)
    return router

async def search_private_collection(request, scope, payload):
    """Dedicated, explicitly current-only search using the caller's own Core key."""
    allowed={"query","top_k","user_id","app_id","project_id","latest_only","current_only","rerank"}
    if (payload.keys()-allowed or payload.get("latest_only",True) is not True
            or payload.get("current_only",True) is not True or payload.get("rerank",False) is not False):
        raise HTTPException(422,"Unsupported reviewed search controls")
    keys=request.headers.getlist("X-API-Key")
    if len(keys)!=1 or request.headers.get("Authorization") or not payload.get("user_id"):
        raise HTTPException(403,"Scoped reader credential required")
    body={"query":payload["query"],"top_k":payload.get("top_k",5),"user_id":payload["user_id"],
          "project":scope.project_id,"app":scope.app_id}
    import asyncio
    try:
        async with asyncio.timeout(1.4), httpx.AsyncClient(trust_env=False,timeout=1.4) as client:
            res=await client.post(request.app.state.settings.mem0_base_url.rstrip("/")+"/reviewed/search",
                                  json=body,headers={"X-API-Key":keys[0]})
            if res.status_code in (401,403,422):raise HTTPException(res.status_code,"Reviewed search rejected")
            res.raise_for_status()
            rows=res.json()["results"]
            if not isinstance(rows,list) or len(rows)>body["top_k"] or not all(
                isinstance(row,dict) and set(row)=={"id","memory"} and all(isinstance(v,str) for v in row.values())
                for row in rows):
                raise ValueError
            return {"results":rows}
    except (TimeoutError,httpx.HTTPError,ValueError,KeyError,TypeError) as exc:
        raise HTTPException(503,"Reviewed search unavailable") from exc
