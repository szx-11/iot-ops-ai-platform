"""
FastAPI 后端服务入口：物联网终端 RS485/Modbus 巡检与 AI 排障 Agent 平台
运行方式：python3 -m uvicorn backend.app:app --host 0.0.0.0 --port 8000
"""

from __future__ import annotations

import os
from contextlib import asynccontextmanager
from typing import Optional

from fastapi import FastAPI, HTTPException
from fastapi.responses import FileResponse, PlainTextResponse
from pydantic import BaseModel

from backend.ai_diagnoser import diagnose_device, generate_incident_report, run_agent_turn
from backend.cleaner import export_inspection_csv
from backend.collector import DeviceCollector
from backend.storage import Storage

BASE_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
DB_PATH = os.path.join(BASE_DIR, "data", "iot_ops.db")
FRONTEND_INDEX = os.path.join(BASE_DIR, "frontend", "index.html")

storage = Storage(DB_PATH)
collector = DeviceCollector(storage)


@asynccontextmanager
async def lifespan(app: FastAPI):
    collector.poll_once()
    collector.start()
    yield
    collector.stop()


app = FastAPI(
    title="IoT RS485/Modbus Monitor & Troubleshooting Agent",
    description="物联网 RS485/Modbus 自动巡检、数据清洗与 AI Agent 现场排障平台",
    version="2.0.0",
    lifespan=lifespan,
)


class ModeConfigRequest(BaseModel):
    mode: str
    serial_port: str = ""
    baudrate: int = 9600


class FaultInjectRequest(BaseModel):
    device_id: str
    fault_type: str


class ControlRequest(BaseModel):
    device_id: str
    turn_on: bool


class DiagnoseRequest(BaseModel):
    device_id: str
    alarm_code: str = ""
    question: str = ""


class AgentChatRequest(BaseModel):
    device_id: str
    message: str = ""
    alarm_code: str = ""
    force_probe: bool = False


class KbDocRequest(BaseModel):
    code: str = "CUSTOM_SOP"
    title: str
    tags: str
    content: str


@app.get("/")
def serve_dashboard():
    return FileResponse(FRONTEND_INDEX)


@app.get("/api/overview")
def get_overview():
    devices = collector.get_all_devices()
    online_count = sum(1 for d in devices if d["online"])
    return {
        "collector": collector.get_status(),
        "stats": {
            **storage.get_stats(),
            "online_devices": online_count,
            "total_devices": len(devices),
        },
        "devices": devices,
        "alarms": storage.get_alarms(include_resolved=False, limit=20),
        "packets": storage.get_recent_packets(limit=25),
    }


@app.get("/api/history/{device_id}")
def get_device_history(device_id: str, limit: int = 30):
    rows = storage.get_recent_telemetry(device_id=device_id, limit=limit)
    return {"device_id": device_id, "records": list(reversed(rows))}


@app.post("/api/config")
def update_collector_config(req: ModeConfigRequest):
    try:
        status = collector.configure(mode=req.mode, serial_port=req.serial_port, baudrate=req.baudrate)
        return {"ok": True, "collector": status}
    except (ValueError, RuntimeError, Exception) as exc:
        raise HTTPException(status_code=400, detail=str(exc))


@app.post("/api/fault/inject")
def inject_fault(req: FaultInjectRequest):
    try:
        snap = collector.inject_fault(req.device_id, req.fault_type)
        return {"ok": True, "device": snap}
    except (ValueError, KeyError) as exc:
        raise HTTPException(status_code=400, detail=str(exc))


@app.post("/api/fault/clear")
def clear_faults():
    collector.clear_all_faults()
    return {"ok": True}


@app.post("/api/control")
def control_device(req: ControlRequest):
    try:
        snap = collector.control_actuator(req.device_id, req.turn_on)
        return {"ok": True, "device": snap}
    except KeyError as exc:
        raise HTTPException(status_code=404, detail=str(exc))


@app.post("/api/diagnose")
def run_ai_diagnosis(req: DiagnoseRequest):
    if req.device_id not in collector.devices:
        raise HTTPException(status_code=404, detail=f"未知设备: {req.device_id}")
    snap = collector.get_device_snapshot(req.device_id)
    pkts = [p for p in storage.get_recent_packets(limit=30) if p["device_id"] == req.device_id][:5]
    engine, result = diagnose_device(snap, pkts, alarm_code=req.alarm_code, question=req.question)
    saved = storage.save_diagnosis(req.device_id, req.alarm_code or result.get("matched_sop", ""), engine, result)
    return {"ok": True, "diagnosis": saved}


# ===== IoT 排障 Agent 多轮对话 / 知识库 / 工单导出 =====
@app.get("/api/agent/history/{device_id}")
def get_agent_history(device_id: str, limit: int = 30):
    if device_id not in collector.devices:
        raise HTTPException(status_code=404, detail=f"未知设备: {device_id}")
    return {"device_id": device_id, "messages": storage.get_chat_history(device_id, limit=limit)}


@app.post("/api/agent/chat")
def agent_chat(req: AgentChatRequest):
    if req.device_id not in collector.devices:
        raise HTTPException(status_code=404, detail=f"未知设备: {req.device_id}")
    reply = run_agent_turn(
        device_id=req.device_id,
        user_message=req.message,
        collector=collector,
        storage=storage,
        alarm_code=req.alarm_code,
        force_probe=req.force_probe,
    )
    return {"ok": True, "reply": reply, "messages": storage.get_chat_history(req.device_id, limit=30)}


@app.post("/api/agent/clear/{device_id}")
def clear_agent_chat(device_id: str):
    storage.clear_chat_history(device_id)
    return {"ok": True}


@app.get("/api/agent/report/{device_id}")
def download_incident_report(device_id: str):
    if device_id not in collector.devices:
        raise HTTPException(status_code=404, detail=f"未知设备: {device_id}")
    snap = collector.get_device_snapshot(device_id)
    pkts = [p for p in storage.get_recent_packets(limit=30) if p["device_id"] == device_id][:5]
    chat = storage.get_chat_history(device_id, limit=20)
    md = generate_incident_report(snap, pkts, chat)
    return PlainTextResponse(
        content=md,
        media_type="text/markdown; charset=utf-8",
        headers={"Content-Disposition": f'attachment; filename="incident_report_{device_id}.md"'},
    )


@app.get("/api/kb")
def list_kb():
    return {"docs": storage.list_kb_docs()}


@app.post("/api/kb")
def create_kb_doc(req: KbDocRequest):
    if not req.title.strip() or not req.content.strip():
        raise HTTPException(status_code=400, detail="标题和排查内容不能为空")
    doc = storage.add_kb_doc(req.code, req.title, req.tags, req.content)
    return {"ok": True, "doc": doc}


@app.delete("/api/kb/{doc_id}")
def remove_kb_doc(doc_id: int):
    storage.delete_kb_doc(doc_id)
    return {"ok": True}


@app.get("/api/export/csv")
def download_csv(device_id: Optional[str] = None, limit: int = 200):
    rows = storage.get_recent_telemetry(device_id=device_id, limit=limit)
    csv_text = export_inspection_csv(rows)
    return PlainTextResponse(
        content=csv_text,
        media_type="text/csv; charset=utf-8",
        headers={"Content-Disposition": 'attachment; filename="iot_inspection_report.csv"'},
    )
