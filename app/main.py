"""FastAPI 路由：拓扑装载、树查询、链路断/恢复、试帧、MAC 表与重置。

启动：
    uvicorn app.main:app --host 0.0.0.0 --port 8000
或：
    docker compose up --build
启动后自动装载内置厂区换线种子拓扑；交互式文档见 /docs。
"""
from __future__ import annotations

import os
from typing import Any

from fastapi import FastAPI, Request
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import JSONResponse

from .engine import DrillError, DrillEngine
from .schemas import FrameIn, TopologyIn

app = FastAPI(
    title="厂区换线 · 二层转发演练 API",
    description=(
        "输入根桥、链路两端端口与正整数代价、终端 MAC 接入口；"
        "按最低总代价选树（同价先比上游交换机编号、再比本地端口号）；"
        "终端互发试帧，逐跳学习源 MAC，未知目的沿树泛洪；"
        "支持链路断开/恢复与失联保护，换线后首帧可达性与 MAC 条目调和可观测。"
    ),
    version="1.0.0",
)

app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"],
    allow_credentials=False,
    allow_methods=["*"],
    allow_headers=["*"],
)

engine = DrillEngine()


@app.on_event("startup")
def _startup_load_seed() -> None:
    # 容器/本地启动即给出可演练的种子拓扑；可用 POST /api/topology 覆盖
    engine.load_seed()


@app.exception_handler(DrillError)
async def drill_error_handler(_request: Request, exc: DrillError) -> JSONResponse:
    return JSONResponse(
        status_code=exc.status,
        content={"error": {
            "code": exc.code,
            "message": exc.message,
            "details": exc.details,
        }},
    )


@app.get("/", tags=["meta"])
def root() -> dict[str, Any]:
    return {
        "service": "l2-cutover-drill",
        "version": app.version,
        "docs": "/docs",
        "health": "/health",
        "endpoints": [
            "GET  /api/topology            当前拓扑 + 生成树（根端口/树端口/阻塞端口）",
            "POST /api/topology            提交自定义拓扑并选树（清空学习表）",
            "POST /api/topology/load-seed  重新装载厂区换线种子拓扑",
            "GET  /api/mac-table           各交换机 MAC 学习表",
            "POST /api/frames              发送一帧试帧 {src_mac,dst_mac}",
            "POST /api/links/{id}/disconnect  断开链路（失联改动退回 409）",
            "POST /api/links/{id}/restore     恢复链路并重算树/调和 MAC 表",
            "POST /api/reset               重置为种子拓扑并清空学习状态",
        ],
        "demo_script": "scripts/demo_cutover.sh",
    }


@app.get("/health", tags=["meta"])
def health() -> dict[str, Any]:
    return {
        "status": "ok",
        "topology_loaded": engine._loaded,
        "root": engine.root or None,
        "links": len(engine.links),
        "terminals": len(engine.terminals),
        "frame_seq": engine.frame_seq,
    }


@app.get("/api/topology", tags=["topology"])
def get_topology() -> dict[str, Any]:
    return engine.topology_view()


@app.post("/api/topology", tags=["topology"])
def post_topology(spec: TopologyIn) -> dict[str, Any]:
    return engine.load_topology(spec)


@app.post("/api/topology/load-seed", tags=["topology"])
def load_seed() -> dict[str, Any]:
    return engine.load_seed()


@app.post("/api/reset", tags=["topology"])
def reset() -> dict[str, Any]:
    return engine.load_seed()


@app.get("/api/mac-table", tags=["learning"])
def get_mac_table() -> dict[str, Any]:
    return engine.mac_table_view()


@app.post("/api/frames", tags=["frame"])
def send_frame(body: FrameIn) -> dict[str, Any]:
    return engine.send_frame(body.src_mac, body.dst_mac, note=body.note)


@app.post("/api/links/{link_id}/disconnect", tags=["links"])
def disconnect_link(link_id: str) -> dict[str, Any]:
    return engine.disconnect_link(link_id)


@app.post("/api/links/{link_id}/restore", tags=["links"])
def restore_link(link_id: str) -> dict[str, Any]:
    return engine.restore_link(link_id)


if __name__ == "__main__":
    import uvicorn

    port = int(os.environ.get("PORT", "8000"))
    uvicorn.run("app.main:app", host="0.0.0.0", port=port, reload=False)
