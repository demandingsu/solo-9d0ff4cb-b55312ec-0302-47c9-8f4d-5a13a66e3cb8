# -*- coding: utf-8 -*-
"""夜校调课到课指引服务 —— FastAPI 入口。"""
from __future__ import annotations

import json
import logging
from datetime import date
from typing import Optional

from anyio import get_cancelled_exc_class
from contextlib import asynccontextmanager

from fastapi import FastAPI, HTTPException, Query, Request
from fastapi.responses import JSONResponse, StreamingResponse

from . import database
from .models import (
    GuidanceEntry,
    GuidanceView,
    PublishRequest,
    PublishResponse,
    ScheduleEntry,
    ValidationResult,
)
from .services import (
    ValidationError422,
    build_guidance_index,
    check_all_numbered,
    check_sessions_streaming,
    iter_ordered_sessions,
    validate_shapes,
)

logger = logging.getLogger("night_school.publish")
# uvicorn 默认 dictConfig 不配置 root logger，第三方命名 logger 没有 handler，
# 这里显式挂一个 stderr handler，保证断连/取消/写入失败等事件可见。
if not logger.handlers:
    _handler = logging.StreamHandler()
    _handler.setFormatter(
        logging.Formatter("%(levelname)s %(name)s: %(message)s")
    )
    logger.addHandler(_handler)
logger.setLevel(logging.INFO)
logger.propagate = False


@asynccontextmanager
async def lifespan(app: FastAPI):
    database.init_db()
    yield


app = FastAPI(
    title="夜校调课到课指引服务",
    description=(
        "夜校换教室或改上课日时，前台按新课表给学员发到课指引。\n\n"
        "- `POST /api/publish`：提交一整套新课表 + 指引表，核对通过才一起生效；"
        "不通过则指出一场有问题的课及命中的指引编号，生效库保持原版。"
        "加 `?format=ndjson` 时，生效后以 NDJSON 逐场下发清单（每行一条 JSON）。\n"
        "- `POST /api/validate`：只预演核对，不写库。\n"
        "- `GET /api/guidance`：前台按校区、课程、日期取指引；没开课的日期不给单。\n\n"
        "日期段均含首尾；每周上课日用 1=周一 … 7=周日表示。"
    ),
    version="1.1.0",
    lifespan=lifespan,
)


def _error(status_code: int, code: str, message: str, extra: Optional[dict] = None):
    detail = {"code": code, "message": message}
    if extra:
        detail.update(extra)
    raise HTTPException(status_code=status_code, detail=detail)


def _prepare_publish(payload: PublishRequest, streaming: bool = False):
    """发布前的完整核对：结构/取值校验 + 整表核对，均不触碰数据库。

    - streaming=False（默认 JSON）：物化场次列表以便随响应返回；
    - streaming=True（NDJSON）：流式核对，不累积场次清单，额外内存只随
      输入表规模增长，返回的 sessions 为空（清单在响应里逐场产出）。
    任一不过则抛出 422，由 FastAPI 转成与默认 JSON 一致的错误响应。
    """
    try:
        numbered = validate_shapes(payload.schedules, payload.guidance)
    except ValidationError422 as exc:
        _error(422, exc.code, exc.message)

    if streaming:
        ok, total, problem = check_sessions_streaming(
            payload.schedules, numbered
        )
        sessions: list[dict] = []
    else:
        ok, total, problem, sessions = check_all_numbered(
            payload.schedules, numbered
        )

    if not ok:
        _error(
            422,
            problem.conflict,
            problem.message,
            extra={"problem": problem.model_dump(mode="json")},
        )
    return numbered, total, sessions


def _ndjson_check_error(exc: HTTPException) -> JSONResponse:
    """核对失败同样以普通 JSON 返回 422（流尚未开始，可正常改状态码）。"""
    return JSONResponse(status_code=exc.status_code, content={"detail": exc.detail})


def _commit_or_500(payload: PublishRequest, numbered: list[GuidanceEntry]) -> int:
    """事务化整组替换；写入失败则回滚（原版保留）并返回规范 500。

    replace_active_set 自身在单个 SQLite 事务里完成删除/插入/版本更新，
    任一步抛出都会随上下文管理器回滚，已生效的一套原样保留。
    """
    try:
        return database.replace_active_set(payload.schedules, numbered)
    except Exception as exc:  # noqa: BLE001
        logger.exception("发布写入失败，已回滚，生效数据保持原版")
        _error(
            500,
            "publish_write_failed",
            f"生效数据写入失败，已回滚并保持原版：{exc.__class__.__name__}",
        )


