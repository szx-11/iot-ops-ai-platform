"""
物联网传感器数据清洗与异常检测模块

负责将原始采集帧转化为干净、可归档的工程巡检数据，识别：
1. 通信类故障（RS485 超时离线、CRC16 校验错误）
2. 供电类异常（欠压 < 3100mV、过压 > 3600mV）
3. 传感器典型故障（DS18B20 上电默认值 85.0°C / 断线 -127.0°C / 越界；BH1750 I2C 异常或数值冻结）
4. 缓存积压告警（W25Q32 NorFlash 本地未补传条数过高）
"""

from __future__ import annotations

import csv
import io
from dataclasses import dataclass
from typing import Any, Dict, List, Optional, Tuple


@dataclass
class CleaningResult:
    quality_status: str  # "NORMAL" | "WARNING" | "FAULT"
    cleaned_temp: Optional[float]
    cleaned_lux: Optional[int]
    anomalies: List[Dict[str, str]]  # [{"code": ..., "level": ..., "message": ...}]


def evaluate_and_clean(
    temperature_c: Optional[float],
    lux: Optional[int],
    voltage_mv: Optional[int],
    flash_cached_count: int = 0,
    sensor_fault_flags: Optional[List[str]] = None,
    recent_lux_history: Optional[List[int]] = None,
    comm_error: Optional[str] = None,
) -> CleaningResult:
    """对单条采集记录执行规则判定与异常值清洗。"""
    anomalies: List[Dict[str, str]] = []
    sensor_fault_flags = sensor_fault_flags or []
    cleaned_temp = temperature_c
    cleaned_lux = lux

    if comm_error:
        code = comm_error.split(":")[0].strip()
        anomalies.append(
            {
                "code": code,
                "level": "CRITICAL",
                "message": comm_error,
            }
        )
        return CleaningResult(
            quality_status="FAULT",
            cleaned_temp=None,
            cleaned_lux=None,
            anomalies=anomalies,
        )

    # 1. 供电电压检测（STM32F103C8T6 正常 3.3V 系统）
    if voltage_mv is not None:
        if voltage_mv < 3050:
            anomalies.append(
                {
                    "code": "POWER_UNDERVOLTAGE",
                    "level": "CRITICAL",
                    "message": f"设备供电欠压（{voltage_mv / 1000:.2f}V < 3.05V），可能导致 RS485 收发异常或 MCU 复位",
                }
            )
        elif voltage_mv < 3180:
            anomalies.append(
                {
                    "code": "POWER_LOW_WARN",
                    "level": "WARNING",
                    "message": f"设备供电偏低（{voltage_mv / 1000:.2f}V），建议检查太阳能电池/LDO稳压电路",
                }
            )
        elif voltage_mv > 3600:
            anomalies.append(
                {
                    "code": "POWER_OVERVOLTAGE",
                    "level": "CRITICAL",
                    "message": f"设备供电过压（{voltage_mv / 1000:.2f}V > 3.60V），存在烧毁芯片风险",
                }
            )

    # 2. DS18B20 温度传感器清洗
    if temperature_c is not None:
        if "DS18B20_ERR" in sensor_fault_flags or temperature_c <= -55.0 or temperature_c >= 125.0:
            anomalies.append(
                {
                    "code": "DS18B20_DISCONNECTED",
                    "level": "CRITICAL",
                    "message": f"DS18B20 读数异常（{temperature_c}°C），疑似单总线开路、未接 4.7kΩ 上拉电阻或探头损坏（已剔除脏数据）",
                }
            )
            cleaned_temp = None
        elif abs(temperature_c - 85.0) < 0.05:
            anomalies.append(
                {
                    "code": "DS18B20_RESET_VALUE",
                    "level": "WARNING",
                    "message": "DS18B20 返回上电复位默认值 85.0°C，疑似转换延时不足或供电瞬断（已标记清洗）",
                }
            )
            cleaned_temp = None
        elif temperature_c > 45.0 or temperature_c < 0.0:
            anomalies.append(
                {
                    "code": "TEMP_THRESHOLD_ALARM",
                    "level": "WARNING",
                    "message": f"环境温度超出常规阈值区间（当前 {temperature_c}°C，正常范围 0~45°C）",
                }
            )

    # 3. BH1750 I2C 光照传感器检测
    if lux is not None:
        if "BH1750_ERR" in sensor_fault_flags or lux >= 65535:
            anomalies.append(
                {
                    "code": "BH1750_I2C_FAULT",
                    "level": "CRITICAL",
                    "message": "BH1750 光照模块 I2C 无应答或读数溢出（65535 Lux），请检查 SCL/SDA 接线与器件地址（已剔除脏数据）",
                }
            )
            cleaned_lux = None
        elif recent_lux_history and len(recent_lux_history) >= 5:
            if all(v == lux for v in recent_lux_history[-5:]) and lux == 0:
                anomalies.append(
                    {
                        "code": "BH1750_STUCK_ZERO",
                        "level": "WARNING",
                        "message": "BH1750 连续多次读数为 0 Lux，疑似传感器被遮挡或初始化未触发连续采样模式",
                    }
                )

    # 4. WiFi / Flash 缓存积压告警
    if "WIFI_OFFLINE" in sensor_fault_flags or flash_cached_count >= 20:
        anomalies.append(
            {
                "code": "FLASH_CACHE_BACKLOG",
                "level": "WARNING",
                "message": f"ESP8266 上行网络异常，W25Q32 NorFlash 已本地缓存 {flash_cached_count} 条待补传记录",
            }
        )

    if any(a["level"] == "CRITICAL" for a in anomalies):
        quality_status = "FAULT"
    elif anomalies:
        quality_status = "WARNING"
    else:
        quality_status = "NORMAL"

    return CleaningResult(
        quality_status=quality_status,
        cleaned_temp=cleaned_temp,
        cleaned_lux=cleaned_lux,
        anomalies=anomalies,
    )


def export_inspection_csv(rows: List[Dict[str, Any]]) -> str:
    """导出标准化设备巡检与数据清洗 CSV 报表（UTF-8 with BOM，Excel 双击不乱码）。"""
    output = io.StringIO()
    output.write("\ufeff")
    fieldnames = [
        "timestamp",
        "device_id",
        "device_name",
        "slave_id",
        "quality_status",
        "raw_temp_c",
        "cleaned_temp_c",
        "raw_lux",
        "cleaned_lux",
        "voltage_mv",
        "flash_cached",
        "anomaly_summary",
    ]
    writer = csv.DictWriter(output, fieldnames=fieldnames)
    writer.writeheader()
    for r in rows:
        writer.writerow(
            {
                "timestamp": r.get("timestamp", ""),
                "device_id": r.get("device_id", ""),
                "device_name": r.get("device_name", ""),
                "slave_id": r.get("slave_id", ""),
                "quality_status": r.get("quality_status", ""),
                "raw_temp_c": "" if r.get("raw_temp_c") is None else r.get("raw_temp_c"),
                "cleaned_temp_c": "" if r.get("cleaned_temp_c") is None else r.get("cleaned_temp_c"),
                "raw_lux": "" if r.get("raw_lux") is None else r.get("raw_lux"),
                "cleaned_lux": "" if r.get("cleaned_lux") is None else r.get("cleaned_lux"),
                "voltage_mv": "" if r.get("voltage_mv") is None else r.get("voltage_mv"),
                "flash_cached": r.get("flash_cached", 0),
                "anomaly_summary": r.get("anomaly_summary", ""),
            }
        )
    return output.getvalue()
