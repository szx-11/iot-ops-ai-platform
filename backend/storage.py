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

                CREATE TABLE IF NOT EXISTS kb_docs (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    code TEXT NOT NULL,
                    title TEXT NOT NULL,
                    tags TEXT NOT NULL,
                    content TEXT NOT NULL,
                    created_at TEXT NOT NULL
                );

                CREATE TABLE IF NOT EXISTS chat_messages (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    timestamp TEXT NOT NULL,
                    device_id TEXT NOT NULL,
                    role TEXT NOT NULL,
                    content TEXT NOT NULL,
                    engine TEXT DEFAULT '',
                    tool_trace_json TEXT DEFAULT '[]',
                    kb_refs_json TEXT DEFAULT '[]'
                );
                """
            )
            kb_cnt = conn.execute("SELECT COUNT(*) FROM kb_docs").fetchone()[0]
            if kb_cnt == 0:
                now_ts = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
                defaults = [
                    ("RS485_TIMEOUT", "RS485 总线通信超时 / 设备无应答排查", "RS485,超时,离线,TIMEOUT,无应答,A/B线,ORE",
                     "1.供电：核查 STM32 与 TTL转RS485 电源灯（MAX485 建议 5V 供电）；2.接线：确认 A-A、B-B 未反接，检查 PA2/PA3 未误插至 PA1；3.协议：核对 9600-8N1 与从站地址 Slave ID；4.固件：热拔插 A/B 线易触发 USART ORE 溢出标志，需清 ORE 并按帧头 0x01 对齐收帧。"),
                    ("CRC_ERROR", "Modbus RTU CRC16 校验失败排查", "CRC,校验,乱码,干扰,波特率,终端电阻",
                     "1.共地与干扰：排查电机/水泵强电干扰，改用双绞屏蔽线单端接地；2.物理层：总线两端加装 120Ω 终端匹配电阻消除信号反射；3.串口参数：确认主从双方波特率与停止位严格一致；4.方向切换：发送完成需等 TC 标志再切回接收态，避免截断最后 2 字节 CRC。"),
                    ("POWER_UNDERVOLTAGE", "终端供电欠压告警 (<3.05V) 排查", "欠压,电压,供电,电池,3.3V,LDO,POWER",
                     "1.实测 LDO 3.3V 输出与输入压差，核查太阳能电池亏电或 USB 线压降；2.排查杜邦线与接线端子接触电阻；3.查看历史电压趋势，区分持续亏电还是外设峰值电流拉低；4.为高功耗模块独立供电并并联 100uF+0.1uF 去耦电容。"),
                    ("DS18B20_DISCONNECTED", "DS18B20 单总线开路 / -127°C / 0°C 误读排查", "DS18B20,温度,-127,85,0度,单总线,PA0,上拉电阻",
                     "1.检查 PA0 接线及 4.7kΩ 外部上拉电阻；2.STM32F103 开漏输出模式下内部上拉不生效，拔掉模块后引脚浮空低电平可能误读 0°C，需在复位结束后复检总线是否拉高；3.若读到 85°C 为上电复位默认值，需保证 750ms 转换间隔；4.替换备用探头交叉验证。"),
                    ("BH1750_I2C_FAULT", "BH1750 光照模块 I2C 无应答 / 65535 溢出排查", "BH1750,光照,LUX,I2C,PB6,PB7,65535,地址",
                     "1.核查 3.3V 供电及 PB6(SCL)/PB7(SDA) 接线（注意区分 I2C1 与 I2C2）；2.确认 ADDR 引脚接地对应 7 位地址 0x23（写地址 0x46）；3.读写失败时重发 0x01 上电与 0x10 连续高分辨率命令；4.避免与其它 I2C 器件地址冲突或总线死锁。"),
                    ("FLASH_CACHE_BACKLOG", "W25Q32 NorFlash SPI 断线缓存与补传排查", "W25Q32,FLASH,SPI,PA5,PA6,PA7,PB0,缓存,补传,JEDEC",
                     "1.开机读 JEDEC ID (0x9F)，若返回 0x000000 或 0xFFFFFF（OLED 显示 FLASH:NO），重点对调 PA6(DO)/PA7(DI) 并检查 PB0(CS)；2.RS485 断线超 5 秒后每 2 秒向第 0 扇区 (0x000000) 追加 4 字节记录；3.恢复通信后观察缓存条数逐帧递减归零。"),
                    ("OLED_DISPLAY_GUIDE", "板载 7 针 SPI OLED 与 D1 指示灯排查", "OLED,黑屏,显示,PB8,PB9,PB12,PB13,PB4,LED,D1",
                     "1.按 MINI-STM32F103C8T6 原理图，J9 底座走线为 PB8(SCL)/PB9(SDI)/PB12(DC)/PB13(CS)；2.板载 D1 指示灯在 PB4（低电平点亮），需在 CubeIDE 开启 Serial Wire 释放 JTAG 引脚；3.若整机黑屏先拔掉新增外设排查 3.3V 短路。"),
                    ("MODBUS_PROTOCOL_REF", "Modbus RTU 0x03/0x06 寄存器映射规范", "Modbus,0x03,0x06,寄存器,报文,协议,Hex",
                     "Slave ID=1, 9600-8N1。读请求 01 03 00 00 00 05 85 C9 返回 15 字节：Reg[0]温度x10(int16)、Reg[1]光照Lux、Reg[2]电压mV、Reg[3]W25Q32缓存条数、Reg[4]状态字(Bit0:D1灯,Bit1:DS18B20错,Bit2:BH1750错,Bit3:离线缓存)。写指令 01 06 00 04 00 01 09 CB 点亮 D1。")
                ]
                conn.executemany(
                    "INSERT INTO kb_docs (code, title, tags, content, created_at) VALUES (?, ?, ?, ?, ?)",
                    [(c, t, g, body, now_ts) for c, t, g, body in defaults],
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

    def list_kb_docs(self) -> List[Dict[str, Any]]:
        with self._lock, self._connect() as conn:
            rows = conn.execute("SELECT * FROM kb_docs ORDER BY id DESC").fetchall()
            return [dict(r) for r in rows]

    def add_kb_doc(self, code: str, title: str, tags: str, content: str) -> Dict[str, Any]:
        ts = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
        with self._lock, self._connect() as conn:
            cur = conn.execute(
                "INSERT INTO kb_docs (code, title, tags, content, created_at) VALUES (?, ?, ?, ?, ?)",
                (code.strip().upper() or "CUSTOM_SOP", title.strip(), tags.strip(), content.strip(), ts),
            )
            doc_id = cur.lastrowid
        return {"id": doc_id, "code": code.strip().upper() or "CUSTOM_SOP", "title": title.strip(), "tags": tags.strip(), "content": content.strip(), "created_at": ts}

    def delete_kb_doc(self, doc_id: int) -> None:
        with self._lock, self._connect() as conn:
            conn.execute("DELETE FROM kb_docs WHERE id = ?", (doc_id,))

    def add_chat_message(
        self,
        device_id: str,
        role: str,
        content: str,
        engine: str = "",
        tool_trace: Optional[List[Dict[str, Any]]] = None,
        kb_refs: Optional[List[Dict[str, Any]]] = None,
    ) -> Dict[str, Any]:
        ts = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
        trace_list = tool_trace or []
        refs_list = kb_refs or []
        with self._lock, self._connect() as conn:
            cur = conn.execute(
                """
                INSERT INTO chat_messages (timestamp, device_id, role, content, engine, tool_trace_json, kb_refs_json)
                VALUES (?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    ts,
                    device_id,
                    role,
                    content,
                    engine,
                    json.dumps(trace_list, ensure_ascii=False),
                    json.dumps(refs_list, ensure_ascii=False),
                ),
            )
            msg_id = cur.lastrowid
        return {
            "id": msg_id,
            "timestamp": ts,
            "device_id": device_id,
            "role": role,
            "content": content,
            "engine": engine,
            "tool_trace": trace_list,
            "kb_refs": refs_list,
        }

    def get_chat_history(self, device_id: str, limit: int = 30) -> List[Dict[str, Any]]:
        with self._lock, self._connect() as conn:
            rows = conn.execute(
                "SELECT * FROM chat_messages WHERE device_id = ? ORDER BY id DESC LIMIT ?",
                (device_id, limit),
            ).fetchall()
        result = []
        for r in reversed(rows):
            d = dict(r)
            d["tool_trace"] = json.loads(d.pop("tool_trace_json", "[]") or "[]")
            d["kb_refs"] = json.loads(d.pop("kb_refs_json", "[]") or "[]")
            result.append(d)
        return result

    def clear_chat_history(self, device_id: str) -> None:
        with self._lock, self._connect() as conn:
            conn.execute("DELETE FROM chat_messages WHERE device_id = ?", (device_id,))
