/* USER CODE BEGIN Header */
/**
  * @file   main.c
  * @brief  STM32F103C8T6 Modbus RTU + DS18B20 + BH1750 + OLED + W25Q32 断线缓存
  */
/* USER CODE END Header */

#include "main.h"

/* USER CODE BEGIN Includes */
#include <string.h>
#include <stdio.h>
/* USER CODE END Includes */

I2C_HandleTypeDef hi2c1;
SPI_HandleTypeDef hspi1;
UART_HandleTypeDef huart2;

/* USER CODE BEGIN PV */
#define MODBUS_SLAVE_ID   0x01
#define MODBUS_REG_COUNT  5

uint16_t g_holding_regs[MODBUS_REG_COUNT] = { 256, 1680, 3310, 0, 0x0000 };
uint8_t  rx_buf[16];
uint8_t  tx_buf[32];
uint32_t g_modbus_pkt_cnt = 0;
uint32_t last_sensor_tick = 0;
uint32_t g_last_rx_tick   = 0;
uint32_t g_last_cache_tick = 0;
uint16_t g_flash_cached   = 0;
uint8_t  g_flash_ok       = 0;

/* W25Q32 NorFlash SPI1 (PA5=CLK, PA6=DO, PA7=DI, PB0=CS) */
#define W25Q_CS_LOW()   HAL_GPIO_WritePin(GPIOB, GPIO_PIN_0, GPIO_PIN_RESET)
#define W25Q_CS_HIGH()  HAL_GPIO_WritePin(GPIOB, GPIO_PIN_0, GPIO_PIN_SET)

static uint32_t w25q_read_jedec_id(void) {
  uint8_t cmd = 0x9F;
  uint8_t id[3] = {0};
  W25Q_CS_LOW();
  HAL_SPI_Transmit(&hspi1, &cmd, 1, 50);
  HAL_SPI_Receive(&hspi1, id, 3, 50);
  W25Q_CS_HIGH();
  return ((uint32_t)id[0] << 16) | ((uint32_t)id[1] << 8) | id[2];
}

static void w25q_wait_busy(void) {
  uint8_t cmd = 0x05, sr = 0;
  uint32_t t0 = HAL_GetTick();
  do {
    W25Q_CS_LOW();
    HAL_SPI_Transmit(&hspi1, &cmd, 1, 20);
    HAL_SPI_Receive(&hspi1, &sr, 1, 20);
    W25Q_CS_HIGH();
    if (HAL_GetTick() - t0 > 300) break;
  } while (sr & 0x01);
}

static void w25q_write_enable(void) {
  uint8_t cmd = 0x06;
  W25Q_CS_LOW();
  HAL_SPI_Transmit(&hspi1, &cmd, 1, 20);
  W25Q_CS_HIGH();
}

static void w25q_erase_sector0(void) {
  if (!g_flash_ok) return;
  uint8_t cmd[4] = { 0x20, 0x00, 0x00, 0x00 };
  w25q_write_enable();
  W25Q_CS_LOW();
  HAL_SPI_Transmit(&hspi1, cmd, 4, 50);
  W25Q_CS_HIGH();
  w25q_wait_busy();
}

static void w25q_append_record(int16_t temp_x10, uint16_t lux) {
  if (!g_flash_ok || g_flash_cached >= 200) return;
  if (g_flash_cached == 0) {
    w25q_erase_sector0();
  }
  uint32_t addr = (uint32_t)g_flash_cached * 4U;
  uint8_t pkt[8] = {
    0x02,
    (uint8_t)((addr >> 16) & 0xFF),
    (uint8_t)((addr >> 8) & 0xFF),
    (uint8_t)(addr & 0xFF),
    (uint8_t)((temp_x10 >> 8) & 0xFF),
    (uint8_t)(temp_x10 & 0xFF),
    (uint8_t)((lux >> 8) & 0xFF),
    (uint8_t)(lux & 0xFF)
  };
  w25q_write_enable();
  W25Q_CS_LOW();
  HAL_SPI_Transmit(&hspi1, pkt, 8, 50);
  W25Q_CS_HIGH();
  w25q_wait_busy();

  g_flash_cached++;
  g_holding_regs[3] = g_flash_cached;
}

