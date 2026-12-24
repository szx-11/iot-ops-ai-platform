"""
AI 智能故障诊断引擎（RAG 排障知识库 + OpenAI 兼容大模型双引擎架构）

设计亮点（面试可直接讲）：
1. 本地内置物联网 FAE 标准四步排查知识库（供电 -> 物理接线 -> 协议参数 -> 传感器/外设），
   即使现场无外网或未配置 API Key，也能毫秒级给出精准的结构化排障 SOP。
2. 当配置了 LLM_API_KEY（支持 DeepSeek / 通义千问 / OpenAI 等兼容接口）时，
   自动将设备实时遥测、最近 5 帧原始 RS485 十六进制报文以及检索到的 SOP 知识注入 Prompt，
   由大模型生成结合现场上下文的深度根因分析与工单建议；若调用超时则自动降级到本地引擎。
"""

from __future__ import annotations

import json
import os
import urllib.error
import urllib.request
from typing import Any, Dict, List, Optional, Tuple


# 物联网 FAE 现场排障 SOP 知识库（贴合 STM32F103 + RS485/Modbus + DS18B20 + BH1750 + ESP8266 + W25Q32）
SOP_KNOWLEDGE_BASE: Dict[str, Dict[str, Any]] = {
    "RS485_TIMEOUT": {
        "title": "RS485 总线通信超时 / 设备无应答",
        "severity": "高（设备离线）",
        "root_cause": "上位机发出 0x03 轮询帧后在超时窗口内未收到从站返回报文，常见于终端断电、RS485 A/B 线断路或反接、从站地址不匹配或 RS485 方向控制脚（DE/RE）未正确切换。",
        "four_step_checklist": [
            {"layer": "1. 供电检查", "action": "核查 STM32 开发板电源指示灯是否常亮，用万用表测量 3.3V / 5V 电源轨，确认无欠压死机或电源线松脱。"},
            {"layer": "2. 物理接线", "action": "检查 USB转RS485 与 TTL转RS485 之间的 A-A、B-B 是否对应接牢（未反接），长距离布线需在总线两端加装 120Ω 终端匹配电阻。"},
            {"layer": "3. 协议参数", "action": "核对串口参数（波特率 9600、8N1）及 Modbus 从站地址（Slave ID）是否与下位机固件一致；用串口助手确认 TX 帧已正确发出。"},
            {"layer": "4. 外设与固件", "action": "检查 TTL转RS485 模块的 TX/RX 是否交叉接至 STM32 USART2（PA2/PA3），若使用手动方向控制模块，确认发送完毕已及时拉低 DE/RE 切回接收态。"},
        ],
        "expected_fix_time": "10~15 分钟",
        "preventive_tip": "建议开启 STM32 独立看门狗（IWDG）防止程序跑飞，并在现场接线端子做 A/B 极性色标和防松紧固。",
    },
    "CRC_ERROR": {
        "title": "Modbus RTU CRC16 校验失败 / 报文畸变",
        "severity": "高（数据不可信）",
        "root_cause": "上位机收到了字节流，但末尾 2 字节 CRC16 校验不通过，说明数据在 RS485 传输过程中发生了位翻转、粘包截断或波特率偏差。",
        "four_step_checklist": [
            {"layer": "1. 供电检查", "action": "检查共地情况与电源纹波；若周围存在大功率水泵/步进电机启停，需检查是否引入强电磁干扰。"},
            {"layer": "2. 物理接线", "action": "改用双绞屏蔽线并单端接地，检查 RS485 接头是否氧化虚接，核查是否缺失 120Ω 终端电阻导致信号反射。"},
            {"layer": "3. 协议参数", "action": "比对原始十六进制报文长度与期望帧长（15 字节），确认主从双方波特率、停止位和校验位（9600-8-N-1）完全一致。"},
            {"layer": "4. 外设与固件", "action": "核查 STM32 RS485 发送完成后是否等待 TC（发送完成标志）再切换为接收态，防止最后一个 CRC 字节被提前截断。"},
        ],
        "expected_fix_time": "15~20 分钟",
        "preventive_tip": "在上位机轮询机制中增加最多 3 次自动重试与 50ms 帧间隔，降低偶发干扰带来的误告警。",
    },
    "POWER_UNDERVOLTAGE": {
        "title": "终端供电欠压告警（< 3.05V）",
        "severity": "高（随时可能掉线复位）",
        "root_cause": "监测到终端供电电压低于 STM32 与 RS485 收发器稳定工作下限，野外常见于太阳能板遮挡、蓄电池亏电或 AMS1117 稳压模块压降过大。",
        "four_step_checklist": [
            {"layer": "1. 供电检查", "action": "万用表实测输入电源电压与 3.3V LDO 输出端压差，排查电池老化或太阳能充电控制器保护断电。"},
            {"layer": "2. 物理接线", "action": "检查供电线径是否过细导致长距离压降，排查电源端子氧化发热或杜邦线接触电阻过大。"},
            {"layer": "3. 协议参数", "action": "查看历史电压曲线，判断是持续下降（亏电）还是仅在 ESP8266 发射/步进电机动作瞬间拉低（峰值电流不足）。"},
            {"layer": "4. 外设与固件", "action": "对高功耗模块（ESP8266 / 5V 步进电机）采用独立供电并在电源端并联 100uF+0.1uF 去耦电容。"},
        ],
        "expected_fix_time": "15~30 分钟",
        "preventive_tip": "启用 STM32 低功耗休眠策略并降低非必要采样频率，延长野外电池续航。",
    },
    "DS18B20_DISCONNECTED": {
        "title": "DS18B20 单总线温度传感器开路/故障",
        "severity": "中（温度数据已清洗剔除）",
        "root_cause": "传感器读数跌至 -127°C 或触发硬件异常标志，表明 1-Wire 单总线未检测到从机应答脉冲（Presence Pulse）。",
        "four_step_checklist": [
            {"layer": "1. 供电检查", "action": "测量 DS18B20 VCC 引脚是否为正常 3.3V/5V，确认正负极未反接（反接会导致探头瞬间发烫损坏）。"},
            {"layer": "2. 物理接线", "action": "检查 DATA 信号线是否接至 STM32 指定 GPIO（如 PA0），并确认 DATA 与 VCC 之间已接 4.7kΩ 上拉电阻。"},
            {"layer": "3. 协议参数", "action": "查看清洗日志确认是持续 -127°C（硬断线）还是偶发跳变（微秒级延时被中断打断）。"},
            {"layer": "4. 外设与固件", "action": "更换备用 DS18B20 探头做交叉替换测试；在固件 1-Wire 读写临界区短暂关闭全局中断避免时序漂移。"},
        ],
        "expected_fix_time": "10 分钟",
        "preventive_tip": "上位机已自动将脏值剔除不入报表，避免污染均值统计与阈值联动控制。",
    },
    "BH1750_I2C_FAULT": {
        "title": "BH1750 光照模块 I2C 通信异常",
        "severity": "中（光照数据已清洗剔除）",
        "root_cause": "BH1750 返回溢出值 65535 Lux 或置位异常标志，通常是 I2C 总线无 ACK 应答、SCL/SDA 接反或 ADDR 器件地址配置错误。",
        "four_step_checklist": [
            {"layer": "1. 供电检查", "action": "核查 BH1750 模块 VCC 是否为 3.3V 供电（切勿直接接过高电压）。"},
            {"layer": "2. 物理接线", "action": "检查 PB6(SCL) 与 PB7(SDA) 是否对应连接、有无与 OLED 共享 I2C 总线时发生地址冲突或拉死。"},
            {"layer": "3. 协议参数", "action": "核对 BH1750 ADDR 引脚电平：接地时 7 位地址为 0x23（写 0x46 / 读 0x47），接高电平时为 0x5C。"},
            {"layer": "4. 外设与固件", "action": "排查 I2C 上拉电阻，必要时在固件中增加 I2C 总线死锁恢复（发送 9 个 SCL 时钟脉冲释放 SDA）。"},
        ],
        "expected_fix_time": "10 分钟",
        "preventive_tip": "当 OLED 与 BH1750 共用同一路 I2C 时，务必为每次传输增加超时退出，防止单个模块掉线卡死整机。",
    },
    "FLASH_CACHE_BACKLOG": {
        "title": "ESP8266 离线导致 W25Q32 本地缓存积压",
        "severity": "中（数据暂未丢失，需恢复网络）",
        "root_cause": "终端 WiFi/MQTT 上行链路中断，固件已按掉电保护机制将未上传数据写入 W25Q32 NorFlash 环形队列等待网络恢复后补传。",
        "four_step_checklist": [
            {"layer": "1. 供电检查", "action": "确认 ESP8266 供电电流充足（峰值需 300mA 以上），避免因供电不足反复掉线重启。"},
            {"layer": "2. 物理接线", "action": "检查 ESP8266 串口接线（USART3 PB10/PB11）以及现场 WiFi 路由器/4G CPE 天线信号覆盖。"},
            {"layer": "3. 协议参数", "action": "通过 USB转TTL 抓取 ESP8266 AT 指令日志，核查 WiFi 密码、MQTT Broker IP/端口与心跳保活间隔。"},
            {"layer": "4. 外设与固件", "action": "待网络恢复后观察 W25Q32 缓存条数是否平稳递减归零，验证断点续传逻辑闭环。"},
        ],
        "expected_fix_time": "15 分钟",
        "preventive_tip": "W25Q32 4MB 空间可缓存数万条记录，但仍需在超过 80% 水位时触发运维工单提醒。",
    },
}