async def _manifest_lines(
    request: Request,
    schedules: list[ScheduleEntry],
    guidance: list[GuidanceEntry],
    total: int,
    version: int,
):
    """逐场生成 NDJSON 行。

    - 数据是本次提交在请求内存里的快照，发送期间即使别人发布了新课表，
      剩余场次仍按这次提交的内容下发，不读生效库。
    - 生成器只保留课表/指引与单场游标，不累积整张清单，额外内存只随输入表增长。
    - 场次顺序与默认 JSON 的 sessions 完全一致：同走 iter_ordered_sessions
      的 (校区,课程,日期) 归并排序口径（核对已保证无重复场次）。
    """
    index = build_guidance_index(guidance)
    seq = 0
    try:
        for campus, course, day in iter_ordered_sessions(schedules):
            if await request.is_disconnected():
                logger.info(
                    "NDJSON 客户端已断开，版本 %s 已生效，停止发送剩余场次（已发 %s/%s）",
                    version,
                    seq,
                    total,
                )
                break
            seq += 1
            # 生效前已整表核对：该 (校区,课程) 组内当天恰好命中一条
            hit = next(
                item for item in index[(campus, course)]
                if item.start_date <= day <= item.end_date
            )
            row = {
                "seq": seq,
                "total": total,
                "campus": campus,
                "course": course,
                "date": day.isoformat(),
                "guidance_no": hit.no,
                "instruction": hit.instruction,
            }
            yield json.dumps(row, ensure_ascii=False) + "\n"
    except get_cancelled_exc_class():
        # 客户端断开导致任务被取消：发布已在流开始前提交，照常有效，不回滚。
        logger.info(
            "NDJSON 发送被取消（客户端断开），版本 %s 保持生效（已发 %s/%s）",
            version,
            seq,
            total,
        )
        raise
    except Exception:
        # 发送期异常只记录，不影响已生效数据；已写出的 HTTP 头无法再改状态码。
        logger.exception(
            "NDJSON 发送期间出错，版本 %s 已生效保持不变（已发 %s/%s）",
            version,
            seq,
            total,
        )
        raise


@app.post(
    "/api/validate",
    response_model=ValidationResult,
    summary="预演核对（不写库）",
)
def validate_payload(payload: PublishRequest) -> ValidationResult:
    try:
        numbered = validate_shapes(payload.schedules, payload.guidance)
    except ValidationError422 as exc:
        _error(422, exc.code, exc.message)
    ok, total, problem, sessions = check_all_numbered(
        payload.schedules, numbered
    )
    return ValidationResult(
        ok=ok, total_sessions=total, problem=problem, sessions=sessions
    )


@app.post(
    "/api/publish",
    response_model=PublishResponse,
    summary="核对并生效（校验不过保持原版；?format=ndjson 逐场流式下发清单）",
    responses={
        200: {
            "description": (
                "默认返回 JSON 发布结果；`?format=ndjson` 时返回 "
                "`application/x-ndjson`，每行一条场次："
                '{"seq","total","campus","course","date","guidance_no","instruction"}，'
                "场次总数与顺序与默认 JSON 的 sessions 一致。"
            )
        },
        422: {
            "description": "核对未通过：返回一场有问题的课及命中的指引编号，库内原版不变",
        },
    },
)
def publish(
    payload: PublishRequest,
    request: Request,
    format: str = Query(
        default="json",
        pattern="^(json|ndjson)$",
        description="json=默认整包响应；ndjson=生效后逐场流式返回清单",
    ),
):
    # 1. 结构 / 取值校验 + 整表核对：不通过直接 422，不触碰数据库，
    #    前台继续使用最近一次成功发布的课表和指引。
    try:
        numbered, total, sessions = _prepare_publish(
            payload, streaming=(format == "ndjson")
        )
    except HTTPException as exc:
        if format == "ndjson":
            return _ndjson_check_error(exc)
        raise

    if format == "ndjson":
        # 2. 先在一个事务里整组替换生效数据；写入失败回滚并返回 500，原版保留。
        #    提交成功后才开始流式下发，保证“整套生效后才发清单”。
        version = _commit_or_500(payload, numbered)
        return StreamingResponse(
            _manifest_lines(
                request, payload.schedules, numbered, total, version
            ),
            media_type="application/x-ndjson",
            headers={
                "Cache-Control": "no-store",
                "X-Active-Version": str(version),
                "X-Total-Sessions": str(total),
            },
        )

    # 2. 默认 JSON：核对通过，事务化整组替换生效数据
    _commit_or_500(payload, numbered)
    return PublishResponse(
        status="published",
        ok=True,
        total_sessions=total,
        applied=True,
        problem=None,
        sessions=sessions,
    )


@app.get(
    "/api/guidance",
    response_model=GuidanceView,
    summary="前台按校区/课程/日期取指引（没开课不给单）",
    responses={
        404: {"description": "尚无生效数据，或该日期未实际开课"},
    },
)
def get_guidance(
    campus: str = Query(..., min_length=1, description="校区"),
    course: str = Query(..., min_length=1, description="课程"),
    date: date = Query(..., alias="date", description="查询日期，含首尾语义"),
) -> GuidanceView:
    version = database.get_active_version()
    if version == 0:
        _error(
            404,
            "no_active_data",
            "尚无生效的课表与指引，请先通过 /api/publish 发布",
        )
    view = database.lookup_guidance(campus, course, date)
    if view is None:
        _error(
            404,
            "no_class",
            f"{campus} 校区 {course} 在 {date.isoformat()} 没有实际开课，不给指引单",
        )
    return view


@app.get("/health", summary="健康检查")
def health():
    return {"status": "ok", "active_version": database.get_active_version()}
