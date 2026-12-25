"""
Modbus RTU 协议编解码与 CRC-16 校验实现。

寄存器映射（与 firmware_stm32/main.c 保持一致）：
- 0x03 读保持寄存器（起始 0x0000，共 5 个寄存器）：
  - Reg[0]: DS18B20 温度（int16，单位 0.1°C，-1270 表示开路故障）
  - Reg[1]: BH1750 光照（uint16，单位 Lux，65535 表示 I2C 异常）
  - Reg[2]: 供电电压（uint16，单位 mV）
  - Reg[3]: 本地缓存待补传条数（uint16）
  - Reg[4]: 状态字（Bit0: D1 指示灯；Bit1: DS18B20 异常；Bit2: BH1750 异常；Bit3: WiFi 离线）
- 0x06 写单个保持寄存器：
  - Reg[4]: 远程控制板载指示灯/执行机构（0x0001 开启，0x0000 关闭）
"""

from __future__ import annotations

import struct
from dataclasses import dataclass
from typing import List, Optional, Tuple


def calc_crc16_modbus(data: bytes) -> int:
    """计算标准 Modbus RTU CRC-16 校验码（多项式 0xA001，初值 0xFFFF）。"""
    crc = 0xFFFF
    for byte in data:
        crc ^= byte
        for _ in range(8):
            if crc & 0x0001:
                crc = (crc >> 1) ^ 0xA001
            else:
                crc >>= 1
    return crc & 0xFFFF


def append_crc16(payload: bytes) -> bytes:
    """在报文末尾附加小端序（低字节在前，高字节在后）CRC16。"""
    crc = calc_crc16_modbus(payload)
    return payload + struct.pack("<H", crc)


def verify_crc16(frame: bytes) -> bool:
    """校验完整 Modbus RTU 报文的 CRC16 是否正确。"""
    if len(frame) < 4:
        return False
    expected = calc_crc16_modbus(frame[:-2])
    received = struct.unpack("<H", frame[-2:])[0]
    return expected == received


def format_hex(data: bytes) -> str:
    """格式化字节流为工业串口调试工具风格的大写十六进制字符串。"""
    return " ".join(f"{b:02X}" for b in data)


def build_read_holding_registers(slave_id: int, start_addr: int = 0x0000, count: int = 5) -> bytes:
    """构造 0x03 读保持寄存器请求帧。"""
    payload = struct.pack(">BBHH", slave_id, 0x03, start_addr, count)
    return append_crc16(payload)


def build_write_single_register(slave_id: int, reg_addr: int, value: int) -> bytes:
    """构造 0x06 写单个寄存器请求帧。"""
    payload = struct.pack(">BBHH", slave_id, 0x06, reg_addr, value & 0xFFFF)
    return append_crc16(payload)


def build_read_response(slave_id: int, registers: List[int]) -> bytes:
    """构造从站 0x03 响应帧（用于仿真终端及单元测试）。"""
    byte_count = len(registers) * 2
    header = struct.pack(">BBB", slave_id, 0x03, byte_count)
    body = b"".join(struct.pack(">H", r & 0xFFFF) for r in registers)
    return append_crc16(header + body)


@dataclass
class ParsedTelemetry:
    slave_id: int
    temperature_c: float
    lux: int
    voltage_mv: int
    flash_cached_count: int
    status_word: int
    actuator_on: bool
    sensor_fault_flags: List[str]


def parse_read_response(frame: bytes, expected_slave_id: Optional[int] = None) -> Tuple[Optional[ParsedTelemetry], Optional[str]]:
    """
    解析 0x03 响应帧。
    返回 (ParsedTelemetry, None) 或 (None, 错误原因)。
    """
    if not frame:
        return None, "RS485_TIMEOUT: 串口无应答（超时未收到从站帧）"
    if len(frame) < 5:
        return None, f"FRAME_TOO_SHORT: 报文长度异常（仅 {len(frame)} 字节）"
    if not verify_crc16(frame):
        return None, "CRC_ERROR: CRC16 校验失败（疑似线路干扰、波特率不匹配或 RS485 A/B 线接触不良）"

    slave_id = frame[0]
    func_code = frame[1]

    if expected_slave_id is not None and slave_id != expected_slave_id:
        return None, f"SLAVE_MISMATCH: 从站地址不匹配（期望 {expected_slave_id}，实际 {slave_id}）"

    if func_code & 0x80:
        exc_code = frame[2] if len(frame) > 2 else 0
        return None, f"MODBUS_EXCEPTION: 从站返回异常码 0x{exc_code:02X}"

    if func_code != 0x03:
        return None, f"UNEXPECTED_FUNC: 非预期功能码 0x{func_code:02X}"

    byte_count = frame[2]
    if len(frame) != 3 + byte_count + 2 or byte_count < 10:
        return None, f"BYTE_COUNT_ERROR: 数据长度与寄存器数不符（byte_count={byte_count}）"

    regs = [struct.unpack(">H", frame[3 + i * 2 : 5 + i * 2])[0] for i in range(byte_count // 2)]

    # Reg[0] 按有符号 16 位解析温度
    raw_temp = struct.unpack(">h", struct.pack(">H", regs[0]))[0]
    temperature_c = round(raw_temp / 10.0, 1)
    lux = regs[1]
    voltage_mv = regs[2]
    flash_cached_count = regs[3]
    status_word = regs[4]

    fault_flags: List[str] = []
    if status_word & 0x0002:
        fault_flags.append("DS18B20_ERR")
    if status_word & 0x0004:
        fault_flags.append("BH1750_ERR")
    if status_word & 0x0008:
        fault_flags.append("WIFI_OFFLINE")

    return (
        ParsedTelemetry(
            slave_id=slave_id,
            temperature_c=temperature_c,
            lux=lux,
            voltage_mv=voltage_mv,
            flash_cached_count=flash_cached_count,
            status_word=status_word,
            actuator_on=bool(status_word & 0x0001),
            sensor_fault_flags=fault_flags,
        ),
        None,
    )
