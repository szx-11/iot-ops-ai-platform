"""
自动化测试套件（支持 python3 -m unittest 或 pytest 运行）
验证核心协议编解码、CRC16 校验、异常数据清洗规则、AI 排障引擎及 SQLite 持久化。
"""

import os
import tempfile
import unittest

from backend.ai_diagnoser import diagnose_device
from backend.cleaner import evaluate_and_clean, export_inspection_csv
from backend.collector import DeviceCollector
from backend.modbus_protocol import (
    build_read_holding_registers,
    build_read_response,
    calc_crc16_modbus,
    format_hex,
    parse_read_response,
    verify_crc16,
)
from backend.storage import Storage


class TestModbusProtocol(unittest.TestCase):
    def test_read_request_frame_and_crc(self):
        frame = build_read_holding_registers(slave_id=1, start_addr=0x0000, count=5)
        self.assertEqual(format_hex(frame), "01 03 00 00 00 05 85 C9")
        self.assertTrue(verify_crc16(frame))
        self.assertEqual(calc_crc16_modbus(frame[:-2]), 0xC985)

    def test_parse_valid_response(self):
        # 25.6°C (256), 1850 Lux, 3310 mV, 3 cached, status=0x0001 (actuator on)
        resp = build_read_response(1, [256, 1850, 3310, 3, 0x0001])
        parsed, err = parse_read_response(resp, expected_slave_id=1)
        self.assertIsNone(err)
        self.assertIsNotNone(parsed)
        self.assertEqual(parsed.temperature_c, 25.6)
        self.assertEqual(parsed.lux, 1850)
        self.assertEqual(parsed.voltage_mv, 3310)
        self.assertEqual(parsed.flash_cached_count, 3)
        self.assertTrue(parsed.actuator_on)

    def test_parse_negative_temperature(self):
        # -127.0°C -> -1270 -> two's complement 16-bit
        raw_neg = (-1270) & 0xFFFF
        resp = build_read_response(2, [raw_neg, 500, 3300, 0, 0x0002])
        parsed, err = parse_read_response(resp, expected_slave_id=2)
        self.assertIsNone(err)
        self.assertEqual(parsed.temperature_c, -127.0)
        self.assertIn("DS18B20_ERR", parsed.sensor_fault_flags)

    def test_detect_crc_corruption(self):
        resp = bytearray(build_read_response(1, [240, 1000, 3300, 0, 0]))
        resp[-1] ^= 0xFF
        parsed, err = parse_read_response(bytes(resp), expected_slave_id=1)
        self.assertIsNone(parsed)
        self.assertIn("CRC_ERROR", err)


class TestCleanerAndDiagnosis(unittest.TestCase):
    def test_clean_ds18b20_open_circuit(self):
        res = evaluate_and_clean(
            temperature_c=-127.0,
            lux=1500,
            voltage_mv=3300,
            sensor_fault_flags=["DS18B20_ERR"],
        )
        self.assertEqual(res.quality_status, "FAULT")
        self.assertIsNone(res.cleaned_temp)
        self.assertEqual(res.cleaned_lux, 1500)
        self.assertEqual(res.anomalies[0]["code"], "DS18B20_DISCONNECTED")

    def test_clean_undervoltage_and_export_csv(self):
        res = evaluate_and_clean(temperature_c=24.5, lux=1200, voltage_mv=2900)
        self.assertEqual(res.quality_status, "FAULT")
        self.assertEqual(res.anomalies[0]["code"], "POWER_UNDERVOLTAGE")

        csv_text = export_inspection_csv(
            [
                {
                    "timestamp": "2026-12-23 16:00:00",
                    "device_id": "STM32-01",
                    "device_name": "1号温室终端",
                    "slave_id": 1,
                    "quality_status": "FAULT",
                    "raw_temp_c": 24.5,
                    "cleaned_temp_c": 24.5,
                    "raw_lux": 1200,
                    "cleaned_lux": 1200,
                    "voltage_mv": 2900,
                    "flash_cached": 0,
                    "anomaly_summary": "POWER_UNDERVOLTAGE",
                }
            ]
        )
        self.assertIn("STM32-01", csv_text)
        self.assertIn("POWER_UNDERVOLTAGE", csv_text)

    def test_collector_fault_injection_and_ai_diagnosis(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            storage = Storage(os.path.join(tmpdir, "test.db"))
            collector = DeviceCollector(storage)
            collector.poll_once()

            snap = collector.inject_fault("STM32-01", "CRC_ERROR")
            self.assertFalse(snap["online"])
            self.assertEqual(snap["quality_status"], "FAULT")

            pkts = storage.get_recent_packets(limit=10)
            engine, diag = diagnose_device(snap, pkts, alarm_code="CRC_ERROR")
            self.assertIn("SOP", engine)
            self.assertEqual(diag["matched_sop"], "CRC_ERROR")
            self.assertEqual(len(diag["four_step_checklist"]), 4)

    def test_agent_tools_kb_rag_and_report(self):
        from backend.ai_diagnoser import generate_incident_report, retrieve_kb_docs, run_agent_turn

        with tempfile.TemporaryDirectory() as tmpdir:
            storage = Storage(os.path.join(tmpdir, "agent_test.db"))
            collector = DeviceCollector(storage)
            collector.poll_once()

            # 测试自定义知识库写入与 RAG 召回
            added = storage.add_kb_doc("CUSTOM_485", "水泵变频器干扰排查", "变频器,干扰,RS485", "加装屏蔽线并单端接地")
            self.assertIsNotNone(added["id"])
            hits = retrieve_kb_docs(storage.list_kb_docs(), query="现场变频器干扰怎么处理", alarm_codes=[])
            self.assertTrue(any(h["code"] == "CUSTOM_485" for h in hits))

            # 测试 Agent 工具调用（主动探测 + 闪灯验证 + 报文检查）
            reply = run_agent_turn(
                device_id="STM32-01",
                user_message="帮我主动探测一次通信并开灯验证",
                collector=collector,
                storage=storage,
                force_probe=True,
            )
            tools_called = [t["tool"] for t in reply["tool_trace"]]
            self.assertIn("probe_device_now", tools_called)
            self.assertIn("control_board_led", tools_called)
            self.assertIn("inspect_modbus_packets", tools_called)

            # 测试 Markdown 工单导出
            snap = collector.get_device_snapshot("STM32-01")
            md = generate_incident_report(snap, storage.get_recent_packets(limit=5), storage.get_chat_history("STM32-01"))
            self.assertIn("物联网终端现场排障工单报告", md)
            self.assertIn("STM32-01", md)


if __name__ == "__main__":
    unittest.main()
