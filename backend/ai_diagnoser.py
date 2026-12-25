"""
IoT 现场排障 Agent 与 RAG 检索模块。

核心能力：
1. RAG 知识库检索：基于关键词与标签权重从本地 SQLite 知识库召回最相关排障文档；
2. 实时工具调用（Tool-Calling）：支持自动/按需调用 4 个后端工具（查近 10 帧 Modbus 原始报文、
   分析传感器历史脏数据、主动向真机发一次 RS485 探测帧、下发 0x06 指令控制 D1 指示灯验证）；
3. 多轮对话：结合最近多轮上下文、工具实测结果与知识库片段调用 OpenAI 兼容大模型（DeepSeek/通义千问等），
   无外网或未配置 API Key 时自动使用本地引擎生成结构化排查建议；
4. 工单导出：汇总实时状态、原始报文与对话记录输出 Markdown 现场排障工单。
"""

from __future__ import annotations

import json
import os
import re
import urllib.error
import urllib.request
from datetime import datetime
from typing import Any, Dict, List, Optional, Tuple


SOP_KNOWLEDGE_BASE: Dict[str, Dict[str, Any]] = {
    "RS485_TIMEOUT": {
        "title": "RS485 总线通信超时 / 设备无应答",
        "severity": "高（设备离线）",
        "root_cause": "上位机发出 0x03 轮询帧后在超时窗口内未收到从站返回报文，常见于终端断电、RS485 A/B 线断路或反接、从站地址不匹配或串口 ORE 溢出。",
        "four_step_checklist": [
            {"layer": "1. 供电检查", "action": "核查 STM32 与 TTL转RS485 电源灯，确认 3.3V/5V 供电稳定。"},
            {"layer": "2. 物理接线", "action": "检查 A-A、B-B 接线及 PA2/PA3 未插错至 PA1，长距离加装 120Ω 终端电阻。"},
            {"layer": "3. 协议参数", "action": "核对波特率 9600-8N1 与 Slave ID 是否一致。"},
            {"layer": "4. 外设与固件", "action": "检查 USART2 ORE 溢出清标志逻辑及帧头 0x01 对齐收帧。"},
        ],
        "expected_fix_time": "10~15 分钟",
        "preventive_tip": "开启独立看门狗并对 A/B 端子做防松标识。",
    },
    "CRC_ERROR": {
        "title": "Modbus RTU CRC16 校验失败 / 报文畸变",
        "severity": "高（数据不可信）",
        "root_cause": "收到字节流但末尾 2 字节 CRC16 校验失败，通常由电磁干扰、接线虚接或波特率偏差引起。",
        "four_step_checklist": [
            {"layer": "1. 供电检查", "action": "检查共地与电源纹波，远离水泵/电机强干扰源。"},
            {"layer": "2. 物理接线", "action": "换用双绞屏蔽线并单端接地，检查 120Ω 终端电阻。"},
            {"layer": "3. 协议参数", "action": "核对帧长度（15 字节）与 9600-8N1 参数。"},
            {"layer": "4. 外设与固件", "action": "确认发送完等待 TC 标志再切回接收态，防末字节截断。"},
        ],
        "expected_fix_time": "15~20 分钟",
        "preventive_tip": "上位机增加最多 3 次自动重试与 50ms 帧间隔。",
    },
    "POWER_UNDERVOLTAGE": {
        "title": "终端供电欠压告警（< 3.05V）",
        "severity": "高（随时可能复位）",
        "root_cause": "供电电压低于 STM32 与 RS485 稳定工作下限，常见于电池亏电、线损压降或峰值电流拉低。",
        "four_step_checklist": [
            {"layer": "1. 供电检查", "action": "万用表测输入电压与 3.3V LDO 输出压差。"},
            {"layer": "2. 物理接线", "action": "排查细长线缆压降及端子氧化接触电阻。"},
            {"layer": "3. 协议参数", "action": "对比电压历史曲线区分持续亏电与外设瞬态拉低。"},
            {"layer": "4. 外设与固件", "action": "为高功耗模块独立供电并并联去耦电容。"},
        ],
        "expected_fix_time": "15~30 分钟",
        "preventive_tip": "优化采样周期并增加低电压提前预警。",
    },
    "DS18B20_DISCONNECTED": {
        "title": "DS18B20 单总线温度传感器开路/故障",
        "severity": "中（脏数据已清洗）",
        "root_cause": "读数跌至 -127°C 或置位异常标志，单总线未检测到探头应答或失去 4.7kΩ 外部上拉电阻。",
        "four_step_checklist": [
            {"layer": "1. 供电检查", "action": "确认 DS18B20 VCC 为 3.3V 且正负极未反接。"},
            {"layer": "2. 物理接线", "action": "检查 PA0 数据线与 4.7kΩ 上拉电阻连接可靠。"},
            {"layer": "3. 协议参数", "action": "区分持续 -127°C（开路）与 85°C（上电复位默认值）。"},
            {"layer": "4. 外设与固件", "action": "核查复位结束后总线拉高校验逻辑，更换备用探头交叉验证。"},
        ],
        "expected_fix_time": "10 分钟",
        "preventive_tip": "上位机已自动剔除脏值，不污染清洗曲线与报表。",
    },
    "BH1750_I2C_FAULT": {
        "title": "BH1750 光照模块 I2C 通信异常",
        "severity": "中（脏数据已清洗）",
        "root_cause": "BH1750 返回 65535 Lux 溢出值，常见于 I2C 无 ACK、PB6/PB7 接反或 ADDR 地址错配。",
        "four_step_checklist": [
            {"layer": "1. 供电检查", "action": "确认 BH1750 使用 3.3V 稳定供电。"},
            {"layer": "2. 物理接线", "action": "检查 PB6(SCL)/PB7(SDA) 接线，勿误接 I2C2 (PB10/PB11)。"},
            {"layer": "3. 协议参数", "action": "核对 ADDR 接地对应 7 位地址 0x23（HAL 传参 0x46）。"},
            {"layer": "4. 外设与固件", "action": "失败时重发 0x01/0x10 初始化命令并做总线超时保护。"},
        ],
        "expected_fix_time": "10 分钟",
        "preventive_tip": "I2C 每次读写加超时退出防止单模块掉线卡死主循环。",
    },
    "FLASH_CACHE_BACKLOG": {
        "title": "W25Q32 NorFlash 本地离线缓存积压",
        "severity": "中（数据已离线保护）",
        "root_cause": "总线或上行链路曾离线，STM32 已将数据写入 W25Q32 第 0 扇区 (0x000000) 等待恢复后补传。",
        "four_step_checklist": [
            {"layer": "1. 供电检查", "action": "确认 W25Q32 3.3V 供电稳定无掉电中断写擦除。"},
            {"layer": "2. 物理接线", "action": "核查 SPI1 (PA5=CLK, PA6=DO, PA7=DI, PB0=CS)，若 OLED 显示 FLASH:NO 对调 PA6/PA7。"},
            {"layer": "3. 协议参数", "action": "观察恢复通信后 Reg[3] 缓存条数是否每帧递减归零。"},
            {"layer": "4. 外设与固件", "action": "确认 JEDEC ID (0x9F) 读取正常及写使能/擦除忙等待完成。"},
        ],
        "expected_fix_time": "10 分钟",
        "preventive_tip": "缓存水位超过 80% 应触发人工巡检工单。",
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


def retrieve_kb_docs(kb_docs: List[Dict[str, Any]], query: str, alarm_codes: List[str], top_k: int = 2) -> List[Dict[str, Any]]:
    """轻量 RAG 检索：按告警码精确命中 + 关键词/标签权重打分召回 Top-K 文档。"""
    q_upper = (query or "").upper()
    tokens = [t for t in re.split(r"[\s,，。？！?!:/\-()（）]+", q_upper) if len(t) >= 2]
    scored: List[Tuple[float, Dict[str, Any]]] = []

    for doc in kb_docs:
        score = 0.0
        code = doc.get("code", "").upper()
        tags = [t.strip().upper() for t in doc.get("tags", "").split(",") if t.strip()]
        title_u = doc.get("title", "").upper()
        content_u = doc.get("content", "").upper()

        if code in [a.upper() for a in alarm_codes]:
            score += 10.0
        for tag in tags:
            if tag and (tag in q_upper or any(tag in a.upper() for a in alarm_codes)):
                score += 4.0
        for tok in tokens:
            if tok in title_u:
                score += 2.5
            elif tok in content_u:
                score += 1.2

        if score > 0:
            scored.append((score, doc))

    scored.sort(key=lambda x: x[0], reverse=True)
    results = []
    for s, d in scored[:top_k]:
        results.append(
            {
                "id": d.get("id"),
                "code": d.get("code"),
                "title": d.get("title"),
                "score": round(s, 1),
                "content": d.get("content"),
            }
        )
    return results


def _execute_agent_tools(
    device_id: str,
    user_message: str,
    collector: Any,
    storage: Any,
    force_probe: bool = False,
) -> List[Dict[str, Any]]:
    """根据用户意图与当前告警自动执行后端诊断工具，返回可审计的工具调用轨迹。"""
    q = (user_message or "").lower()
    trace: List[Dict[str, Any]] = []

    # 工具 1：若用户要求主动探测/重测/验证恢复，立刻向真机发一次 RS485 探测帧
    if force_probe or any(k in q for k in ("探测", "重测", "测试", "ping", "刷新", "恢复", "体检")):
        collector.poll_once(target_device_id=device_id)
        snap_after = collector.get_device_snapshot(device_id)
        trace.append(
            {
                "tool": "probe_device_now",
                "status": "OK" if snap_after["online"] else "FAIL",
                "summary": (
                    f"已向 {device_id} 下发实时 RS485 探测帧："
                    f"{'在线正常' if snap_after['online'] else '无应答超时'}，"
                    f"温度={snap_after['temperature_c']}°C，光照={snap_after['lux']}Lux，"
                    f"电压={snap_after['voltage_mv']}mV，W25Q32缓存={snap_after['flash_cached']}条"
                ),
            }
        )

    # 工具 2：若用户要求闪灯/开关灯物理验证，发 Modbus 0x06 指令切换板载 D1 灯
    if any(k in q for k in ("闪灯", "开灯", "关灯", "d1", "led", "控制", "亮灯", "灭灯")):
        cur = collector.get_device_snapshot(device_id)["actuator_on"]
        target_on = True if ("开灯" in q or "亮灯" in q) else False if ("关灯" in q or "灭灯" in q) else (not cur)
        snap_led = collector.control_actuator(device_id, target_on)
        trace.append(
            {
                "tool": "control_board_led",
                "status": "OK",
                "summary": f"已下发 Modbus 0x06 指令控制板载 D1 指示灯 -> {'开启(ON)' if snap_led['actuator_on'] else '关闭(OFF)'}",
            }
        )

    # 工具 3：始终拉取最近 10 帧原始 Modbus 报文统计链路质量
    pkts = [p for p in storage.get_recent_packets(limit=40) if p["device_id"] == device_id][:10]
    if pkts:
        ok_cnt = sum(1 for p in pkts if p["crc_ok"])
        avg_ms = round(sum(float(p["latency_ms"]) for p in pkts) / len(pkts), 1)
        latest = pkts[0]
        trace.append(
            {
                "tool": "inspect_modbus_packets",
                "status": "OK" if ok_cnt == len(pkts) else "WARN",
                "summary": (
                    f"近 {len(pkts)} 帧成功率 {round(ok_cnt / len(pkts) * 100, 1)}%（平均耗时 {avg_ms}ms）；"
                    f"最新 TX: {latest['tx_hex']} | RX: {latest['rx_hex']}"
                ),
            }
        )

    # 工具 4：分析最近 20 条遥测记录的数据清洗与异常占比
    hist = storage.get_recent_telemetry(device_id=device_id, limit=20)
    if hist:
        dirty = sum(1 for h in hist if h["quality_status"] != "NORMAL")
        valid_temps = [h["cleaned_temp_c"] for h in hist if h["cleaned_temp_c"] is not None]
        temp_range = f"{min(valid_temps)}~{max(valid_temps)}°C" if valid_temps else "无有效温度样本"
        trace.append(
            {
                "tool": "inspect_sensor_history",
                "status": "OK" if dirty == 0 else "WARN",
                "summary": f"近 {len(hist)} 条采样中异常/脏数据 {dirty} 条，有效温度区间 {temp_range}",
            }
        )

    return trace


def _call_llm_chat(system_prompt: str, messages: List[Dict[str, str]]) -> Optional[Tuple[str, str]]:
    """调用 OpenAI 兼容多轮对话接口，返回 (engine_label, reply_text) 或 None。"""
    _load_dotenv()
    api_key = os.environ.get("LLM_API_KEY", "").strip()
    if not api_key:
        return None
    api_base = os.environ.get("LLM_API_BASE", "https://api.deepseek.com/v1").rstrip("/")
    model = os.environ.get("LLM_MODEL", "deepseek-chat")

    url = f"{api_base}/chat/completions"
    payload = {
        "model": model,
        "temperature": 0.25,
        "messages": [{"role": "system", "content": system_prompt}, *messages],
    }
    req = urllib.request.Request(
        url,
        data=json.dumps(payload).encode("utf-8"),
        headers={"Content-Type": "application/json", "Authorization": f"Bearer {api_key}"},
        method="POST",
    )
    try:
        with urllib.request.urlopen(req, timeout=20) as resp:
            body = json.loads(resp.read().decode("utf-8"))
            content = body["choices"][0]["message"]["content"].strip()
            if content:
                return f"Agent LLM ({model}) + Tools + RAG", content
    except (urllib.error.URLError, TimeoutError, KeyError, json.JSONDecodeError, Exception):
        return None
    return None


def _build_local_agent_reply(
    device_snap: Dict[str, Any],
    user_message: str,
    tool_trace: List[Dict[str, Any]],
    kb_refs: List[Dict[str, Any]],
) -> str:
    """无外部 API Key 或调用超时时的本地确定性 Agent 回复。"""
    lines: List[str] = []
    status_str = "在线正常" if (device_snap["online"] and device_snap["quality_status"] == "NORMAL") else "存在异常"
    lines.append(
        f"**当前诊断对象**：{device_snap['name']}（Slave {device_snap['slave_id']}），状态：**{status_str}**。"
    )
    if device_snap.get("anomalies"):
        anoms = "；".join(f"[{a['code']}] {a['message']}" for a in device_snap["anomalies"])
        lines.append(f"**实时告警**：{anoms}")
    else:
        lines.append(
            f"**实测指标**：温度 `{device_snap['temperature_c']}°C`，光照 `{device_snap['lux']} Lux`，"
            f"供电 `{round((device_snap['voltage_mv'] or 0) / 1000, 2)}V`，W25Q32 缓存 `{device_snap['flash_cached']} 条`。"
        )

    if kb_refs:
        top = kb_refs[0]
        lines.append(f"\n**命中知识库 SOP（{top['title']}）**：\n{top['content']}")
    else:
        lines.append(
            "\n**常规四步巡检建议**：\n"
            "1. 供电：确认 3.3V/5V 稳定无压降；\n"
            "2. 接线：复查 RS485 A/B 线、PA0(DS18B20)、PB6/PB7(BH1750) 及 SPI1(W25Q32)；\n"
            "3. 协议：保持 9600-8N1，监控 Modbus 成功率 > 99%；\n"
            "4. 复盘：点击右上角导出清洗 CSV 或排障工单留档。"
        )

    if any(k in (user_message or "") for k in ("下一步", "测了", "正常", "继续")):
        lines.append("\n**追问下一步动作**：若供电与接线均确认无误，请点击「主动探测 RS485」或「闪灯验证通信」确认下位机主循环与串口应答正常。")
    return "\n".join(lines)


def run_agent_turn(
    device_id: str,
    user_message: str,
    collector: Any,
    storage: Any,
    alarm_code: str = "",
    force_probe: bool = False,
) -> Dict[str, Any]:
    """执行一轮完整的 IoT Agent 排障对话（工具调用 -> RAG 检索 -> LLM/本地推理 -> 持久化）。"""
    clean_msg = (user_message or "").strip() or (
        f"请针对告警 {alarm_code} 对 {device_id} 做全面排障诊断" if alarm_code else f"请对 {device_id} 进行实时体检与排障分析"
    )
    storage.add_chat_message(device_id=device_id, role="user", content=clean_msg)

    tool_trace = _execute_agent_tools(
        device_id=device_id,
        user_message=clean_msg,
        collector=collector,
        storage=storage,
        force_probe=force_probe,
    )
    snap = collector.get_device_snapshot(device_id)
    active_codes = [a["code"] for a in snap.get("anomalies", [])]
    if alarm_code and alarm_code not in active_codes:
        active_codes.insert(0, alarm_code)

    kb_docs = storage.list_kb_docs()
    kb_refs = retrieve_kb_docs(kb_docs, query=clean_msg, alarm_codes=active_codes, top_k=2)

    # 拼装多轮历史 + 实时工具结果 + RAG 知识库给大模型
    history = storage.get_chat_history(device_id=device_id, limit=10)
    llm_messages = [{"role": m["role"], "content": m["content"]} for m in history[:-1]]

    tool_text = "\n".join(f"- [{t['tool']}][{t['status']}] {t['summary']}" for t in tool_trace) or "无"
    kb_text = "\n".join(f"- [{k['code']}] {k['title']}: {k['content']}" for k in kb_refs) or "未命中特定手册"
    augmented_user = (
        f"用户问题：{clean_msg}\n\n"
        f"【实时设备快照】\n{json.dumps(snap, ensure_ascii=False)}\n\n"
        f"【刚执行的后端工具实测结果】\n{tool_text}\n\n"
        f"【检索命中的排障知识库 (RAG)】\n{kb_text}\n\n"
        "请直接基于以上实测数据与知识库，用简洁专业的中文回复（分条给出：结论、结合报文的证据分析、下一步可执行的排查动作）。"
    )
    llm_messages.append({"role": "user", "content": augmented_user})

    system_prompt = (
        "你是一名嵌入式与工业物联网现场排障 Agent（熟悉 STM32F103、RS485/Modbus RTU、DS18B20、BH1750、W25Q32 SPI Flash、OLED）。"
        "严格依据提供的工具实测数据和原始报文做判断，不要编造未观测到的硬件现象；回答简洁实用，避免空洞套话。"
    )
    llm_resp = _call_llm_chat(system_prompt, llm_messages)
    if llm_resp:
        engine, reply = llm_resp
    else:
        engine = "Built-in IoT Agent (Tools + RAG SOP)"
        reply = _build_local_agent_reply(snap, clean_msg, tool_trace, kb_refs)

    saved_msg = storage.add_chat_message(
        device_id=device_id,
        role="assistant",
        content=reply,
        engine=engine,
        tool_trace=tool_trace,
        kb_refs=[{"code": k["code"], "title": k["title"], "score": k["score"]} for k in kb_refs],
    )
    return saved_msg


def generate_incident_report(device_snap: Dict[str, Any], packets: List[Dict[str, Any]], chat_history: List[Dict[str, Any]]) -> str:
    """生成标准化 Markdown 现场排障工单报告。"""
    ts = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    lines = [
        f"# 物联网终端现场排障工单报告",
        "",
        f"- **生成时间**：{ts}",
        f"- **设备编号**：{device_snap['device_id']}（{device_snap['name']}，Slave ID: {device_snap['slave_id']}）",
        f"- **部署位置**：{device_snap['location']}",
        f"- **当前状态**：{'在线' if device_snap['online'] else '离线/超时'} / 数据质量 `{device_snap['quality_status']}`",
        f"- **最新实测**：温度 `{device_snap['temperature_c']}°C` | 光照 `{device_snap['lux']} Lux` | 电压 `{device_snap['voltage_mv']} mV` | W25Q32缓存 `{device_snap['flash_cached']} 条`",
        "",
        "## 一、当前活跃告警",
    ]
    if device_snap.get("anomalies"):
        for a in device_snap["anomalies"]:
            lines.append(f"- **[{a['code']}] ({a['level']})**：{a['message']}")
    else:
        lines.append("- 当前无活跃告警，设备运行平稳。")

    lines.extend(["", "## 二、最近 5 帧 RS485 Modbus RTU 原始报文", "", "| 时间 | TX (Hex) | RX (Hex) | CRC16 | 耗时 | 说明 |", "| :--- | :--- | :--- | :--- | :--- | :--- |"])
    for p in packets[:5]:
        lines.append(
            f"| {p['timestamp']} | `{p['tx_hex']}` | `{p['rx_hex']}` | {'PASS' if p['crc_ok'] else 'FAIL'} | {p['latency_ms']}ms | {p.get('error_msg') or '正常应答'} |"
        )

    lines.extend(["", "## 三、AI Agent 排障分析与对话记录"])
    if not chat_history:
        lines.append("- 暂无排障对话记录。")
    else:
        for m in chat_history[-10:]:
            who = "工程师" if m["role"] == "user" else f"排障 Agent ({m.get('engine', '')})"
            lines.append(f"\n### [{m['timestamp']}] {who}\n{m['content']}")
            if m.get("tool_trace"):
                lines.append("\n> 工具实测轨迹：")
                for t in m["tool_trace"]:
                    lines.append(f"> - `{t['tool']}` [{t['status']}]: {t['summary']}")

    return "\n".join(lines) + "\n"


# 保留旧版单轮结构化诊断接口，兼容既有 API 与单元测试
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
                {"layer": "2. 物理接线", "action": "定期巡检 RS485 端子、传感器探头及供电线固定情况。"},
                {"layer": "3. 协议参数", "action": "关注 Modbus 轮询成功率（> 99%）与平均响应延迟。"},
                {"layer": "4. 外设与固件", "action": "定期导出巡检 CSV 报表归档，核查 W25Q32 缓存队列。"},
            ],
            "expected_fix_time": "无需维修（例行巡检）",
            "preventive_tip": "可通过故障注入或主动探测验证端到端告警与排障链路。",
        },
    )


def diagnose_device(
    device_snapshot: Dict[str, Any],
    recent_packets: List[Dict[str, Any]],
    alarm_code: str = "",
    question: str = "",
) -> Tuple[str, Dict[str, Any]]:
    primary_code = alarm_code
    if not primary_code and device_snapshot.get("anomalies"):
        primary_code = device_snapshot["anomalies"][0]["code"]
    sop_key, sop = _match_sop(primary_code, question)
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
    return "Built-in IoT FAE SOP Knowledge Engine", result
