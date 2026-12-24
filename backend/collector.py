"""
物联网终端双模采集引擎（仿真模式 + RS485 真机串口模式）

- 仿真模式 (sim): 模拟 3 台挂载在 RS485 总线上的 STM32F103C8T6 监测终端，
  生成完全真实的 Modbus RTU 十六进制请求/响应帧，并支持一键注入工业常见故障
  （RS485 断线超时、CRC 校验错误、供电欠压、DS18B20 断线、BH1750 I2C 故障、WiFi 断网 Flash 缓存积压）。
- 真机模式 (serial): 通过 pyserial 连接 USB 转 RS485 模块（如 COM3），
  按 Modbus RTU 0x03/0x06 协议轮询用户桌面上的真实 STM32F103C8T6 开发板。
"""

from __future__ import annotations

import math
import random
import threading
import time
from dataclasses import dataclass, field
from datetime import datetime
from typing import Any, Dict, List, Optional

from backend.cleaner import evaluate_and_clean
from backend.modbus_protocol import (
    build_read_holding_registers,
    build_read_response,
    build_write_single_register,
    format_hex,
    parse_read_response,
)
from backend.storage import Storage

try:
    import serial  # type: ignore
    import serial.tools.list_ports  # type: ignore

    HAS_PYSERIAL = True
except ImportError:
    HAS_PYSERIAL = False


@dataclass
class DeviceNode:
    device_id: str
    name: str
    location: str
    slave_id: int
    base_temp: float
    base_lux: int
    online: bool = True
    temperature_c: Optional[float] = None
    lux: Optional[int] = None
    voltage_mv: Optional[int] = 3310
    flash_cached: int = 0
    actuator_on: bool = False
    quality_status: str = "NORMAL"
    last_seen: str = ""
    active_fault: str = "NONE"  # NONE | RS485_TIMEOUT | CRC_ERROR | UNDERVOLTAGE | DS18B20_OPEN | BH1750_ERR | WIFI_OFFLINE
    anomalies: List[Dict[str, str]] = field(default_factory=list)
    lux_history: List[int] = field(default_factory=list)


