"""
SQLite 轻量级持久化存储模块
记录设备历史遥测数据、原始 RS485 Modbus 报文、告警事件及 AI 排障工单。
"""

from __future__ import annotations

import json
import os
import sqlite3
import threading
from datetime import datetime
from typing import Any, Dict, List, Optional


class Storage:
    def __init__(self, db_path: str = "data/iot_ops.db") -> None:
        self.db_path = db_path
        parent = os.path.dirname(db_path)
        if parent:
            os.makedirs(parent, exist_ok=True)
        self._lock = threading.Lock()
        self._init_db()

    def _connect(self) -> sqlite3.Connection:
        conn = sqlite3.connect(self.db_path, check_same_thread=False)
        conn.row_factory = sqlite3.Row
        return conn

    def _init_db(self) -> None:
        with self._lock, self._connect() as conn:
            conn.executescript(
                """
                CREATE TABLE IF NOT EXISTS telemetry (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    timestamp TEXT NOT NULL,
                    device_id TEXT NOT NULL,
                    device_name TEXT NOT NULL,
                    slave_id INTEGER NOT NULL,
                    raw_temp_c REAL,
                    cleaned_temp_c REAL,
                    raw_lux INTEGER,
                    cleaned_lux INTEGER,
                    voltage_mv INTEGER,
                    flash_cached INTEGER DEFAULT 0,
                    actuator_on INTEGER DEFAULT 0,
                    quality_status TEXT NOT NULL,
                    anomaly_summary TEXT DEFAULT ''
                );

                CREATE TABLE IF NOT EXISTS modbus_packets (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    timestamp TEXT NOT NULL,
                    device_id TEXT NOT NULL,
                    slave_id INTEGER NOT NULL,
                    tx_hex TEXT NOT NULL,
                    rx_hex TEXT NOT NULL,
                    crc_ok INTEGER NOT NULL,
                    latency_ms REAL NOT NULL,
                    error_msg TEXT DEFAULT ''
                );

                CREATE TABLE IF NOT EXISTS alarms (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    timestamp TEXT NOT NULL,
                    device_id TEXT NOT NULL,
                    device_name TEXT NOT NULL,
                    code TEXT NOT NULL,
                    level TEXT NOT NULL,
                    message TEXT NOT NULL,
                    resolved INTEGER DEFAULT 0
                );

                CREATE TABLE IF NOT EXISTS diagnoses (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    timestamp TEXT NOT NULL,
                    device_id TEXT NOT NULL,
                    alarm_code TEXT NOT NULL,
                    engine TEXT NOT NULL,
                    summary TEXT NOT NULL,
                    result_json TEXT NOT NULL
                );
                """
            )

    def insert_telemetry(self, record: Dict[str, Any]) -> None:
        with self._lock, self._connect() as conn:
            conn.execute(
                """
                INSERT INTO telemetry (
                    timestamp, device_id, device_name, slave_id,
                    raw_temp_c, cleaned_temp_c, raw_lux, cleaned_lux,
                    voltage_mv, flash_cached, actuator_on, quality_status, anomaly_summary
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    record["timestamp"],
                    record["device_id"],
                    record["device_name"],
                    record["slave_id"],
                    record.get("raw_temp_c"),
                    record.get("cleaned_temp_c"),
                    record.get("raw_lux"),
                    record.get("cleaned_lux"),
                    record.get("voltage_mv"),
                    record.get("flash_cached", 0),
                    1 if record.get("actuator_on") else 0,
                    record["quality_status"],
                    record.get("anomaly_summary", ""),
                ),
            )

    def insert_packet(self, packet: Dict[str, Any]) -> None:
        with self._lock, self._connect() as conn:
            conn.execute(
                """
                INSERT INTO modbus_packets (
                    timestamp, device_id, slave_id, tx_hex, rx_hex, crc_ok, latency_ms, error_msg
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    packet["timestamp"],
                    packet["device_id"],
                    packet["slave_id"],
                    packet["tx_hex"],
                    packet["rx_hex"],
                    1 if packet["crc_ok"] else 0,
                    packet["latency_ms"],
                    packet.get("error_msg", ""),
                ),
            )

    def insert_alarm(self, alarm: Dict[str, Any]) -> None:
        with self._lock, self._connect() as conn:
            # 避免同一设备同一告警连续刷屏，5秒内重复不叠加，只保留最新状态
            existing = conn.execute(
                """
                SELECT id FROM alarms
                WHERE device_id = ? AND code = ? AND resolved = 0
                ORDER BY id DESC LIMIT 1
                """,
                (alarm["device_id"], alarm["code"]),
            ).fetchone()
            if existing:
                conn.execute(
                    "UPDATE alarms SET timestamp = ?, message = ? WHERE id = ?",
                    (alarm["timestamp"], alarm["message"], existing["id"]),
                )
            else:
                conn.execute(
                    """
                    INSERT INTO alarms (timestamp, device_id, device_name, code, level, message, resolved)
                    VALUES (?, ?, ?, ?, ?, ?, 0)
                    """,
                    (
                        alarm["timestamp"],
                        alarm["device_id"],
                        alarm["device_name"],
                        alarm["code"],
                        alarm["level"],
                        alarm["message"],
                    ),
                )

    def resolve_device_alarms(self, device_id: str, active_codes: List[str]) -> None:
        with self._lock, self._connect() as conn:
            if not active_codes:
                conn.execute("UPDATE alarms SET resolved = 1 WHERE device_id = ? AND resolved = 0", (device_id,))
            else:
                placeholders = ",".join("?" for _ in active_codes)
                conn.execute(
                    f"UPDATE alarms SET resolved = 1 WHERE device_id = ? AND resolved = 0 AND code NOT IN ({placeholders})",
                    [device_id, *active_codes],
                )

    def save_diagnosis(self, device_id: str, alarm_code: str, engine: str, result: Dict[str, Any]) -> Dict[str, Any]:
        ts = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
        summary = result.get("root_cause", "")
        with self._lock, self._connect() as conn:
            conn.execute(
                """
                INSERT INTO diagnoses (timestamp, device_id, alarm_code, engine, summary, result_json)
                VALUES (?, ?, ?, ?, ?, ?)
                """,
                (ts, device_id, alarm_code, engine, summary, json.dumps(result, ensure_ascii=False)),
            )
        return {"timestamp": ts, "device_id": device_id, "alarm_code": alarm_code, "engine": engine, "result": result}

    def get_recent_telemetry(self, device_id: Optional[str] = None, limit: int = 100) -> List[Dict[str, Any]]:
        with self._lock, self._connect() as conn:
            if device_id:
                rows = conn.execute(
                    "SELECT * FROM telemetry WHERE device_id = ? ORDER BY id DESC LIMIT ?",
                    (device_id, limit),
                ).fetchall()
            else:
                rows = conn.execute("SELECT * FROM telemetry ORDER BY id DESC LIMIT ?", (limit,)).fetchall()
            return [dict(r) for r in rows]

    def get_recent_packets(self, limit: int = 40) -> List[Dict[str, Any]]:
        with self._lock, self._connect() as conn:
            rows = conn.execute("SELECT * FROM modbus_packets ORDER BY id DESC LIMIT ?", (limit,)).fetchall()
            return [dict(r) for r in rows]

    def get_alarms(self, include_resolved: bool = False, limit: int = 50) -> List[Dict[str, Any]]:
        with self._lock, self._connect() as conn:
            if include_resolved:
                rows = conn.execute("SELECT * FROM alarms ORDER BY id DESC LIMIT ?", (limit,)).fetchall()
            else:
                rows = conn.execute("SELECT * FROM alarms WHERE resolved = 0 ORDER BY id DESC LIMIT ?", (limit,)).fetchall()
            return [dict(r) for r in rows]

    def get_stats(self) -> Dict[str, Any]:
        with self._lock, self._connect() as conn:
            total_pkt = conn.execute("SELECT COUNT(*) FROM modbus_packets").fetchone()[0]
            ok_pkt = conn.execute("SELECT COUNT(*) FROM modbus_packets WHERE crc_ok = 1").fetchone()[0]
            total_tel = conn.execute("SELECT COUNT(*) FROM telemetry").fetchone()[0]
            cleaned_dirty = conn.execute("SELECT COUNT(*) FROM telemetry WHERE quality_status != 'NORMAL'").fetchone()[0]
            active_alarms = conn.execute("SELECT COUNT(*) FROM alarms WHERE resolved = 0").fetchone()[0]
            return {
                "total_packets": total_pkt,
                "packet_success_rate": round((ok_pkt / total_pkt * 100.0), 1) if total_pkt else 100.0,
                "total_records": total_tel,
                "flagged_records": cleaned_dirty,
                "active_alarms": active_alarms,
            }
