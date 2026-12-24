# IoT Ops & AI 智能排障巡检平台（RS485 / Modbus RTU）

面向工业物联网现场实施、FAE 技术支持与软硬件联调场景的轻量级巡检与排障系统。
配套 **STM32F103C8T6 + DS18B20 + BH1750 + OLED + TTL/USB转RS485 + W25Q32 NorFlash** 硬件套件，支持 **真机 RS485 串口轮询** 与 **3 节点仿真演示** 双模式运行。

---

## 系统架构

```mermaid
flowchart LR
    A["STM32F103C8T6 监测终端<br/>DS18B20 / BH1750 / W25Q32 / OLED"] <-->|"RS485 差分总线<br/>Modbus RTU (0x03 / 0x06)"| B["USB 转 RS485 适配器"]
    B <--> C["Python 采集引擎<br/>modbus_protocol + collector"]
    C --> D["数据清洗与异常检测<br/>剔除 -127°C / 85°C / 65535 Lux"]
    D --> E["SQLite 持久化<br/>遥测 / 原始报文 / 告警"]
    E --> F["AI 智能故障诊断引擎<br/>四步 SOP 知识库 + LLM RAG"]
    E --> G["Web 实时运维看板<br/>曲线 / 抓包 / 故障注入 / CSV报表"]
    F --> G
```

---

## 核心功能亮点

1. **纯 Python Modbus RTU 协议栈（无黑盒依赖）**
   - 完整实现 `0x03` 读保持寄存器、`0x06` 远程写控制指令与标准 **CRC-16/Modbus（多项式 `0xA001`）** 校验。
   - Web 界面内置 **原始十六进制报文抓包窗口**，直观展示每帧 TX/RX 报文、CRC 校验状态与通信耗时。
2. **真机 + 仿真双模无缝切换**
   - **真机模式**：连接 `USB 转 RS485` 串口直接轮询桌面 `STM32F103C8T6`。
   - **仿真模式**：模拟 3 台总线从站，支持一键注入 **RS485 断线超时、CRC16 干扰、供电欠压、DS18B20 开路(-127°C)、BH1750 I2C 异常、WiFi 断网 Flash 缓存积压** 6 类高频现场故障。
3. **自动化数据清洗与标准化巡检报表**
   - 自动识别并剔除传感器脏数据，区分“原始值”与“清洗后有效值”，支持一键导出 Excel 兼容的 UTF-8 BOM 巡检 CSV 报表。
4. **AI 现场排障助手（RAG SOP + 外部大模型双引擎）**
   - 结合设备实时遥测与最新 5 帧 Modbus 原始报文，按 **1.供电检查 → 2.物理接线 → 3.协议参数 → 4.外设与固件** 四步 FAE 标准给出排查清单；支持 `.env` 配置 DeepSeek / 通义千问 / OpenAI 兼容 API。

---

## Windows 快速启动（5 分钟跑通）

### 1. 安装 Python 3.10+
前往 [python.org](https://www.python.org/downloads/) 下载安装（安装时务必勾选 **Add python.exe to PATH**）。

### 2. 安装依赖并启动服务
在项目根目录打开终端（CMD 或 PowerShell）：

```bash
pip install -r requirements.txt
python -m uvicorn backend.app:app --host 127.0.0.1 --port 8000
```

打开浏览器访问：`http://127.0.0.1:8000`

### 3. 运行自动化测试
```bash
python -m unittest discover -s tests -v
```

### 4. 可选：接入大模型 API
复制 `.env.example` 为 `.env`，填入你的 `LLM_API_KEY`（如 DeepSeek / 阿里云百炼通义千问 / OpenAI），重启服务即可自动切换为 LLM + RAG 增强诊断。

---

## 目录结构

```text
iot-ops-ai-platform/
├── backend/
│   ├── app.py              # FastAPI 后端接口与服务入口
│   ├── modbus_protocol.py  # Modbus RTU 0x03/0x06 编解码与 CRC16 校验
│   ├── collector.py        # RS485 真机串口 / 仿真双模采集与故障注入
│   ├── cleaner.py          # 异常值数据清洗与 CSV 巡检报表导出
│   ├── ai_diagnoser.py     # FAE 四步排障 SOP 知识库 + OpenAI 兼容 LLM 引擎
│   └── storage.py          # SQLite 遥测、原始报文、告警与工单持久化
├── frontend/
│   └── index.html          # 工业物联网运维与 AI 排障 Web 看板
├── firmware_stm32/
│   ├── modbus_slave.c      # STM32F103C8T6 Modbus RTU 从站核心源码
│   └── WIRING_GUIDE.md     # 对应硬件套件引脚接线与 4 步联调手册
├── tests/
│   └── test_core.py        # 协议、清洗、故障注入与诊断单元测试
├── requirements.txt
└── .env.example
```
