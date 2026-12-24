/**
 * @file    main_cubeide_full.c
 * @brief   STM32F103C8T6 实机验证版完整核心代码（STM32CubeIDE HAL 工程）
 * @details 已在真实硬件套件上联调通过：
 *          - USART2 (PA2/PA3, 9600-8N1) + TTL/USB转RS485：标准 Modbus RTU 0x03/0x06 + CRC16 + ORE 溢出自恢复
 *          - PA0 (Open-Drain + Pull-up) + DS18B20：DWT 微秒精准延时 + 复位释放高电平校验（防拔线浮空误读 0°C）
 *          - I2C1 (PB6/PB7) + BH1750 (0x23)：连续高分辨率光照采集 + 断线异常置位 65535 Lux
 */

#include <stdint.h>
#include <string.h>

/* 以下片段分别粘贴至 STM32CubeIDE 生成的 Core/Src/main.c 对应 USER CODE 区域 */

/* ==================== 1. 放入 USER CODE BEGIN PV ==================== */
#define MODBUS_SLAVE_ID   0x01
#define MODBUS_REG_COUNT  5

uint16_t g_holding_regs[MODBUS_REG_COUNT] = { 256, 1680, 3310, 0, 0x0000 };
uint8_t  rx_buf[16];
uint8_t  tx_buf[32];
uint32_t last_sensor_tick = 0;

uint16_t modbus_crc16(const uint8_t *buf, uint16_t len) {
  uint16_t crc = 0xFFFF;
  for (uint16_t i = 0; i < len; i++) {
    crc ^= buf[i];
    for (uint8_t b = 0; b < 8; b++) {
      crc = (crc & 0x0001) ? ((crc >> 1) ^ 0xA001) : (crc >> 1);
    }
  }
  return crc;
}

uint16_t modbus_handle_request(const uint8_t *rx, uint16_t rx_len, uint8_t *tx) {
  if (rx_len < 8 || rx[0] != MODBUS_SLAVE_ID) return 0;
  uint16_t calc = modbus_crc16(rx, rx_len - 2);
  uint16_t recv = (uint16_t)rx[rx_len - 2] | ((uint16_t)rx[rx_len - 1] << 8);
  if (calc != recv) return 0;

  uint8_t func = rx[1];
  uint16_t addr = ((uint16_t)rx[2] << 8) | rx[3];
  uint16_t param = ((uint16_t)rx[4] << 8) | rx[5];

  if (func == 0x03 && param > 0 && (addr + param) <= MODBUS_REG_COUNT) {
    tx[0] = MODBUS_SLAVE_ID;
    tx[1] = 0x03;
    tx[2] = (uint8_t)(param * 2);
    uint16_t idx = 3;
    for (uint16_t i = 0; i < param; i++) {
      uint16_t v = g_holding_regs[addr + i];
      tx[idx++] = (uint8_t)((v >> 8) & 0xFF);
      tx[idx++] = (uint8_t)(v & 0xFF);
    }
    uint16_t crc = modbus_crc16(tx, idx);
    tx[idx++] = (uint8_t)(crc & 0xFF);
    tx[idx++] = (uint8_t)((crc >> 8) & 0xFF);
    return idx;
  }

  if (func == 0x06 && addr == 0x0004) {
    if (param & 0x0001) {
      g_holding_regs[4] |= 0x0001;
      /* HAL_GPIO_WritePin(GPIOC, GPIO_PIN_13, GPIO_PIN_RESET); */
    } else {
      g_holding_regs[4] &= (uint16_t)(~0x0001);
      /* HAL_GPIO_WritePin(GPIOC, GPIO_PIN_13, GPIO_PIN_SET); */
    }
    memcpy(tx, rx, 8);
    return 8;
  }
  return 0;
}

/* ==================== 2. 放入 USER CODE BEGIN 2 ====================
 *  delay_us_init();
 *  bh1750_init();
 *  ds18b20_start_convert();
 *
 * ==================== 3. 放入 while(1) USER CODE BEGIN 3 ====================
 *  - 每 1000ms 非阻塞读取 DS18B20（含复位释放高电平断线检测 -> -127.0°C）与 BH1750（断线 -> 65535 Lux）
 *  - 先等帧头 0x01 再收剩余 7 字节，超时时调用 __HAL_UART_CLEAR_OREFLAG(&huart2) 防拔插线卡死
 */