static void w25q_pop_one_record(void) {
  if (g_flash_cached == 0) return;
  if (g_flash_ok) {
    uint32_t addr = (uint32_t)(g_flash_cached - 1U) * 4U;
    uint8_t cmd[4] = {
      0x03,
      (uint8_t)((addr >> 16) & 0xFF),
      (uint8_t)((addr >> 8) & 0xFF),
      (uint8_t)(addr & 0xFF)
    };
    uint8_t rec[4] = {0};
    W25Q_CS_LOW();
    HAL_SPI_Transmit(&hspi1, cmd, 4, 20);
    HAL_SPI_Receive(&hspi1, rec, 4, 20);
    W25Q_CS_HIGH();
  }
  g_flash_cached--;
  g_holding_regs[3] = g_flash_cached;
  if (g_flash_cached == 0) {
    g_holding_regs[4] &= (uint16_t)(~0x0008);
  }
}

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

  g_last_rx_tick = HAL_GetTick();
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
    g_modbus_pkt_cnt++;
    if (g_flash_cached > 0) {
      w25q_pop_one_record();
    }
    return idx;
  }

  if (func == 0x06 && addr == 0x0004) {
    if (param & 0x0001) {
      g_holding_regs[4] |= 0x0001;
      HAL_GPIO_WritePin(GPIOB, GPIO_PIN_4, GPIO_PIN_RESET);
    } else {
      g_holding_regs[4] &= (uint16_t)(~0x0001);
      HAL_GPIO_WritePin(GPIOB, GPIO_PIN_4, GPIO_PIN_SET);
    }
    memcpy(tx, rx, 8);
    return 8;
  }
  return 0;
}

static void delay_us_init(void) {
  CoreDebug->DEMCR |= CoreDebug_DEMCR_TRCENA_Msk;
  DWT->CYCCNT = 0;
  DWT->CTRL |= DWT_CTRL_CYCCNTENA_Msk;
}
static void delay_us(uint32_t us) {
  uint32_t start = DWT->CYCCNT;
  uint32_t ticks = us * (SystemCoreClock / 1000000U);
  while ((DWT->CYCCNT - start) < ticks) {}
}

#define DS_LOW()   HAL_GPIO_WritePin(GPIOA, GPIO_PIN_0, GPIO_PIN_RESET)
#define DS_HIGH()  HAL_GPIO_WritePin(GPIOA, GPIO_PIN_0, GPIO_PIN_SET)
#define DS_READ()  HAL_GPIO_ReadPin(GPIOA, GPIO_PIN_0)

static uint8_t ds18b20_reset(void) {
  DS_LOW();  delay_us(500);
  DS_HIGH(); delay_us(70);
  uint8_t present = (DS_READ() == GPIO_PIN_RESET) ? 1 : 0;
  delay_us(430);
  if (DS_READ() == GPIO_PIN_RESET) return 0;
  return present;
}
static void ds18b20_write_byte(uint8_t byte) {
  for (uint8_t i = 0; i < 8; i++) {
    DS_LOW();
    if (byte & 0x01) { delay_us(5); DS_HIGH(); delay_us(60); }
    else             { delay_us(60); DS_HIGH(); delay_us(5); }
    byte >>= 1;
  }
}
static uint8_t ds18b20_read_byte(void) {
  uint8_t val = 0;
  for (uint8_t i = 0; i < 8; i++) {
    val >>= 1;
    DS_LOW();  delay_us(3);
    DS_HIGH(); delay_us(12);
    if (DS_READ() == GPIO_PIN_SET) val |= 0x80;
    delay_us(50);
  }
  return val;
}
static void ds18b20_start_convert(void) {
  if (!ds18b20_reset()) return;
  ds18b20_write_byte(0xCC);
  ds18b20_write_byte(0x44);
}
static uint8_t ds18b20_read_temp_x10(int16_t *out_temp_x10) {
  if (!ds18b20_reset()) return 0;
  ds18b20_write_byte(0xCC);
  ds18b20_write_byte(0xBE);
  uint8_t lsb = ds18b20_read_byte();
  uint8_t msb = ds18b20_read_byte();
  int16_t raw = (int16_t)((msb << 8) | lsb);
  *out_temp_x10 = (int16_t)((raw * 10) / 16);
  return 1;
}