class DeviceCollector:
    def __init__(self, storage: Storage) -> None:
        self.storage = storage
        self.mode: str = "sim"  # "sim" | "serial"
        self.serial_port: str = ""
        self.baudrate: int = 9600
        self.poll_interval: float = 2.0
        self.running: bool = False
        self._thread: Optional[threading.Thread] = None
        self._lock = threading.Lock()
        self._tick = 0
        self._ser: Any = None

        self.devices: Dict[str, DeviceNode] = {
            "STM32-01": DeviceNode(
                device_id="STM32-01",
                name="1号温室终端 (STM32F103)",
                location="A区大棚东侧",
                slave_id=1,
                base_temp=24.8,
                base_lux=1850,
            ),
            "STM32-02": DeviceNode(
                device_id="STM32-02",
                name="2号墒情终端 (STM32F103)",
                location="B区露天监测点",
                slave_id=2,
                base_temp=22.3,
                base_lux=3420,
            ),
            "STM32-03": DeviceNode(
                device_id="STM32-03",
                name="3号泵房网关 (STM32+RS485)",
                location="C区灌溉控制箱",
                slave_id=3,
                base_temp=26.5,
                base_lux=620,
            ),
        }

    def list_serial_ports(self) -> List[Dict[str, str]]:
        if not HAS_PYSERIAL:
            return []
        ports = []
        for p in serial.tools.list_ports.comports():
            ports.append({"device": p.device, "description": p.description or p.device})
        return ports

    def configure(self, mode: str, serial_port: str = "", baudrate: int = 9600) -> Dict[str, Any]:
        with self._lock:
            if mode not in ("sim", "serial"):
                raise ValueError("mode 必须为 sim 或 serial")
            if mode == "serial":
                if not HAS_PYSERIAL:
                    raise RuntimeError("当前环境未安装 pyserial，请运行 pip install pyserial")
                if not serial_port:
                    raise ValueError("真机模式需要选择串口（如 COM3 或 /dev/ttyUSB0）")
                self._close_serial()
                self._ser = serial.Serial(port=serial_port, baudrate=baudrate, timeout=0.6)
                self.serial_port = serial_port
                self.baudrate = baudrate
                self.storage.resolve_device_alarms("STM32-02", [])
                self.storage.resolve_device_alarms("STM32-03", [])
            else:
                self._close_serial()
            self.mode = mode
        return self.get_status()

    def _close_serial(self) -> None:
        if self._ser is not None:
            try:
                self._ser.close()
            except Exception:
                pass
            self._ser = None

    def start(self) -> None:
        if self.running:
            return
        self.running = True
        self._thread = threading.Thread(target=self._loop, daemon=True)
        self._thread.start()

    def stop(self) -> None:
        self.running = False
        self._close_serial()

    def inject_fault(self, device_id: str, fault_type: str) -> Dict[str, Any]:
        valid = {"NONE", "RS485_TIMEOUT", "CRC_ERROR", "UNDERVOLTAGE", "DS18B20_OPEN", "BH1750_ERR", "WIFI_OFFLINE"}
        if fault_type not in valid:
            raise ValueError(f"不支持的故障类型: {fault_type}")
        with self._lock:
            if device_id not in self.devices:
                raise KeyError(f"未知设备: {device_id}")
            node = self.devices[device_id]
            node.active_fault = fault_type
            if fault_type == "NONE":
                node.flash_cached = 0
        # 立即触发一次采样让界面立刻反馈
        self.poll_once(target_device_id=device_id)
        return self.get_device_snapshot(device_id)

    def clear_all_faults(self) -> None:
        with self._lock:
            for node in self.devices.values():
                node.active_fault = "NONE"
                node.flash_cached = 0
        self.poll_once()

    def control_actuator(self, device_id: str, turn_on: bool) -> Dict[str, Any]:
        with self._lock:
            if device_id not in self.devices:
                raise KeyError(f"未知设备: {device_id}")
            node = self.devices[device_id]
            tx_frame = build_write_single_register(node.slave_id, 0x0004, 1 if turn_on else 0)
            ts = datetime.now().strftime("%Y-%m-%d %H:%M:%S")

            if self.mode == "serial" and self._ser is not None:
                t0 = time.perf_counter()
                self._ser.reset_input_buffer()
                self._ser.write(tx_frame)
                rx_frame = self._ser.read(8)
                latency_ms = round((time.perf_counter() - t0) * 1000, 1)
                ok = rx_frame == tx_frame
                if ok:
                    node.actuator_on = turn_on
                self.storage.insert_packet(
                    {
                        "timestamp": ts,
                        "device_id": node.device_id,
                        "slave_id": node.slave_id,
                        "tx_hex": format_hex(tx_frame),
                        "rx_hex": format_hex(rx_frame) if rx_frame else "(无应答)",
                        "crc_ok": ok,
                        "latency_ms": latency_ms,
                        "error_msg": "" if ok else "写寄存器(0x06)未收到有效回显",
                    }
                )
            else:
                node.actuator_on = turn_on
                self.storage.insert_packet(
                    {
                        "timestamp": ts,
                        "device_id": node.device_id,
                        "slave_id": node.slave_id,
                        "tx_hex": format_hex(tx_frame),
                        "rx_hex": format_hex(tx_frame),
                        "crc_ok": True,
                        "latency_ms": round(random.uniform(12.0, 24.0), 1),
                        "error_msg": "",
                    }
                )
        return self.get_device_snapshot(device_id)

    def _simulate_slave_response(self, node: DeviceNode) -> bytes:
        fault = node.active_fault
        if fault == "RS485_TIMEOUT":
            return b""

        wave = math.sin(self._tick / 5.0 + node.slave_id)
        temp_c = round(node.base_temp + wave * 1.4 + random.uniform(-0.2, 0.2), 1)
        lux = max(10, int(node.base_lux + wave * 180 + random.randint(-30, 30)))
        voltage_mv = 3305 + random.randint(-15, 15)
        status_word = 0x0001 if node.actuator_on else 0x0000

        if fault == "UNDERVOLTAGE":
            voltage_mv = random.randint(2820, 2960)
        elif fault == "DS18B20_OPEN":
            temp_c = -127.0
            status_word |= 0x0002
        elif fault == "BH1750_ERR":
            lux = 65535
            status_word |= 0x0004
        elif fault == "WIFI_OFFLINE":
            node.flash_cached = min(500, node.flash_cached + random.randint(4, 8))
            status_word |= 0x0008
        else:
            node.flash_cached = max(0, node.flash_cached - 2)

        raw_temp_reg = int(round(temp_c * 10)) & 0xFFFF
        regs = [raw_temp_reg, lux & 0xFFFF, voltage_mv & 0xFFFF, node.flash_cached & 0xFFFF, status_word]
        frame = build_read_response(node.slave_id, regs)

        if fault == "CRC_ERROR":
            # 人为破坏最后一个 CRC 字节，模拟现场电磁干扰/波特率漂移
            corrupted = bytearray(frame)
            corrupted[-1] ^= 0xFF
            return bytes(corrupted)
        return frame

    def poll_once(self, target_device_id: Optional[str] = None) -> None:
        with self._lock:
            self._tick += 1
            nodes = [self.devices[target_device_id]] if target_device_id else list(self.devices.values())
            if self.mode == "serial":
                # 真机模式下仅轮询 1 号从站（桌面开发板）
                nodes = [self.devices["STM32-01"]]

        for node in nodes:
            tx_frame = build_read_holding_registers(node.slave_id, 0x0000, 5)
            ts = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
            t0 = time.perf_counter()

            if self.mode == "serial" and self._ser is not None:
                try:
                    self._ser.reset_input_buffer()
                    self._ser.write(tx_frame)
                    rx_frame = self._ser.read(15)  # 1+1+1+10+2 = 15 bytes
                except Exception as exc:
                    rx_frame = b""
                    comm_override = f"SERIAL_IO_ERROR: 串口读写失败 ({exc})"
                else:
                    comm_override = None
                latency_ms = round((time.perf_counter() - t0) * 1000, 1)
            else:
                comm_override = None
                rx_frame = self._simulate_slave_response(node)
                latency_ms = round(random.uniform(14.0, 38.0), 1) if rx_frame else 600.0

            parsed, parse_err = (None, comm_override) if comm_override else parse_read_response(rx_frame, node.slave_id)
            crc_ok = parse_err is None

            self.storage.insert_packet(
                {
                    "timestamp": ts,
                    "device_id": node.device_id,
                    "slave_id": node.slave_id,
                    "tx_hex": format_hex(tx_frame),
                    "rx_hex": format_hex(rx_frame) if rx_frame else "(无应答 / Timeout)",
                    "crc_ok": crc_ok,
                    "latency_ms": latency_ms,
                    "error_msg": parse_err or "",
                }
            )

            if parsed:
                node.lux_history.append(parsed.lux)
                node.lux_history = node.lux_history[-10:]
                cleaning = evaluate_and_clean(
                    temperature_c=parsed.temperature_c,
                    lux=parsed.lux,
                    voltage_mv=parsed.voltage_mv,
                    flash_cached_count=parsed.flash_cached_count,
                    sensor_fault_flags=parsed.sensor_fault_flags,
                    recent_lux_history=node.lux_history,
                    comm_error=None,
                )
                node.online = True
                node.temperature_c = parsed.temperature_c
                node.lux = parsed.lux
                node.voltage_mv = parsed.voltage_mv
                node.flash_cached = parsed.flash_cached_count
                node.actuator_on = parsed.actuator_on
                node.quality_status = cleaning.quality_status
                node.anomalies = cleaning.anomalies
                node.last_seen = ts
            else:
                cleaning = evaluate_and_clean(
                    temperature_c=None,
                    lux=None,
                    voltage_mv=None,
                    comm_error=parse_err,
                )
                node.online = False
                node.quality_status = cleaning.quality_status
                node.anomalies = cleaning.anomalies

            anomaly_summary = "; ".join(f"[{a['code']}] {a['message']}" for a in cleaning.anomalies)
            self.storage.insert_telemetry(
                {
                    "timestamp": ts,
                    "device_id": node.device_id,
                    "device_name": node.name,
                    "slave_id": node.slave_id,
                    "raw_temp_c": parsed.temperature_c if parsed else None,
                    "cleaned_temp_c": cleaning.cleaned_temp,
                    "raw_lux": parsed.lux if parsed else None,
                    "cleaned_lux": cleaning.cleaned_lux,
                    "voltage_mv": parsed.voltage_mv if parsed else None,
                    "flash_cached": parsed.flash_cached_count if parsed else node.flash_cached,
                    "actuator_on": parsed.actuator_on if parsed else node.actuator_on,
                    "quality_status": cleaning.quality_status,
                    "anomaly_summary": anomaly_summary,
                }
            )

            active_codes = [a["code"] for a in cleaning.anomalies]
            self.storage.resolve_device_alarms(node.device_id, active_codes)
            for a in cleaning.anomalies:
                self.storage.insert_alarm(
                    {
                        "timestamp": ts,
                        "device_id": node.device_id,
                        "device_name": node.name,
                        "code": a["code"],
                        "level": a["level"],
                        "message": a["message"],
                    }
                )

    def _loop(self) -> None:
        while self.running:
            try:
                self.poll_once()
            except Exception:
                pass
            time.sleep(self.poll_interval)

    def get_device_snapshot(self, device_id: str) -> Dict[str, Any]:
        node = self.devices[device_id]
        return {
            "device_id": node.device_id,
            "name": node.name,
            "location": node.location,
            "slave_id": node.slave_id,
            "online": node.online,
            "temperature_c": node.temperature_c,
            "lux": node.lux,
            "voltage_mv": node.voltage_mv,
            "flash_cached": node.flash_cached,
            "actuator_on": node.actuator_on,
            "quality_status": node.quality_status,
            "last_seen": node.last_seen,
            "active_fault": node.active_fault,
            "anomalies": node.anomalies,
        }

    def get_all_devices(self) -> List[Dict[str, Any]]:
        if self.mode == "serial":
            return [self.get_device_snapshot("STM32-01")]
        return [self.get_device_snapshot(did) for did in self.devices]

    def get_status(self) -> Dict[str, Any]:
        return {
            "mode": self.mode,
            "running": self.running,
            "serial_port": self.serial_port,
            "baudrate": self.baudrate,
            "has_pyserial": HAS_PYSERIAL,
            "available_ports": self.list_serial_ports(),
        }
