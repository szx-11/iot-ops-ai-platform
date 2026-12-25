# STM32 RS485 / Modbus RTU 监测与故障排查系统

基于 **STM32F103C8T6** 和 **Python (FastAPI)** 搭建的软硬件联调项目。下位机通过 RS485 总线（Modbus RTU 协议）上报 DS18B20 温度与 BH1750 光照数据并在 0.96 寸 OLED 屏实时显示；上位机负责轮询抓包、CRC-16 校验、异常脏数据清洗、CSV 巡检导出以及故障排查辅助。

## 实机运行效果

### 1. 下位机硬件节点（STM32F103C8T6 + OLED + W25Q32 + DS18B20 + BH1750 + RS485）

<img src="docs/images/hardware_oled.jpg" alt="STM32 OLED 与 W25Q32 FLASH:OK 实机显示" width="380" />

### 2. 实时监控总览（COM5 真机直连，平均延迟 ~26.5ms）

![实时监控总览](docs/images/dashboard_live.png)

### 3. 拔掉 DS18B20 信号线与 W25Q32 离线缓存补传告警

![真机断线与缓存告警](docs/images/fault_alarm.png)

### 4. AI 排障 Agent 实战（自动调用探测/报文工具 + RAG 检索 + DeepSeek 报文解码）

![AI 排障 Agent 实战](docs/images/llm_diagnosis.png)

### 5. RS485 Modbus RTU 原始报文抓包台

![RS485 报文抓包台](docs/images/packet_sniffer.png)

---

## 主要功能

- **下位机（STM32CubeIDE / HAL）**：
  - 实现 Modbus RTU 从站（`0x03` 读保持寄存器、`0x06` 写寄存器控制板载 D1 指示灯），标准 `CRC-16/Modbus` 校验；
  - DWT 微秒级延时驱动 DS18B20 单总线测温（含复位释放电平断线检测），I2C1 驱动 BH1750 光照采集；
  - SPI1 驱动 **W25Q32 NorFlash**（开机校验 JEDEC ID，RS485 断线超 5 秒自动将温湿度记录写入第 0 扇区，恢复通信后逐帧补传清零）；
  - 7 针 SPI OLED 实时刷新 Flash 状态、节点温度、光照、RS485 收包计数/缓存条数及指示灯状态。
- **上位机（Python / FastAPI / SQLite）**：
  - 支持 **RS485 真机串口模式（`pyserial`）** 与 **3 节点仿真模式** 切换；
  - 实时记录每帧 TX/RX 十六进制报文与 CRC 校验结果，自动剔除 `-127°C` / `85°C` / `65535 Lux` 等传感器脏值并支持导出 UTF-8 BOM CSV；
  - **AI 排障 Agent（多轮对话 + 工具调用 + 可扩展 RAG 知识库）**：支持连续追问，自动调用后端工具（查近 10 帧报文、分析历史脏数据、实时向真机发 RS485 探测帧、发 `0x06` 开关板载 D1 灯验证）并可视化展示调用轨迹；内置 SQLite 知识库支持在线增删排障手册，一键导出 Markdown《现场排障工单报告》。

---

## 快速运行

### 1. 上位机（Windows / Linux）

需要 Python 3.10+：

```bash
pip install -r requirements.txt
python -m uvicorn backend.app:app --host 127.0.0.1 --port 8000
```

浏览器打开 `http://127.0.0.1:8000`。插上 `USB 转 RS485`（需安装 CH340 驱动）后，在页面右上角切至「RS485 真机串口模式」并选择对应 COM 口（波特率 `9600`）即可读取真机数据。

运行单元测试：

```bash
python -m unittest discover -s tests -v
```

### 2. 下位机固件与接线

完整实机代码位于 [`firmware_stm32/main.c`](firmware_stm32/main.c)，引脚映射与 Modbus 寄存器定义见 [`firmware_stm32/wiring.md`](firmware_stm32/wiring.md)。

---

## 实机调试踩坑记录

1. **STM32F103 开漏输出拔线误读 `0°C`**：`PA0` 配置为 `Output Open Drain + Pull-up` 后，STM32F103 输出模式下内部上拉不生效，拔掉带 4.7kΩ 上拉电阻的 DS18B20 模块时总线悬空在低电平，导致误判为有应答并读出 `0x0000`。在 `ds18b20_reset()` 复位结束后增加总线电平复检（未恢复高电平即判开路返回 `-127.0°C` 并置位故障标志）后解决。
2. **热拔插 RS485 线导致串口卡死**：现场拔插 A/B 线产生的干扰易触发 USART2 的 `ORE`（过载溢出）标志，导致 HAL 串口停止接收。在轮询超时分支调用 `__HAL_UART_CLEAR_OREFLAG(&huart2)` 并采用“先等帧头 `0x01` 再收剩余 7 字节”的收帧方式后，拔线重插可在 2 秒内自动恢复通信。
3. **对照原理图修正板载外设引脚**：该底板的 7 针 OLED 底座 `J9` 走线为 `PB8(SCL)/PB9(SDI)/PB12(DC)/PB13(CS)`，用户指示灯 D1 在 `PB4`（低电平有效），按原理图重新配置后一次点亮。
4. **真机模式与仿真节点隔离**：切换至真机串口模式后隐藏虚拟从站并清理残留告警，避免真机联调时界面残留旧仿真数据。

---

## 目录结构

```text
├── backend/
│   ├── app.py              # FastAPI 服务入口与 API 路由
│   ├── modbus_protocol.py  # Modbus RTU 0x03/0x06 编解码与 CRC-16
│   ├── collector.py        # 串口真机 / 仿真双模采集与故障注入
│   ├── cleaner.py          # 传感器异常数据清洗与 CSV 报表导出
│   ├── ai_diagnoser.py     # 四步排查规则库与可选 LLM 接口封装
│   └── storage.py          # SQLite 数据、报文及告警存储
├── frontend/
│   └── index.html          # Web 实时监控、抓包与排障页面
├── firmware_stm32/
│   ├── main.c              # STM32F103C8T6 实机完整代码
│   └── wiring.md           # 引脚接线表与寄存器定义
├── docs/images/            # 实机 OLED 与上位机运行截图
├── tests/
│   └── test_core.py        # 协议、清洗与诊断单元测试
├── requirements.txt
└── .env.example
```