#define BH1750_ADDR (0x23 << 1)
static void bh1750_init(void) {
  uint8_t cmd1 = 0x01, cmd2 = 0x10;
  HAL_I2C_Master_Transmit(&hi2c1, BH1750_ADDR, &cmd1, 1, 50);
  HAL_I2C_Master_Transmit(&hi2c1, BH1750_ADDR, &cmd2, 1, 50);
}
static uint8_t bh1750_read_lux(uint16_t *out_lux) {
  uint8_t buf[2] = {0};
  if (HAL_I2C_Master_Receive(&hi2c1, BH1750_ADDR, buf, 2, 50) != HAL_OK) {
    bh1750_init();
    return 0;
  }
  uint32_t raw = ((uint32_t)buf[0] << 8) | buf[1];
  *out_lux = (uint16_t)((raw * 10U) / 12U);
  return 1;
}

static void oled_send(uint8_t val, uint8_t is_data) {
  HAL_GPIO_WritePin(GPIOB, GPIO_PIN_12, is_data ? GPIO_PIN_SET : GPIO_PIN_RESET);
  HAL_GPIO_WritePin(GPIOB, GPIO_PIN_13, GPIO_PIN_RESET);
  for (uint8_t bit = 0; bit < 8; bit++) {
    HAL_GPIO_WritePin(GPIOB, GPIO_PIN_8, GPIO_PIN_RESET);
    HAL_GPIO_WritePin(GPIOB, GPIO_PIN_9, (val & 0x80) ? GPIO_PIN_SET : GPIO_PIN_RESET);
    HAL_GPIO_WritePin(GPIOB, GPIO_PIN_8, GPIO_PIN_SET);
    val <<= 1;
  }
  HAL_GPIO_WritePin(GPIOB, GPIO_PIN_13, GPIO_PIN_SET);
}

static void oled_clear(void) {
  for (uint8_t page = 0; page < 8; page++) {
    oled_send(0xB0 + page, 0);
    oled_send(0x00, 0);
    oled_send(0x10, 0);
    for (uint8_t col = 0; col < 128; col++) oled_send(0x00, 1);
  }
}

static void oled_init(void) {
  const uint8_t seq[] = {
    0xAE, 0xD5, 0x80, 0xA8, 0x3F, 0xD3, 0x00, 0x40,
    0x8D, 0x14, 0x20, 0x02, 0xA1, 0xC8, 0xDA, 0x12,
    0x81, 0xCF, 0xD9, 0xF1, 0xDB, 0x40, 0xA4, 0xA6, 0xAF
  };
  HAL_Delay(50);
  for (uint8_t i = 0; i < sizeof(seq); i++) oled_send(seq[i], 0);
  oled_clear();
}

static void oled_draw_char(char ch) {
  const uint8_t *rows = NULL;
  static const uint8_t tbl[][7] = {
    {14,17,19,21,25,17,14}, {4,12,4,4,4,4,14},
    {14,17,1,2,4,8,31},     {30,1,1,14,1,1,30},
    {2,6,10,18,31,2,2},     {31,16,30,1,1,17,14},
    {14,16,30,17,17,17,14}, {31,1,2,4,8,8,8},
    {14,17,17,14,17,17,14}, {14,17,17,15,1,2,12},
    {14,17,17,31,17,17,17}, {14,17,16,16,16,17,14},
    {28,18,17,17,17,18,28}, {31,16,16,30,16,16,31},
    {31,16,16,30,16,16,16}, {17,17,17,31,17,17,17},
    {14,4,4,4,4,4,14},      {17,18,20,24,20,18,17},
    {16,16,16,16,16,16,31}, {17,27,21,21,17,17,17},
    {17,25,21,19,17,17,17}, {14,17,17,17,17,17,14},
    {30,17,17,30,16,16,16}, {30,17,17,30,20,18,17},
    {15,16,16,14,1,1,30},   {31,4,4,4,4,4,4},
    {17,17,17,17,17,17,14}, {17,17,10,4,10,17,17},
    {0,4,4,0,4,4,0},        {0,0,0,0,0,12,12},
    {0,0,0,31,0,0,0},       {4,4,4,4,4,0,4},
    {10,31,10,10,31,10,0},  {0,0,0,0,0,0,0}
  };
  const char keys[] = "0123456789ACDEFHIKLMNOPRSTUX:.-!# ";
  for (uint8_t i = 0; keys[i]; i++) {
    if (keys[i] == ch) { rows = tbl[i]; break; }
  }
  if (!rows) rows = tbl[33];
  for (uint8_t col = 0; col < 5; col++) {
    uint8_t byte_col = 0;
    for (uint8_t r = 0; r < 7; r++) {
      if (rows[r] & (1U << (4 - col))) byte_col |= (1U << r);
    }
    oled_send(byte_col, 1);
  }
  oled_send(0x00, 1);
}

