# 硬件接线与引脚配置说明

开发板：MINI-STM32F103C8T6（板载 7 针 SPI OLED 插槽及 LED D1）

## 引脚映射

| 模块 | 接口 | 模块引脚 | STM32F103C8T6 | 说明 |
| :--- | :--- | :--- | :--- | :--- |
| ST-LINK V2 | SWD | `3.3V / GND / SWDIO / SWCLK` | 板载 SWD 口 | CubeIDE 需启用 `SYS -> Serial Wire` |
| TTL 转 RS485 | USART2 (9600-8N1) | `VCC / GND / TXD / RXD` | `5V / GND / PA3 / PA2` | 自动流向模块无需接 DE；带 DE/RE 可接 `PA4` |
| USB 转 RS485 | RS485 总线 | `A+ / B-` | 接 TTL转RS485 `A+ / B-` | CH340 驱动，Windows 设备管理器确认 COM 口 |
| DS18B20 | 1-Wire | `VCC / GND / DQ` | `3.3V / GND / PA0` | `PA0` 设为 `Output Open Drain + Pull-up` |
| BH1750 | I2C1 (`0x23`) | `VCC / GND / SCL / SDA` | `3.3V / GND / PB6 / PB7` | `ADDR` 接地或悬空 |
| W25Q32 NorFlash | SPI1 | `VCC / GND / CLK / DO / DI / CS` | `3.3V / GND / PA5 / PA6 / PA7 / PB0` | 开机校验 JEDEC ID，断线写入第 0 扇区 (`0x000000`) |
| 0.96 寸 OLED | 7 针 SPI（板载 J9） | `SCL / SDI / DC / CS` | `PB8 / PB9 / PB12 / PB13` | 直接插主板底座，`RESET` 接主板复位 |
| 板载指示灯 D1 | GPIO | 阴极 | `PB4` | 低电平点亮，响应 Modbus `0x06` 写寄存器 |

## Modbus 保持寄存器定义（Slave ID = 1）

| 寄存器地址 | 功能码 | 数据格式 | 说明 |
| :--- | :--- | :--- | :--- |
| `0x0000` | `0x03` 读 | `int16` (`×0.1°C`) | DS18B20 温度值，断线/开路时置 `-1270` (`-127.0°C`) |
| `0x0001` | `0x03` 读 | `uint16` (`Lux`) | BH1750 光照强度，I2C 异常时置 `65535` |
| `0x0002` | `0x03` 读 | `uint16` (`mV`) | 系统供电电压 |
| `0x0003` | `0x03` 读 | `uint16` | 本地离线缓存条数 |
| `0x0004` | `0x03` 读 / `0x06` 写 | `uint16` 位掩码 | `Bit0`: D1 开关；`Bit1`: DS18B20 异常；`Bit2`: BH1750 异常；`Bit3`: WiFi 离线 |