def _load_dotenv(env_path: str = ".env") -> None:
    if not os.path.exists(env_path):
        return
    try:
        with open(env_path, "r", encoding="utf-8") as f:
            for line in f:
                line = line.strip()
                if not line or line.startswith("#") or "=" not in line:
                    continue
                key, val = line.split("=", 1)
                os.environ.setdefault(key.strip(), val.strip())
    except Exception:
        pass


def _match_sop(alarm_code: str, question: str = "") -> Tuple[str, Dict[str, Any]]:
    code_upper = (alarm_code or "").upper()
    if code_upper in SOP_KNOWLEDGE_BASE:
        return code_upper, SOP_KNOWLEDGE_BASE[code_upper]

    q = (question or "").upper()
    keyword_map = [
        (["超时", "离线", "TIMEOUT", "无应答", "RS485", "485"], "RS485_TIMEOUT"),
        (["CRC", "校验", "乱码", "干扰", "波特率"], "CRC_ERROR"),
        (["欠压", "电压", "供电", "电池", "POWER"], "POWER_UNDERVOLTAGE"),
        (["温度", "DS18B20", "127", "85"], "DS18B20_DISCONNECTED"),
        (["光照", "BH1750", "I2C", "LUX", "65535"], "BH1750_I2C_FAULT"),
        (["WIFI", "ESP8266", "FLASH", "W25Q32", "缓存", "补传"], "FLASH_CACHE_BACKLOG"),
    ]
    for keywords, sop_key in keyword_map:
        if any(k in q or k in code_upper for k in keywords):
            return sop_key, SOP_KNOWLEDGE_BASE[sop_key]

    return (
        "GENERAL_HEALTH",
        {
            "title": "设备常规健康巡检评估",
            "severity": "正常 / 低风险",
            "root_cause": "当前设备通信与传感参数整体平稳，未触发严重硬件或总线故障。",
            "four_step_checklist": [
                {"layer": "1. 供电检查", "action": "核查运行电压是否稳定在 3.20V~3.40V 区间。"},
                {"layer": "2. 物理接线", "action": "定期巡检 RS485 端子、传感器探头防水密封及供电线固定情况。"},
                {"layer": "3. 协议参数", "action": "关注 Modbus 轮询成功率（建议 > 99%）与平均响应延迟（建议 < 100ms）。"},
                {"layer": "4. 外设与固件", "action": "定期导出巡检 CSV 报表归档，核查 W25Q32 缓存队列是否清空。"},
            ],
            "expected_fix_time": "无需维修（例行巡检）",
            "preventive_tip": "可通过“故障注入”模拟 RS485 断线、CRC 错误或传感器故障，验证端到端告警与排障链路。",
        },
    )