static void oled_print(uint8_t page, const char *s) {
  oled_send(0xB0 + page, 0);
  oled_send(0x00, 0);
  oled_send(0x10, 0);
  for (uint8_t i = 0; i < 21; i++) {
    oled_draw_char(*s ? *s++ : ' ');
  }
}

static void oled_refresh_dashboard(void) {
  char line[24];
  snprintf(line, sizeof(line), "IOT #1  FLASH:%s", g_flash_ok ? "OK" : "NO");
  oled_print(0, line);
  if (g_holding_regs[4] & 0x0002) {
    oled_print(2, "TEMP: ERR! -127C");
  } else {
    int16_t t = (int16_t)g_holding_regs[0];
    snprintf(line, sizeof(line), "TEMP: %d.%d C", t / 10, (t < 0 ? -t : t) % 10);
    oled_print(2, line);
  }
  if (g_holding_regs[4] & 0x0004) {
    oled_print(4, "LUX : I2C ERR!");
  } else {
    snprintf(line, sizeof(line), "LUX : %u", g_holding_regs[1]);
    oled_print(4, line);
  }
  if (g_flash_cached > 0) {
    snprintf(line, sizeof(line), "CACHE:%u  PKT:%lu", g_flash_cached, (unsigned long)g_modbus_pkt_cnt);
  } else {
    snprintf(line, sizeof(line), "PKT:%lu LED:%s",
             (unsigned long)g_modbus_pkt_cnt, (g_holding_regs[4] & 1) ? "ON" : "OFF");
  }
  oled_print(6, line);
}
/* USER CODE END PV */

void SystemClock_Config(void);
static void MX_GPIO_Init(void);
static void MX_USART2_UART_Init(void);
static void MX_I2C1_Init(void);
static void MX_SPI1_Init(void);

