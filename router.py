"""OMP Studio REST router (/v1/orchestra/*)."""
from __future__ import annotations

import logging
import uuid

from fastapi import APIRouter, Body, Header, HTTPException, Query
from fastapi.concurrency import run_in_threadpool
from fastapi.responses import JSONResponse

from auth import verify_bearer
from core_types import Ctx

log = logging.getLogger("omp_studio.router")

router = APIRouter(prefix="/v1/orchestra", tags=["orchestra"])
KINDS = ("stop", "resume", "halt", "resume-halt", "enable")

_INSTANCE: list = []


def _orchestra():
    if not _INSTANCE:
        from service import Orchestra
        _INSTANCE.append(Orchestra())
    return _INSTANCE[0]


def _bearer(authorization: str) -> str:
    head, _, token = (authorization or "").strip().partition(" ")
    return token.strip() if head.lower() == "bearer" else ""


def _gate(authorization: str) -> Ctx | JSONResponse:
    token = _bearer(authorization)
    if not token:
        return JSONResponse(
            {"error": "需要 Authorization: Bearer <token>", "error_code": "missing_token"},
            status_code=401,
        )
    try:
        user_id, admin = verify_bearer(token)
    except HTTPException as e:
        if int(e.status_code) == 401:
            return JSONResponse({"error": "invalid token", "error_code": "invalid_token"}, status_code=401)
        return JSONResponse({"error": "auth failed", "error_code": "auth_failed"}, status_code=500)
    if not admin:
        return JSONResponse({"error": "编排仅限 admin 角色", "error_code": "forbidden"}, status_code=403)
    return Ctx(
        user_id=user_id,
        conv_id="omp-studio",
        persona="default",
        is_admin=True,
        trace_id=f"studio-{uuid.uuid4().hex[:12]}",
    )


async def _call(op: str, ctx: Ctx, **kw) -> JSONResponse:
    from service import OrchestraError

    impl = _orchestra()
    try:
        out = await run_in_threadpool(getattr(impl, op), ctx, **kw)
    except OrchestraError as e:
        return JSONResponse({"error": str(e), "error_code": e.error_code}, status_code=e.status)
    except Exception:
        log.exception("编排端点 %s 失败", op)
        return JSONResponse({"error": "编排服务内部错误", "error_code": "internal"}, status_code=500)
    return JSONResponse(out, status_code=200)


@router.get("/projects")
async def projects(include_hidden: bool = Query(default=False), authorization: str = Header("")):
    ctx = _gate(authorization)
    return ctx if isinstance(ctx, JSONResponse) else await _call("projects", ctx, include_hidden=include_hidden)


@router.post("/projects/remove")
async def remove_project(
    body: dict = Body(default_factory=dict),
    project: str | None = Query(default=None),
    authorization: str = Header(""),
):
    ctx = _gate(authorization)
    if isinstance(ctx, JSONResponse):
        return ctx
    proj = str(body.get("project") or project or "").strip()
    if not proj:
        return JSONResponse({"error": "project 不能为空", "error_code": "bad_input"}, status_code=400)
    return await _call("remove_project", ctx, project=proj)


@router.get("/status")
async def status(project: str | None = Query(default=None), authorization: str = Header("")):
    ctx = _gate(authorization)
    return ctx if isinstance(ctx, JSONResponse) else await _call("status", ctx, project=project)


@router.get("/backlog")
async def backlog(project: str | None = Query(default=None), authorization: str = Header("")):
    ctx = _gate(authorization)
    return ctx if isinstance(ctx, JSONResponse) else await _call("backlog", ctx, project=project)


@router.get("/audit")
async def audit(limit: int = 20, project: str | None = Query(default=None), authorization: str = Header("")):
    ctx = _gate(authorization)
    return ctx if isinstance(ctx, JSONResponse) else await _call("audit", ctx, limit=limit, project=project)


@router.get("/drafts/{name}")
async def draft(name: str, project: str | None = Query(default=None), authorization: str = Header("")):
    ctx = _gate(authorization)
    return ctx if isinstance(ctx, JSONResponse) else await _call("draft", ctx, name=name, project=project)


@router.post("/directive")
async def directive(body: dict = Body(default_factory=dict),
                    project: str | None = Query(default=None),
                    authorization: str = Header("")):
    ctx = _gate(authorization)
    if isinstance(ctx, JSONResponse):
        return ctx
    text = str(body.get("text") or body.get("message") or "").strip()
    if not text:
        return JSONResponse({"error": "text 不能为空", "error_code": "bad_input"}, status_code=400)
    proj = str(body.get("project") or project or "").strip() or None
    return await _call("directive", ctx, text=text, project=proj)


@router.post("/approve")
async def approve(body: dict = Body(default_factory=dict),
                  project: str | None = Query(default=None),
                  authorization: str = Header("")):
    ctx = _gate(authorization)
    if isinstance(ctx, JSONResponse):
        return ctx
    draft_name = str(body.get("draft") or "").strip()
    if not draft_name:
        return JSONResponse({"error": "draft 不能为空", "error_code": "bad_input"}, status_code=400)
    proj = str(body.get("project") or project or "").strip() or None
    return await _call("approve", ctx, draft=draft_name, project=proj)


@router.post("/control/{kind}")
async def control(kind: str, body: dict = Body(default_factory=dict),
                  project: str | None = Query(default=None),
                  authorization: str = Header("")):
    ctx = _gate(authorization)
    if isinstance(ctx, JSONResponse):
        return ctx
    if kind not in KINDS:
        return JSONResponse({"error": f"未知编排动作 {kind!r}", "error_code": "bad_input", "kinds": list(KINDS)},
                            status_code=400)
    proj = str(body.get("project") or project or "").strip() or None
    return await _call("control", ctx, kind=kind, project=proj)