def _call_llm_openai_compatible(prompt: str) -> Optional[Dict[str, Any]]:
    _load_dotenv()
    api_key = os.environ.get("LLM_API_KEY", "").strip()
    if not api_key:
        return None
    api_base = os.environ.get("LLM_API_BASE", "https://api.deepseek.com/v1").rstrip("/")
    model = os.environ.get("LLM_MODEL", "deepseek-chat")

    url = f"{api_base}/chat/completions"
    payload = {
        "model": model,
        "temperature": 0.2,
        "response_format": {"type": "json_object"},
        "messages": [
            {
                "role": "system",
                "content": (
                    "你是一名资深物联网 FAE 与工业现场排障专家。"
                    "请基于提供的设备遥测、Modbus 原始报文和参考 SOP，输出严格 JSON 对象，包含字段："
                    "title(字符串), severity(字符串), root_cause(字符串), "
                    "four_step_checklist(数组，每项含 layer 和 action), "
                    "expected_fix_time(字符串), preventive_tip(字符串)。全部使用简洁专业中文。"
                ),
            },
            {"role": "user", "content": prompt},
        ],
    }

    req = urllib.request.Request(
        url,
        data=json.dumps(payload).encode("utf-8"),
        headers={
            "Content-Type": "application/json",
            "Authorization": f"Bearer {api_key}",
        },
        method="POST",
    )
    try:
        with urllib.request.urlopen(req, timeout=15) as resp:
            body = json.loads(resp.read().decode("utf-8"))
            content = body["choices"][0]["message"]["content"]
            parsed = json.loads(content)
            if isinstance(parsed, dict) and "root_cause" in parsed and "four_step_checklist" in parsed:
                return parsed
    except (urllib.error.URLError, TimeoutError, KeyError, json.JSONDecodeError, Exception):
        return None
    return None


