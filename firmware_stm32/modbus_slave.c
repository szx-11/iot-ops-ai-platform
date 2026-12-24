/**
 * @file    modbus_slave.c
 * @brief   STM32F103C8T6 工业物联网终端 Modbus RTU 从站核心协议栈（STM32 HAL 库风格）
 * @details 与上位机 backend/modbus_protocol.py 寄存器定义 100% 对齐：
 *          - Slave ID: 0x01 (可通过宏定义修改，支持多节点挂载在同一条 RS485 总线)
 *          - 波特率:   9600 bps, 8N1 (USART2: PA2=TX, PA3=RX, 可选 PA4=RS485_DE)
 *          - 功能码:   0x03 读保持寄存器（起始地址 0x0000，共 5 个寄存器）
 *                      0x06 写单个保持寄存器（地址 0x0004 控制执行机构/板载 LED 或步进电机）
 *
 * 寄存器映射表：
 *   Reg[0] (0x0000): DS18B20 温度 * 10（int16_t，例如 256 表示 25.6°C，-1270 表示断线故障）
 *   Reg[1] (0x0001): BH1750 光照强度（uint16_t，单位 Lux，65535 表示 I2C 异常）
 *   Reg[2] (0x0002): ADC 采集供电电压（uint16_t，单位 mV，例如 3300 表示 3.30V）
 *   Reg[3] (0x0003): W25Q32 NorFlash 本地离线缓存待补传条数
 *   Reg[4] (0x0004): 状态字（Bit0=执行机构开关，Bit1=DS18B20故障，Bit2=BH1750故障，Bit3=WiFi离线）
 */

#include <stdint.h>
#include <string.h>

#define MODBUS_SLAVE_ID   0x01
#define MODBUS_REG_COUNT  5

/* 全局保持寄存器数组：主循环定时更新传感器数值，收到 0x03 时直接打包回复 */
uint16_t g_holding_regs[MODBUS_REG_COUNT] = {
    250,   /* Reg[0]: 默认 25.0°C */
    1200,  /* Reg[1]: 默认 1200 Lux */
    3300,  /* Reg[2]: 默认 3300 mV */
    0,     /* Reg[3]: W25Q32 本地缓存条数 */
    0x0000 /* Reg[4]: 状态字 */
};

/**
 * @brief 计算标准 Modbus RTU CRC-16（多项式 0xA001，初值 0xFFFF）
 */
uint16_t modbus_crc16(const uint8_t *buf, uint16_t len) {
    uint16_t crc = 0xFFFF;
    for (uint16_t i = 0; i < len; i++) {
        crc ^= buf[i];
        for (uint8_t bit = 0; bit < 8; bit++) {
            if (crc & 0x0001) {
                crc = (crc >> 1) ^ 0xA001;
            } else {
                crc >>= 1;
            }
        }
    }
    return crc;
}

/**
 * @brief 更新传感器数据至 Modbus 保持寄存器（在主循环每 1 秒调用一次）
 */
void modbus_update_sensors(int16_t temp_x10, uint16_t lux, uint16_t voltage_mv,
                           uint16_t flash_cached, uint8_t ds18b20_err,
                           uint8_t bh1750_err, uint8_t wifi_offline) {
    g_holding_regs[0] = (uint16_t)temp_x10;
    g_holding_regs[1] = lux;
    g_holding_regs[2] = voltage_mv;
    g_holding_regs[3] = flash_cached;

    uint16_t status = g_holding_regs[4] & 0x0001; /* 保留 Bit0 执行机构状态 */
    if (ds18b20_err)  status |= 0x0002;
    if (bh1750_err)   status |= 0x0004;
    if (wifi_offline) status |= 0x0008;
    g_holding_regs[4] = status;
}

/**
 * @brief 处理串口接收到的完整 Modbus RTU 请求帧，并生成响应报文
 * @param rx_buf  接收缓冲区（8 字节请求帧）
 * @param rx_len  接收长度
 * @param tx_buf  输出响应缓冲区（至少 32 字节）
 * @return        需要发送的响应字节数（0 表示无需应答）
 */
uint16_t modbus_handle_request(const uint8_t *rx_buf, uint16_t rx_len, uint8_t *tx_buf) {
    if (rx_len < 8) {
        return 0;
    }
    /* 1. 校验从站地址 */
    if (rx_buf[0] != MODBUS_SLAVE_ID) {
        return 0;
    }
    /* 2. 校验 CRC16（低字节在前，高字节在后） */
    uint16_t calc_crc = modbus_crc16(rx_buf, rx_len - 2);
    uint16_t recv_crc = (uint16_t)rx_buf[rx_len - 2] | ((uint16_t)rx_buf[rx_len - 1] << 8);
    if (calc_crc != recv_crc) {
        return 0; /* 校验失败静默丢弃，由主站触发重试或报 CRC 错误 */
    }

    uint8_t func = rx_buf[1];
    uint16_t start_addr = ((uint16_t)rx_buf[2] << 8) | rx_buf[3];
    uint16_t param      = ((uint16_t)rx_buf[4] << 8) | rx_buf[5];

    /* 3. 处理 0x03 读保持寄存器 */
    if (func == 0x03) {
        uint16_t count = param;
        if (count == 0 || (start_addr + count) > MODBUS_REG_COUNT) {
            /* 返回异常码 0x02：非法数据地址 */
            tx_buf[0] = MODBUS_SLAVE_ID;
            tx_buf[1] = 0x83;
            tx_buf[2] = 0x02;
            uint16_t crc = modbus_crc16(tx_buf, 3);
            tx_buf[3] = (uint8_t)(crc & 0xFF);
            tx_buf[4] = (uint8_t)((crc >> 8) & 0xFF);
            return 5;
        }

        tx_buf[0] = MODBUS_SLAVE_ID;
        tx_buf[1] = 0x03;
        tx_buf[2] = (uint8_t)(count * 2);
        uint16_t idx = 3;
        for (uint16_t i = 0; i < count; i++) {
            uint16_t val = g_holding_regs[start_addr + i];
            tx_buf[idx++] = (uint8_t)((val >> 8) & 0xFF);
            tx_buf[idx++] = (uint8_t)(val & 0xFF);
        }
        uint16_t crc = modbus_crc16(tx_buf, idx);
        tx_buf[idx++] = (uint8_t)(crc & 0xFF);
        tx_buf[idx++] = (uint8_t)((crc >> 8) & 0xFF);
        return idx;
    }

    /* 4. 处理 0x06 写单个保持寄存器（远程启停执行机构/板载 PC13 LED） */
    if (func == 0x06) {
        if (start_addr == 0x0004) {
            if (param & 0x0001) {
                g_holding_regs[4] |= 0x0001;
                /* 实际 STM32 工程中在此拉低 PC13 点亮板载 LED 或启动 5V 步进电机 */
                /* HAL_GPIO_WritePin(GPIOC, GPIO_PIN_13, GPIO_PIN_RESET); */
            } else {
                g_holding_regs[4] &= (uint16_t)(~0x0001);
                /* HAL_GPIO_WritePin(GPIOC, GPIO_PIN_13, GPIO_PIN_SET); */
            }
            /* Modbus 0x06 标准响应：原样回显 8 字节请求帧 */
            memcpy(tx_buf, rx_buf, 8);
            return 8;
        }
    }

    return 0;
}