int main(void)
{
  HAL_Init();
  SystemClock_Config();

  MX_GPIO_Init();
  MX_USART2_UART_Init();
  MX_I2C1_Init();
  MX_SPI1_Init();

  delay_us_init();
  bh1750_init();
  ds18b20_start_convert();
  HAL_GPIO_WritePin(GPIOB, GPIO_PIN_4, GPIO_PIN_SET);
  W25Q_CS_HIGH();

  uint32_t jedec = w25q_read_jedec_id();
  g_flash_ok = (jedec != 0x000000 && jedec != 0xFFFFFF) ? 1 : 0;
  g_last_rx_tick = HAL_GetTick();

  oled_init();
  oled_refresh_dashboard();

  while (1)
  {
    uint32_t now = HAL_GetTick();

    if (now - last_sensor_tick >= 1000) {
      last_sensor_tick = now;

      int16_t temp_x10 = 0;
      if (ds18b20_read_temp_x10(&temp_x10)) {
        g_holding_regs[0] = (uint16_t)temp_x10;
        g_holding_regs[4] &= (uint16_t)(~0x0002);
        ds18b20_start_convert();
      } else {
        g_holding_regs[0] = (uint16_t)(-1270);
        g_holding_regs[4] |= 0x0002;
      }

      uint16_t lux = 0;
      if (bh1750_read_lux(&lux)) {
        g_holding_regs[1] = lux;
        g_holding_regs[4] &= (uint16_t)(~0x0004);
      } else {
        g_holding_regs[1] = 65535;
        g_holding_regs[4] |= 0x0004;
      }

      if ((now - g_last_rx_tick >= 5000) && (now - g_last_cache_tick >= 2000)) {
        g_last_cache_tick = now;
        g_holding_regs[4] |= 0x0008;
        w25q_append_record((int16_t)g_holding_regs[0], g_holding_regs[1]);
      }

      oled_refresh_dashboard();
    }

    uint8_t b0 = 0;
    if (HAL_UART_Receive(&huart2, &b0, 1, 50) == HAL_OK) {
      if (b0 == MODBUS_SLAVE_ID) {
        rx_buf[0] = b0;
        if (HAL_UART_Receive(&huart2, &rx_buf[1], 7, 100) == HAL_OK) {
          uint16_t tx_len = modbus_handle_request(rx_buf, 8, tx_buf);
          if (tx_len > 0) {
            HAL_GPIO_WritePin(GPIOA, GPIO_PIN_4, GPIO_PIN_SET);
            HAL_UART_Transmit(&huart2, tx_buf, tx_len, 100);
            HAL_GPIO_WritePin(GPIOA, GPIO_PIN_4, GPIO_PIN_RESET);
          }
        }
      }
    } else {
      __HAL_UART_CLEAR_OREFLAG(&huart2);
    }
  }
}

void SystemClock_Config(void)
{
  RCC_OscInitTypeDef RCC_OscInitStruct = {0};
  RCC_ClkInitTypeDef RCC_ClkInitStruct = {0};

  RCC_OscInitStruct.OscillatorType = RCC_OSCILLATORTYPE_HSI;
  RCC_OscInitStruct.HSIState = RCC_HSI_ON;
  RCC_OscInitStruct.HSICalibrationValue = RCC_HSICALIBRATION_DEFAULT;
  RCC_OscInitStruct.PLL.PLLState = RCC_PLL_NONE;
  if (HAL_RCC_OscConfig(&RCC_OscInitStruct) != HAL_OK) Error_Handler();

  RCC_ClkInitStruct.ClockType = RCC_CLOCKTYPE_HCLK | RCC_CLOCKTYPE_SYSCLK
                              | RCC_CLOCKTYPE_PCLK1 | RCC_CLOCKTYPE_PCLK2;
  RCC_ClkInitStruct.SYSCLKSource = RCC_SYSCLKSOURCE_HSI;
  RCC_ClkInitStruct.AHBCLKDivider = RCC_SYSCLK_DIV1;
  RCC_ClkInitStruct.APB1CLKDivider = RCC_HCLK_DIV1;
  RCC_ClkInitStruct.APB2CLKDivider = RCC_HCLK_DIV1;
  if (HAL_RCC_ClockConfig(&RCC_ClkInitStruct, FLASH_LATENCY_0) != HAL_OK) Error_Handler();
}

static void MX_I2C1_Init(void)
{
  hi2c1.Instance = I2C1;
  hi2c1.Init.ClockSpeed = 100000;
  hi2c1.Init.DutyCycle = I2C_DUTYCYCLE_2;
  hi2c1.Init.OwnAddress1 = 0;
  hi2c1.Init.AddressingMode = I2C_ADDRESSINGMODE_7BIT;
  hi2c1.Init.DualAddressMode = I2C_DUALADDRESS_DISABLE;
  hi2c1.Init.OwnAddress2 = 0;
  hi2c1.Init.GeneralCallMode = I2C_GENERALCALL_DISABLE;
  hi2c1.Init.NoStretchMode = I2C_NOSTRETCH_DISABLE;
  if (HAL_I2C_Init(&hi2c1) != HAL_OK) Error_Handler();
}