def diagnose_device(
    device_snapshot: Dict[str, Any],
    recent_packets: List[Dict[str, Any]],
    alarm_code: str = "",
    question: str = "",
) -> Tuple[str, Dict[str, Any]]:
    """
    执行故障诊断。
    返回 (engine_name, structured_diagnosis_dict)。
    """
    primary_code = alarm_code
    if not primary_code and device_snapshot.get("anomalies"):
        primary_code = device_snapshot["anomalies"][0]["code"]

    sop_key, sop = _match_sop(primary_code, question)

    # 若配置了 LLM_API_KEY，结合现场报文 + 检索到的 SOP 进行 RAG 增强诊断
    pkt_lines = [
        f"- [{p['timestamp']}] TX: {p['tx_hex']} | RX: {p['rx_hex']} | CRC_OK={bool(p['crc_ok'])} | ERR={p.get('error_msg', '')}"
        for p in recent_packets[:5]
    ]
    prompt = (
        f"设备信息：{json.dumps(device_snapshot, ensure_ascii=False)}\n"
        f"最近 Modbus 报文：\n" + ("\n".join(pkt_lines) if pkt_lines else "暂无") + "\n"
        f"用户追问：{question or '请针对当前状态给出故障诊断与现场四步排查 SOP'}\n"
        f"匹配到的参考 SOP ({sop_key})：{json.dumps(sop, ensure_ascii=False)}"
    )
    llm_result = _call_llm_openai_compatible(prompt)
    if llm_result:
        llm_result["matched_sop"] = sop_key
        return f"LLM ({os.environ.get('LLM_MODEL', 'openai-compatible')}) + RAG SOP", llm_result

    # 默认使用本地确定性 SOP 知识引擎，并附加当前现场实时上下文
    result = dict(sop)
    result["matched_sop"] = sop_key
    result["context_evidence"] = {
        "device": f"{device_snapshot.get('name')} (Slave ID={device_snapshot.get('slave_id')})",
        "online": device_snapshot.get("online"),
        "voltage_mv": device_snapshot.get("voltage_mv"),
        "latest_tx": recent_packets[0]["tx_hex"] if recent_packets else "暂无",
        "latest_rx": recent_packets[0]["rx_hex"] if recent_packets else "暂无",
        "user_question": question or "自动故障诊断",
    }
    return "Built-in IoT FAE SOP Knowledge Engine (支持接入外部 LLM API)", result