@router.post("/factory")
async def factory(body: dict = Body(default_factory=dict), authorization: str = Header("")):
    ctx = _gate(authorization)
    if isinstance(ctx, JSONResponse):
        return ctx
    spec_path = str(body.get("spec_path") or "").strip()
    spec_text = body.get("spec_text")
    target_repo = str(body.get("target_repo") or "").strip()
    if not target_repo:
        return JSONResponse({"error": "target_repo 不能为空", "error_code": "bad_input"},
                            status_code=400)
    project_id = str(body.get("project_id") or "").strip()
    port = body.get("port")
    db_name = str(body.get("db_name") or "").strip()
    dry_run = bool(body.get("dry_run", False))
    force = bool(body.get("force", False))
    async_mode = bool(body.get("async_mode", False))
    return await _call("factory", ctx, spec_path=spec_path, target_repo=target_repo,
                       spec_text=spec_text if isinstance(spec_text, str) else "",
                       project_id=project_id, port=port, db_name=db_name,
                       dry_run=dry_run, force=force, async_mode=async_mode)


@router.get("/factory/status")
async def factory_status(job_id: str | None = Query(default=None), authorization: str = Header("")):
    ctx = _gate(authorization)
    if isinstance(ctx, JSONResponse):
        return ctx
    return await _call("factory_status", ctx, job_id=job_id)


@router.post("/register")
async def register(body: dict = Body(default_factory=dict), authorization: str = Header("")):
    ctx = _gate(authorization)
    if isinstance(ctx, JSONResponse):
        return ctx
    target_repo = str(body.get("target_repo") or "").strip()
    if not target_repo:
        return JSONResponse({"error": "target_repo 不能为空", "error_code": "bad_input"}, status_code=400)
    return await _call("register", ctx, target_repo=target_repo,
                       project_id=str(body.get("project_id") or "").strip(),
                       description=str(body.get("description") or ""),
                       evals_cmd=str(body.get("evals_cmd") or ""))


@router.post("/enqueue")
async def enqueue(body: dict = Body(default_factory=dict),
                  project: str | None = Query(default=None),
                  authorization: str = Header("")):
    ctx = _gate(authorization)
    if isinstance(ctx, JSONResponse):
        return ctx
    draft_name = str(body.get("draft") or "").strip()
    if not draft_name:
        return JSONResponse({"error": "draft 不能为空", "error_code": "bad_input"}, status_code=400)
    proj = str(body.get("project") or project or "").strip() or None
    return await _call("enqueue", ctx, draft=draft_name, project=proj)


@router.post("/run")
async def run(body: dict = Body(default_factory=dict),
              project: str | None = Query(default=None),
              authorization: str = Header("")):
    ctx = _gate(authorization)
    if isinstance(ctx, JSONResponse):
        return ctx
    proj = str(body.get("project") or project or "").strip() or None
    return await _call("run", ctx, project=proj)


@router.get("/logs")
async def logs(lines: int = 120, project: str | None = Query(default=None),
               authorization: str = Header("")):
    ctx = _gate(authorization)
    return ctx if isinstance(ctx, JSONResponse) else await _call("logs", ctx, project=project, lines=lines)
@router.get("/timers")
async def timers(project: str | None = Query(default=None), authorization: str = Header("")):
    ctx = _gate(authorization)
    return ctx if isinstance(ctx, JSONResponse) else await _call("timers", ctx, project=project)


@router.post("/timers/stop")
async def stop_timers(
    body: dict = Body(default_factory=dict),
    project: str | None = Query(default=None),
    authorization: str = Header(""),
):
    ctx = _gate(authorization)
    if isinstance(ctx, JSONResponse):
        return ctx
    proj = str(body.get("project") or project or "").strip() or None
    disable = bool(body.get("disable", True))
    stop_services = bool(body.get("stop_services", True))
    include_runner_service = bool(body.get("include_runner_service", False))
    return await _call(
        "stop_timers",
        ctx,
        project=proj,
        disable=disable,
        stop_services=stop_services,
        include_runner_service=include_runner_service,
    )


@router.post("/timers/start")
async def start_timers(
    body: dict = Body(default_factory=dict),
    project: str | None = Query(default=None),
    authorization: str = Header(""),
):
    ctx = _gate(authorization)
    if isinstance(ctx, JSONResponse):
        return ctx
    proj = str(body.get("project") or project or "").strip() or None
    return await _call("start_timers", ctx, project=proj)


@router.post("/cards/recover")
async def recover_card(
    body: dict = Body(default_factory=dict),
    authorization: str = Header(""),
):
    ctx = _gate(authorization)
    if isinstance(ctx, JSONResponse):
        return ctx
    proj = str(body.get("project") or "").strip() or None
    phase = str(body.get("phase") or "").strip()
    action = str(body.get("action") or "").strip()
    hint = str(body.get("hint") or "")
    trigger_run = bool(body.get("trigger_run", False))
    return await _call(
        "recover_card",
        ctx,
        phase=phase,
        action=action,
        hint=hint,
        project=proj,
        trigger_run=trigger_run,
    )


@router.post("/git/commit")
async def git_commit(
    body: dict = Body(default_factory=dict),
    project: str | None = Query(default=None),
    authorization: str = Header(""),
):
    ctx = _gate(authorization)
    if isinstance(ctx, JSONResponse):
        return ctx
    proj = str(body.get("project") or project or "").strip() or None
    msg = str(body.get("message") or "").strip()
    return await _call("git_commit", ctx, project=proj, message=msg)
