"""
FastAPI 后端服务入口：物联网终端 RS485/Modbus 巡检与 AI 智能故障诊断平台
运行方式：python3 -m uvicorn backend.app:app --host 0.0.0.0 --port 8000
"""

from __future__ import annotations

import os
from contextlib import asynccontextmanager
from typing import Optional

from fastapi import FastAPI, HTTPException
from fastapi.responses import FileResponse, PlainTextResponse
from pydantic import BaseModel

from backend.ai_diagnoser import diagnose_device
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
    # 启动时先采一轮初始样本，避免首屏空白
    collector.poll_once()
    collector.start()
    yield
    collector.stop()


app = FastAPI(
    title="IoT Ops & AI Fault Diagnosis Platform",
    description="物联网 RS485/Modbus 自动巡检、数据清洗与 AI 智能排障平台",
    version="1.0.0",
    lifespan=lifespan,
)


class ModeConfigRequest(BaseModel):
    mode: str  # "sim" | "serial"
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


@app.get("/api/export/csv")
def download_csv(device_id: Optional[str] = None, limit: int = 200):
    rows = storage.get_recent_telemetry(device_id=device_id, limit=limit)
    csv_text = export_inspection_csv(rows)
    return PlainTextResponse(
        content=csv_text,
        media_type="text/csv; charset=utf-8",
        headers={"Content-Disposition": 'attachment; filename="iot_inspection_report.csv"'},
    )
