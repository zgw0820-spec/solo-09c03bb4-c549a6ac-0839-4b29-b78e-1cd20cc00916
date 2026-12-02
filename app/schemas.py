"""二层转发演练 —— 请求/响应数据模型（Pydantic v2）。"""
from __future__ import annotations

from typing import Optional

from pydantic import BaseModel, Field


class PortRefIn(BaseModel):
    """链路一端：某台交换机上的一个本地端口号。"""

    switch: int = Field(..., description="交换机编号（整数，tie-break 使用）")
    port: int = Field(..., ge=1, description="本地端口号（正整数）")


class SwitchIn(BaseModel):
    id: int = Field(..., description="交换机编号（正整数）")
    name: Optional[str] = Field(None, description="可选名称，便于阅读")


class LinkIn(BaseModel):
    id: str = Field(..., min_length=1, description="链路唯一标识，如 L-OLD-LINE")
    a: PortRefIn
    b: PortRefIn
    cost: int = Field(..., ge=1, description="链路代价：正整数")


class TerminalIn(BaseModel):
    mac: str = Field(..., description="终端 MAC，支持 aa:bb:.. / aa-bb-.. / aabb.ccdd.eeff / 12 位十六进制")
    name: Optional[str] = None
    switch: int = Field(..., description="终端接入的交换机编号")
    port: int = Field(..., ge=1, description="终端接入口（交换机本地端口号）")


class TopologyIn(BaseModel):
    name: Optional[str] = Field(None, description="拓扑名称")
    root: int = Field(..., description="根桥（根交换机）编号")
    switches: list[SwitchIn] = Field(default_factory=list, description="交换机清单；缺省由链路/终端引用推导")
    links: list[LinkIn] = Field(..., min_length=1, description="链路清单（两端端口 + 正整数代价）")
    terminals: list[TerminalIn] = Field(default_factory=list, description="终端 MAC 接入口清单")


class FrameIn(BaseModel):
    src_mac: str = Field(..., description="源终端 MAC")
    dst_mac: str = Field(..., description="目的终端 MAC")
    note: Optional[str] = Field(None, description="可选备注（如 cutover-first-frame）")


class LinkActionResponse(BaseModel):
    ok: bool = True
    action: str
    link_id: str
    changed: bool