static void MX_SPI1_Init(void)
{
  hspi1.Instance = SPI1;
  hspi1.Init.Mode = SPI_MODE_MASTER;
  hspi1.Init.Direction = SPI_DIRECTION_2LINES;
  hspi1.Init.DataSize = SPI_DATASIZE_8BIT;
  hspi1.Init.CLKPolarity = SPI_POLARITY_LOW;
  hspi1.Init.CLKPhase = SPI_PHASE_1EDGE;
  hspi1.Init.NSS = SPI_NSS_SOFT;
  hspi1.Init.BaudRatePrescaler = SPI_BAUDRATEPRESCALER_8;
  hspi1.Init.FirstBit = SPI_FIRSTBIT_MSB;
  hspi1.Init.TIMode = SPI_TIMODE_DISABLE;
  hspi1.Init.CRCCalculation = SPI_CRCCALCULATION_DISABLE;
  hspi1.Init.CRCPolynomial = 10;
  if (HAL_SPI_Init(&hspi1) != HAL_OK) Error_Handler();
}

static void MX_USART2_UART_Init(void)
{
  huart2.Instance = USART2;
  huart2.Init.BaudRate = 9600;
  huart2.Init.WordLength = UART_WORDLENGTH_8B;
  huart2.Init.StopBits = UART_STOPBITS_1;
  huart2.Init.Parity = UART_PARITY_NONE;
  huart2.Init.Mode = UART_MODE_TX_RX;
  huart2.Init.HwFlowCtl = UART_HWCONTROL_NONE;
  huart2.Init.OverSampling = UART_OVERSAMPLING_16;
  if (HAL_UART_Init(&huart2) != HAL_OK) Error_Handler();
}

static void MX_GPIO_Init(void)
{
  GPIO_InitTypeDef GPIO_InitStruct = {0};

  __HAL_RCC_GPIOC_CLK_ENABLE();
  __HAL_RCC_GPIOA_CLK_ENABLE();
  __HAL_RCC_GPIOB_CLK_ENABLE();

  HAL_GPIO_WritePin(GPIOC, GPIO_PIN_13, GPIO_PIN_RESET);
  HAL_GPIO_WritePin(GPIOA, GPIO_PIN_0 | GPIO_PIN_4, GPIO_PIN_RESET);
  HAL_GPIO_WritePin(GPIOB, GPIO_PIN_0 | GPIO_PIN_4, GPIO_PIN_SET);
  HAL_GPIO_WritePin(GPIOB, GPIO_PIN_12 | GPIO_PIN_13 | GPIO_PIN_8 | GPIO_PIN_9, GPIO_PIN_RESET);

  GPIO_InitStruct.Pin = GPIO_PIN_13;
  GPIO_InitStruct.Mode = GPIO_MODE_OUTPUT_PP;
  GPIO_InitStruct.Pull = GPIO_NOPULL;
  GPIO_InitStruct.Speed = GPIO_SPEED_FREQ_LOW;
  HAL_GPIO_Init(GPIOC, &GPIO_InitStruct);

  GPIO_InitStruct.Pin = GPIO_PIN_0;
  GPIO_InitStruct.Mode = GPIO_MODE_OUTPUT_OD;
  GPIO_InitStruct.Pull = GPIO_PULLUP;
  GPIO_InitStruct.Speed = GPIO_SPEED_FREQ_HIGH;
  HAL_GPIO_Init(GPIOA, &GPIO_InitStruct);

  GPIO_InitStruct.Pin = GPIO_PIN_4;
  GPIO_InitStruct.Mode = GPIO_MODE_OUTPUT_PP;
  GPIO_InitStruct.Pull = GPIO_NOPULL;
  GPIO_InitStruct.Speed = GPIO_SPEED_FREQ_LOW;
  HAL_GPIO_Init(GPIOA, &GPIO_InitStruct);

  GPIO_InitStruct.Pin = GPIO_PIN_0 | GPIO_PIN_4 | GPIO_PIN_8 | GPIO_PIN_9 | GPIO_PIN_12 | GPIO_PIN_13;
  GPIO_InitStruct.Mode = GPIO_MODE_OUTPUT_PP;
  GPIO_InitStruct.Pull = GPIO_NOPULL;
  GPIO_InitStruct.Speed = GPIO_SPEED_FREQ_HIGH;
  HAL_GPIO_Init(GPIOB, &GPIO_InitStruct);
}

void Error_Handler(void)
{
  __disable_irq();
  while (1) {}
}
