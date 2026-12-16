// jsasic_peer: the other end of the wire for the chip's FPGA bring-up (host/bringup.py's layers
// 7a-7g, docs/design/verification.md §4 F3-F9), on one classic AVR Arduino. The behaviour
// mirrors fpga/sim/test_bridge.py's device models: same addresses, bytes, modes and speeds.
//
// Commands: one character on the USB serial port at 115200 baud; '?' lists them. Every line the
// sketch prints starts with its kind:
//   READY jsasic_peer <version> board=<uno|mega|leonardo> f_cpu=<Hz>
//   MODE <name>                  a key picked <name> (printed on every press)
//   SENT [label:] <hex bytes>    bytes this board put on the wire
//   GOT [label:] <hex bytes>     bytes it read off the wire
//   OK <text> / ERR <text>       a check passed / failed
//   INFO <text>                  anything else
//   DONE <name>                  a one-shot mode's transaction is over
// One-shot modes (this board as controller or sender) run one transaction per press of their key
// and hold their lines at idle levels until another mode is picked. Listening modes run until
// the next key. host/peer.py drives this from the PC.
//
// The Basys 3's Pmod JB is 3.3 V and NOT 5 V tolerant: README.md gives the wiring (a divider on
// every output that drives a JB pin; I2C open drain with pull-ups to 3.3 V; ground shared).

#include <Arduino.h>
#include <SPI.h>
#include <Wire.h>

#define PEER_VERSION 1

// ===================================== BOARD-SPECIFIC ===========================================
// Everything that differs between the boards is in this block. The rest uses the core's pin
// names (SS, MOSI, MISO, SCK, SDA, SCL) and the registers the three chips share (Timer1, SPI, TWI).
//   PIN_RX            the chip's UART (JB pin 1) into this board, for uart-tx
//   PIN_TX            this board's UART and pulses to the chip (JB pin 1, through a divider). It is
//                     Timer1's OC1A pin, so the pulse widths come from the timer hardware.
//   PIN_CS            the chip select this board drives as SPI controller
//   SS_PINREG, SS_BIT the hardware SS pin (the SPI peripheral's select, spi-flash) as a port bit,
//                     so spi-flash's reload loop tests it in one instruction
//   CHIP_SERIAL       a hardware UART besides the USB link, for uart-tx. Without one (Uno, Nano)
//                     uart-tx receives with a polled loop, interrupts off.
//   QUIET_TIMER0      1: stop millis()'s interrupt while spi-flash waits for a frame; 0 on the
//                     32U4, whose USB serial needs its interrupts
#if defined(__AVR_ATmega328P__)
  #define BOARD_NAME "uno"            // Uno, Nano, Pro Mini
  #define PIN_RX 8
  #define PIN_TX 9                    // OC1A (PB1)
  #define PIN_CS SS                   // D10
  #define SS_PINREG PINB
  #define SS_BIT 2                    // SS is PB2
  #define SCK_BIT 5                   // SCK (D13) is PB5
  #define QUIET_TIMER0 1
#elif defined(__AVR_ATmega2560__)
  #define BOARD_NAME "mega"
  #define CHIP_SERIAL Serial1
  #define PIN_RX 19                   // RX1
  #define PIN_TX 11                   // OC1A (PB5)
  #define PIN_CS SS                   // D53
  #define SS_PINREG PINB
  #define SS_BIT 0                    // SS is PB0
  #define SCK_BIT 1                   // SCK (D52) is PB1
  #define QUIET_TIMER0 1
#elif defined(__AVR_ATmega32U4__)
  #define BOARD_NAME "leonardo"       // Leonardo, Micro
  #define CHIP_SERIAL Serial1
  #define PIN_RX 0                    // RX1
  #define PIN_TX 9                    // OC1A (PB5)
  #define PIN_CS 10                   // SS (PB0) drives the RX LED and is on no Leonardo header
  #define SS_PINREG PINB
  #define SS_BIT 0                    // SS is PB0
  #define SCK_BIT 1                   // SCK (ICSP) is PB1
  #define QUIET_TIMER0 0
#else
  #error "jsasic_peer is for the AVR Uno/Nano (ATmega328P), Mega 2560 and Leonardo/Micro (ATmega32U4): see README.md for other boards"
#endif
// ================================================================================================

// What the bring-up layers send and expect. host/test_peer.py checks HELLO, I2C_TARGET_VALUES and
// SPI_TARGET_REPLY against host/bringup.py.
static const char HELLO[] PROGMEM = "Hello from the JS-ASIC engine\r\n";   // layer_uart_tx's text
static const uint8_t I2C_TARGET_VALUES[] = {0x68, 0xA5};                 // i2c-target-read serves
static const uint8_t SPI_TARGET_REPLY[] = {0x5E, 0xA5, 0x3C, 0x81};      // spi-target's MISO
static const uint8_t UART_BYTES[] = {0x4A, 0x53, 0x00, 0xFF};            // fpga/sim's UART sender
static const uint8_t WRONG_BYTES[] = {0x99, 0x98};                       // fpga/sim's write to 0x5B
static const uint8_t WRITE_BYTES[] = {0x12, 0x34};                       // then to 0x5A
static const uint8_t SPI_FRAME[] = {0x9F, 0x01, 0x80, 0x7E};             // fpga/sim's SPI controller
static const uint8_t JEDEC_READ[] = {0x9F, 0x00, 0x00, 0x00};            // spi-jedec's frame
static const uint8_t FLASH_REPLY[8] = {0xFF, 0xEF, 0x40, 0x18,           // MISO let go, then a
                                       0xFF, 0xFF, 0xFF, 0xFF};          // W25Q128's JEDEC ID
static const uint8_t CHIP_ADDR = 0x5A, EEPROM_ADDR = 0x50, TARGET_REG = 0x0F, EEPROM_REG = 0x10;

static const uint32_t USB_BAUD = 115200;
static const uint32_t CHIP_BAUD = 115200;                     // the library UART, 347 clk at 40 MHz
static const uint16_t BIT_TICKS = (F_CPU + CHIP_BAUD / 2) / CHIP_BAUD;  // Timer1 ticks a bit: 139
static const uint16_t TICKS_PER_US = F_CPU / 1000000;
static const uint8_t IDLE_OVF = F_CPU / 2 / 65536;            // 0.5 s of Timer1 overflows
static const uint8_t EDGE_FIX = 8;            // ticks: about half the polled receiver's edge loop
static const uint8_t SPI_HALF_US = 5;         // monitor-spi's bit-banged SCK: about 100 kHz
static const uint8_t I2C_HALF_US = 5;         // monitor-i2c's bit-banged SCL: about 90 kHz
static const uint8_t SETTLE_MS = 20;          // idle levels on the wire before a first transaction
static const uint16_t PULSE_US[4] = {1, 10, 100, 1000};
static const uint16_t PULSE_PERIOD_US = 4000; // one high pulse per period, all widths in 16 ms
static const uint16_t LATENCY_US[3] = {50, 200, 1000};  // latency's answers, in turn: bringup.py's LATENCY_US

// The modes: key, id, name, one-shot, what. host/peer.py's MODES must match (test_peer.py checks).
#define MODES(ROW) \
  ROW('t', UART_TX,       "uart-tx",         0, "for uart-tx: receive the chip's text on RX, 115200 8N1") \
  ROW('r', UART_RX,       "uart-rx",         1, "for uart-rx: send 4A 53 00 FF on TX, 115200 8N1") \
  ROW('e', I2C_EEPROM,    "i2c-eeprom",      0, "for i2c-read: an I2C EEPROM at 0x50, byte i = C3 xor i") \
  ROW('f', SPI_FLASH,     "spi-flash",       0, "for spi-jedec: an SPI flash, mode 0, JEDEC ID EF 40 18") \
  ROW('w', I2C_CTL_WRITE, "i2c-ctl-write",   1, "for i2c-target: write 99 98 to 0x5B (no ACK), then 12 34 to 0x5A") \
  ROW('g', I2C_CTL_READ,  "i2c-ctl-read",    1, "for i2c-target-read: read 2 bytes of register 0F from 0x5A, want 68 A5") \
  ROW('s', SPI_CTL,       "spi-ctl",         1, "for spi-target: one frame 9F 01 80 7E, mode 0, 1 MHz, want MISO 5E A5 3C 81") \
  ROW('u', MON_UART,      "monitor-uart",    1, "for monitor --link uart: send 4A 53 00 FF") \
  ROW('m', MON_SPI,       "monitor-spi",     1, "for monitor --link spi: both ends of a JEDEC ID read, bit-banged") \
  ROW('i', MON_I2C,       "monitor-i2c",     1, "for monitor --link i2c: both ends of an EEPROM register read, bit-banged") \
  ROW('M', MON_SPI_DEV,   "monitor-spi-dev", 1, "for monitor --link spi: read a real SPI flash's JEDEC ID") \
  ROW('I', MON_I2C_DEV,   "monitor-i2c-dev", 1, "for monitor --link i2c: read 2 bytes of register 10 of a real EEPROM at 0x50") \
  ROW('p', PULSE,         "pulse",           0, "for MEASURE (F9): high pulses of 1, 10, 100, 1000 us on TX, one per 4 ms") \
  ROW('l', LATENCY,       "latency",         0, "for measure-latency (F9): answer each rise on SCK with CS high 50, 200, 1000 us later in turn") \
  ROW('x', IDLE,          "idle",            0, "release every pin")

#define ROW_ENUM(key, id, name, once, what) M_##id,
enum Mode : uint8_t { M_NONE, MODES(ROW_ENUM) M_COUNT };
#undef ROW_ENUM

struct FastPin {                  // a pin as its port registers, for timed code
  volatile uint8_t *in, *out, *ddr;
  uint8_t mask;
};

static uint8_t cur_mode = M_IDLE;
static bool spi_on, wire_on;
#ifdef CHIP_SERIAL
static bool chip_serial_on;
static uint32_t rx_last;
#endif
static uint8_t rx_buf[96];        // uart-tx: one message
static uint8_t rx_n;
static volatile uint8_t ee_reg, ee_events, ee_wlen;
static volatile uint8_t ee_wdata[4];
static bool cs_seen_high;         // spi-flash: frames start only after CS has been high
static uint8_t pulse_k;
static FastPin bb_sda, bb_scl;    // monitor-i2c
static bool bb_ok;

enum { EE_REG = 1, EE_READ = 2, EE_WRITE = 4 };

// ------------------------------------------------------------------------------- the mode table
static uint8_t mode_for_key(char c) {
  switch (c) {
#define ROW_KEY(key, id, name, once, what) case key: return M_##id;
    MODES(ROW_KEY)
#undef ROW_KEY
    default: return M_NONE;
  }
}

static const __FlashStringHelper *mode_name(uint8_t m) {
  switch (m) {
#define ROW_NAME(key, id, name, once, what) case M_##id: return F(name);
    MODES(ROW_NAME)
#undef ROW_NAME
    default: return F("none");
  }
}

static bool one_shot(uint8_t m) {
  switch (m) {
#define ROW_ONCE(key, id, name, once, what) case M_##id: return once;
    MODES(ROW_ONCE)
#undef ROW_ONCE
    default: return false;
  }
}

// ------------------------------------------------------------------------------------- printing
static void print_hex(const __FlashStringHelper *kind, const __FlashStringHelper *label,
                      const uint8_t *p, uint8_t n) {
  Serial.print(kind);
  if (label) {
    Serial.print(' ');
    Serial.print(label);
    Serial.print(':');
  }
  for (uint8_t i = 0; i < n; i++) {
    Serial.print(' ');
    if (p[i] < 0x10) Serial.print('0');
    Serial.print(p[i], HEX);
  }
  Serial.println();
}

// "INFO bringup.py should print: saw ['0x4a', ...]", as Python's hex() writes the words
static void info_monitor_sees(const uint16_t *w, uint8_t n) {
  Serial.print(F("INFO bringup.py monitor should print: saw ["));
  for (uint8_t i = 0; i < n; i++) {
    if (i) Serial.print(F(", "));
    Serial.print(F("'0x"));
    bool lead = true;
    for (int8_t s = 12; s >= 0; s -= 4) {
      uint8_t d = (w[i] >> s) & 0xF;
      if (lead && d == 0 && s) continue;
      lead = false;
      Serial.print((char)(d < 10 ? '0' + d : 'a' + d - 10));
    }
    Serial.print('\'');
  }
  Serial.println(']');
}

static void print_ready() {
  Serial.print(F("READY jsasic_peer "));
  Serial.print(PEER_VERSION);
  Serial.print(F(" board=" BOARD_NAME " f_cpu="));
  Serial.println(F_CPU);
}

static void print_menu() {
  Serial.print(F("INFO pins rx="));
  Serial.print(PIN_RX);
  Serial.print(F(" tx="));
  Serial.print(PIN_TX);
  Serial.print(F(" cs="));
  Serial.print(PIN_CS);
  Serial.print(F(" ss="));
  Serial.print(SS);
  Serial.print(F(" mosi="));
  Serial.print(MOSI);
  Serial.print(F(" miso="));
  Serial.print(MISO);
  Serial.print(F(" sck="));
  Serial.print(SCK);
  Serial.print(F(" sda="));
  Serial.print(SDA);
  Serial.print(F(" scl="));
  Serial.println(SCL);
#define ROW_MENU(key, id, name, once, what) \
  Serial.print(F("INFO ")); Serial.print(key); Serial.println(F(" " name " - " what));
  MODES(ROW_MENU)
#undef ROW_MENU
  Serial.println(F("INFO ? this menu, v the READY line"));
}

// ------------------------------------------------------------------------------ pins and timers
static FastPin fast_pin(uint8_t pin) {
  uint8_t port = digitalPinToPort(pin);
  FastPin p;
  p.in = portInputRegister(port);
  p.out = portOutputRegister(port);
  p.ddr = portModeRegister(port);
  p.mask = digitalPinToBitMask(pin);
  return p;
}

static inline bool fp_read(const FastPin &p) { return *p.in & p.mask; }

static inline void fp_write(const FastPin &p, bool high) {
  uint8_t s = SREG;
  cli();
  if (high) *p.out |= p.mask; else *p.out &= ~p.mask;
  SREG = s;
}

static inline void fp_od(const FastPin &p, bool high) {   // open drain: the PORT bit stays 0
  uint8_t s = SREG;
  cli();
  if (high) *p.ddr &= ~p.mask; else *p.ddr |= p.mask;
  SREG = s;
}

static void pin_out(uint8_t pin, uint8_t level) {
  digitalWrite(pin, level);
  pinMode(pin, OUTPUT);
}

static void timer1_free_run() {   // Timer1 counts F_CPU ticks, 0 to 65535: the timed code's clock
  TCCR1B = 0;
  TCCR1A = 0;                     // normal mode, OC1x pins disconnected
  TIMSK1 = 0;
  TCNT1 = 0;
  TCCR1B = _BV(CS10);
}

static inline void wait_until(uint16_t t) {
  while ((int16_t)(TCNT1 - t) < 0) {}
}

static void timer0_irq(bool on) {
#if QUIET_TIMER0
  if (on) TIMSK0 |= _BV(TOIE0); else TIMSK0 &= ~_BV(TOIE0);
#else
  (void)on;
#endif
}

static void release_all() {       // every peripheral off, every pin an input without pull-up
  if (spi_on) {
    SPI.end();
    spi_on = false;
  }
  SPCR = 0;                       // spi-flash's peripheral too
  if (wire_on) {
    Wire.end();
    wire_on = false;
  }
#ifdef CHIP_SERIAL
  if (chip_serial_on) {
    CHIP_SERIAL.end();
    chip_serial_on = false;
  }
#endif
  timer1_free_run();
  timer0_irq(true);
  const uint8_t pins[] = {PIN_RX, PIN_TX, PIN_CS, MOSI, MISO, SCK, SDA, SCL};
  for (uint8_t i = 0; i < sizeof pins; i++) pinMode(pins[i], INPUT);
}

// ------------------------------------------------------------------------------------ UART
// This board's UART to the chip on PIN_TX, made by Timer1's output compare (OC1A): the timer
// sets or clears the pin itself when TCNT1 reaches each bit's edge, so every edge lands on its
// tick, rising or falling, whatever the code did before it. The chip checks a frame's edges to
// 2 % (CHK); the bit-banged loop this replaced wrote each bit after the work before it, which
// ended every start bit 0.28 bit early, and a 0 three cycles after a 1 (12-13, on the board).
// 8N1, back to back, at F_CPU / BIT_TICKS (115108 baud at 16 MHz, 0.14 % from the chip's 115274).
static void uart_line_begin() {           // uart-rx's and monitor-uart's line: OC1A, idle high
  FastPin tx = fast_pin(PIN_TX);
  *tx.out |= tx.mask;                     // the port's level too, high, for when OC1A lets go
  TCCR1A = _BV(COM1A1) | _BV(COM1A0);     // set on a match...
  TCCR1C = _BV(FOC1A);                    // ...forced now, while the pin is still an input
  *tx.ddr |= tx.mask;                     // the pin follows OC1A: high
}

static void uart_send(const uint8_t *p, uint8_t n) {
  uint8_t sreg = SREG;
  cli();
  uint16_t t = TCNT1 + BIT_TICKS;         // the start bit's edge, an idle bit from now
  for (uint8_t i = 0; i < n; i++) {
    uint16_t frame = (uint16_t)p[i] << 1 | 0x200;     // start 0, 8 data bits LSB first, stop 1
    for (uint8_t b = 0; b < 10; b++) {
      TCCR1A = (frame & 1) ? _BV(COM1A1) | _BV(COM1A0) : _BV(COM1A1);   // set or clear...
      OCR1A = t;                                                       // ...at tick t
      TIFR1 = _BV(OCF1A);
      while (!(TIFR1 & _BV(OCF1A))) {}
      frame >>= 1;
      t += BIT_TICKS;
    }
  }
  wait_until(t);                          // the last stop bit's whole length
  TCCR1A = _BV(COM1A1) | _BV(COM1A0);     // idle: OC1A stays 1
  SREG = sreg;
}

static void report_uart_text(uint8_t n, uint8_t bad_stop) {
  print_hex(F("GOT"), NULL, rx_buf, n);
  Serial.print(F("INFO text \""));
  for (uint8_t i = 0; i < n; i++) {
    char c = rx_buf[i];
    if (c == '\r') Serial.print(F("\\r"));
    else if (c == '\n') Serial.print(F("\\n"));
    else if (c >= 0x20 && c < 0x7F) Serial.print(c);
    else Serial.print('.');
  }
  Serial.println('"');
  if (bad_stop) {
    Serial.print(F("ERR byte "));
    Serial.print(bad_stop - 1);
    Serial.println(F(": its stop bit read 0 (a framing error)"));
  }
  if (n == sizeof HELLO - 1 && memcmp_P(rx_buf, HELLO, n) == 0)
    Serial.println(F("OK the chip's text, every byte"));
  else
    Serial.println(F("ERR want the 31 bytes \"Hello from the JS-ASIC engine\\r\\n\""));
  Serial.flush();
}

#ifdef CHIP_SERIAL
static void uart_tx_begin() {
  CHIP_SERIAL.begin(CHIP_BAUD);   // 117647 baud at 16 MHz: 2.1 % fast, inside the AVR's margin
  pin_out(PIN_TX, HIGH);          // JB1 idles high through its divider while the chip has released
                                  // it (bringup.py reloads it between runs); its 2 kOhm leg would
                                  // pull it low, which RX1 reads as a 0x00 byte
  chip_serial_on = true;
  while (CHIP_SERIAL.available()) CHIP_SERIAL.read();
  rx_n = 0;
  Serial.print(F("INFO listening on RX1 (pin "));
  Serial.print(PIN_RX);
  Serial.println(F(") for the chip's text, 115200 8N1"));
}

static void poll_uart_tx() {
  while (CHIP_SERIAL.available()) {
    uint8_t b = CHIP_SERIAL.read();
    if (rx_n < sizeof rx_buf) rx_buf[rx_n++] = b;
    rx_last = millis();
    if (b == '\n' || rx_n == sizeof rx_buf) {
      report_uart_text(rx_n, 0);
      rx_n = 0;
      return;
    }
  }
  if (rx_n && millis() - rx_last > 500) {
    report_uart_text(rx_n, 0);
    rx_n = 0;
  }
}
#else
// No spare hardware UART: a polled receiver with interrupts off, timed by Timer1. It takes bytes
// until '\n', a full buffer or 0.5 s of quiet after the first, then returns their count; -1 if a
// byte from the PC came first (it waits in UDR0 until interrupts are back on). *bad_stop is the
// first byte whose stop bit read 0, counted from 1; 0 if none.
static int16_t uart_capture(uint8_t *buf, uint8_t cap, uint8_t *bad_stop) {
  FastPin rx = fast_pin(PIN_RX);
  uint8_t n = 0;
  *bad_stop = 0;
  uint8_t sreg = SREG;
  cli();
  for (;;) {
    bool idle = false;            // a start bit is a fall after the line has been high
    uint8_t ovf = 0;
    TIFR1 = _BV(TOV1);
    for (;;) {
      if (fp_read(rx)) idle = true;
      else if (idle) break;
      if (UCSR0A & _BV(RXC0)) {
        SREG = sreg;
        return n ? n : -1;
      }
      if (TIFR1 & _BV(TOV1)) {
        TIFR1 = _BV(TOV1);
        if (n && ++ovf >= IDLE_OVF) {
          SREG = sreg;
          return n;
        }
      }
    }
    uint16_t t = TCNT1 - EDGE_FIX + BIT_TICKS / 2;   // the middle of the start bit
    wait_until(t);
    if (fp_read(rx)) continue;                       // a glitch, not a start bit
    uint8_t v = 0;
    for (uint8_t i = 0; i < 8; i++) {
      t += BIT_TICKS;
      wait_until(t);
      v >>= 1;
      if (fp_read(rx)) v |= 0x80;
    }
    t += BIT_TICKS;
    wait_until(t);
    if (!fp_read(rx) && !*bad_stop) *bad_stop = n + 1;
    buf[n++] = v;
    if (v == '\n' || n >= cap) {
      SREG = sreg;
      return n;
    }
  }
}

static void uart_tx_begin() {
  pin_out(PIN_TX, HIGH);          // JB1 idles high through its divider (above)
  Serial.print(F("INFO listening on pin "));
  Serial.print(PIN_RX);
  Serial.println(F(" for the chip's text, 115200 8N1, polled: any key stops it"));
}

static void poll_uart_tx() {
  uint8_t bad;
  if (Serial.available()) return;   // a key already buffered: loop() takes it first
  Serial.flush();
  int16_t n = uart_capture(rx_buf, sizeof rx_buf, &bad);
  if (n > 0) report_uart_text(n, bad);
}
#endif

// ------------------------------------------------------------------------- I2C target: EEPROM
static uint8_t eeprom_byte(uint8_t i) { return 0xC3 ^ (i & 63); }   // fpga/sim's 64-byte EEPROM

static void ee_receive(int n) {   // Wire's ISR: the register number, and any data after it
  if (n < 1) return;
  ee_reg = Wire.read();
  uint8_t k = 0;
  while (Wire.available()) {
    uint8_t b = Wire.read();
    if (k < sizeof ee_wdata) ee_wdata[k++] = b;
  }
  ee_wlen = k;
  ee_events |= k ? EE_WRITE : EE_REG;
}

static void ee_request() {        // Wire's ISR: serve from the register on; the reader NACKs
  uint8_t out[8];
  for (uint8_t i = 0; i < sizeof out; i++) out[i] = eeprom_byte(ee_reg + i);
  Wire.write(out, sizeof out);
  ee_events |= EE_READ;
}

static void check_i2c_lines() {
  if (!digitalRead(SDA) || !digitalRead(SCL))
    Serial.println(F("ERR SDA or SCL reads 0: pull-ups to 3.3 V missing, or the bus is held low"));
}

static void wire_begin(uint8_t own_addr) {   // own_addr 0: controller only
  if (own_addr) Wire.begin(own_addr); else Wire.begin();
  TWAR = own_addr << 1;           // Wire.begin() keeps a target address from before
  Wire.setClock(100000);
#if defined(WIRE_HAS_TIMEOUT)
  Wire.setWireTimeout(25000, true);
#endif
  digitalWrite(SDA, LOW);         // Wire.begin() turned the internal pull-ups (to 5 V) on: off
  digitalWrite(SCL, LOW);
  wire_on = true;
  check_i2c_lines();
}

static void i2c_eeprom_begin() {
  ee_events = 0;
  wire_begin(EEPROM_ADDR);
  Wire.onReceive(ee_receive);
  Wire.onRequest(ee_request);
  Serial.println(F("INFO I2C target at 0x50; a read gets C3 xor register, on up (SENT lists 4)"));
}

static void poll_i2c_eeprom() {
  uint8_t s = SREG;
  cli();
  uint8_t ev = ee_events, reg = ee_reg, k = ee_wlen;
  uint8_t w[sizeof ee_wdata];
  for (uint8_t i = 0; i < sizeof w; i++) w[i] = ee_wdata[i];
  ee_events = 0;
  SREG = s;
  if (ev & EE_REG) print_hex(F("GOT"), F("reg"), &reg, 1);
  if (ev & EE_WRITE) {
    print_hex(F("GOT"), F("reg"), &reg, 1);
    print_hex(F("GOT"), F("write"), w, k);
    Serial.println(F("INFO a register write: this EEPROM keeps no data, as fpga/sim's"));
  }
  if (ev & EE_READ) {
    uint8_t out[4];
    for (uint8_t i = 0; i < sizeof out; i++) out[i] = eeprom_byte(reg + i);
    print_hex(F("SENT"), F("offered"), out, sizeof out);
  }
}

// ------------------------------------------------------------- I2C controller (Wire, 100 kHz)
static void print_wire_error(uint8_t addr, uint8_t e) {
  Serial.print(F("ERR 0x"));
  Serial.print(addr, HEX);
  Serial.print(F(": "));
  switch (e) {
    case 1: Serial.println(F("data too long")); break;
    case 2: Serial.println(F("address not acknowledged")); break;
    case 3: Serial.println(F("data not acknowledged")); break;
    case 5: Serial.println(F("timeout: SCL or SDA held low")); break;
    default: Serial.print(F("bus error ")); Serial.println(e); break;
  }
}

static uint8_t i2c_write(uint8_t addr, const uint8_t *p, uint8_t n) {
  Wire.beginTransmission(addr);
  Wire.write(p, n);
  return Wire.endTransmission();
}

// A register read with a repeated START, printed once the bus is free. Returns the bytes read.
static uint8_t i2c_reg_read(uint8_t addr, uint8_t reg, uint8_t *buf, uint8_t n) {
  Wire.beginTransmission(addr);
  Wire.write(reg);
  uint8_t e = Wire.endTransmission(false);   // no STOP: the read starts with a repeated START
  uint8_t k = 0;
  if (e == 0) {
    Wire.requestFrom(addr, n);
    while (Wire.available() && k < n) buf[k++] = Wire.read();
  }
  if (e) {
    print_wire_error(addr, e);
    return 0;
  }
  print_hex(F("SENT"), F("reg"), &reg, 1);
  print_hex(F("GOT"), NULL, buf, k);
  if (k < n) {
    Serial.print(F("ERR 0x"));
    Serial.print(addr, HEX);
    Serial.print(F(" gave "));
    Serial.print(k);
    Serial.print(F(" of "));
    Serial.print(n);
    Serial.println(F(" bytes"));
  }
  return k;
}

static void fire_i2c_ctl_write() {
  uint8_t e = i2c_write(CHIP_ADDR + 1, WRONG_BYTES, sizeof WRONG_BYTES);
  if (e == 2) Serial.println(F("OK 0x5B not acknowledged: the chip answers its own address only"));
  else if (e == 0) Serial.println(F("ERR 0x5B acknowledged: something answers an address not the chip's"));
  else print_wire_error(CHIP_ADDR + 1, e);
  delay(2);
  e = i2c_write(CHIP_ADDR, WRITE_BYTES, sizeof WRITE_BYTES);
  if (e) {
    print_wire_error(CHIP_ADDR, e);
    return;
  }
  print_hex(F("SENT"), NULL, WRITE_BYTES, sizeof WRITE_BYTES);
  Serial.println(F("OK 0x5A acknowledged its address and both bytes"));
}

static void fire_i2c_ctl_read() {
  uint8_t buf[sizeof I2C_TARGET_VALUES];
  if (i2c_reg_read(CHIP_ADDR, TARGET_REG, buf, sizeof buf) < sizeof buf) return;
  if (memcmp(buf, I2C_TARGET_VALUES, sizeof buf) == 0) Serial.println(F("OK the chip served 68 A5"));
  else Serial.println(F("ERR want 68 A5"));
}

static void fire_mon_i2c_dev() {
  uint8_t buf[2];
  if (i2c_reg_read(EEPROM_ADDR, EEPROM_REG, buf, sizeof buf) < sizeof buf) return;
  Serial.println(F("OK the EEPROM at 0x50 answered"));
  uint16_t w[3] = {EEPROM_REG, buf[0], buf[1]};
  info_monitor_sees(w, 3);
}

// ------------------------------------------------------------------- SPI controller (hardware)
static void spi_controller_begin() {
  pin_out(PIN_CS, HIGH);
  SPI.begin();
  spi_on = true;
}

static void spi_frame(const uint8_t *out, uint8_t *in, uint8_t n) {   // one CS frame, mode 0, 1 MHz
  SPI.beginTransaction(SPISettings(1000000, MSBFIRST, SPI_MODE0));
  digitalWrite(PIN_CS, LOW);
  delayMicroseconds(10);
  for (uint8_t i = 0; i < n; i++) in[i] = SPI.transfer(out[i]);
  delayMicroseconds(10);
  digitalWrite(PIN_CS, HIGH);
  SPI.endTransaction();
}

static void fire_spi_ctl() {
  uint8_t in[sizeof SPI_FRAME];
  spi_frame(SPI_FRAME, in, sizeof in);
  print_hex(F("SENT"), F("mosi"), SPI_FRAME, sizeof SPI_FRAME);
  print_hex(F("GOT"), F("miso"), in, sizeof in);
  if (memcmp(in, SPI_TARGET_REPLY, sizeof in) == 0) Serial.println(F("OK MISO carried the chip's reply"));
  else Serial.println(F("ERR want MISO 5E A5 3C 81"));
}

static void fire_mon_spi_dev() {
  uint8_t in[sizeof JEDEC_READ];
  spi_frame(JEDEC_READ, in, sizeof in);
  print_hex(F("SENT"), F("mosi"), JEDEC_READ, sizeof JEDEC_READ);
  print_hex(F("GOT"), F("miso"), in, sizeof in);
  if (in[1] == 0x00 || in[1] == 0xFF) {
    Serial.println(F("ERR no flash answered: its manufacturer byte is 00 or FF"));
    return;
  }
  Serial.println(F("OK a flash answered"));
  uint16_t w[sizeof in];
  for (uint8_t i = 0; i < sizeof in; i++) w[i] = (uint16_t)in[i] << 8 | JEDEC_READ[i];
  info_monitor_sees(w, sizeof in);
}

// -------------------------------------------------------------------- SPI peripheral: a flash
// The AVR's SPI sends from a single buffer, so each reply byte has to be written to SPDR between
// one byte's last SCK edge and the next one's first: one SCK period when the chip's SCK runs
// back to back (1 us at spi-jedec's 1 MHz, 16 cycles at 16 MHz). The replies are fixed (MISO let
// go, then the ID), so nothing is decoded in that window, and the loop runs with interrupts off.
// A reload that misses sets WCOL: the byte then goes out as the MOSI byte before it.
static void spi_clear_flags() {   // reading SPSR, then SPDR, clears SPIF and WCOL
  uint8_t junk = SPSR;
  junk = SPDR;
  (void)junk;
}

static void flash_frame() {
  uint8_t got[8];
  uint8_t n = 0, late = 0;
  uint8_t sreg = SREG;
  cli();
  for (;;) {
    uint8_t next = FLASH_REPLY[(n + 1) & 7];
    while (!(SPSR & _BV(SPIF))) {
      if (SS_PINREG & _BV(SS_BIT)) goto frame_end;   // CS rose: the frame is over
    }
    SPDR = next;                  // first: its deadline is the next byte's first SCK edge
    if ((SPSR & _BV(WCOL)) && !late) late = n + 1;
    uint8_t b = SPDR;
    if (n < sizeof got) got[n] = b;
    if (n < 255) n++;
  }
frame_end:
  spi_clear_flags();
  SPDR = FLASH_REPLY[0];          // CS is high: no transfer, so no collision
  SREG = sreg;
  uint8_t k = n < sizeof got ? n : sizeof got;
  print_hex(F("GOT"), F("mosi"), got, k);
  print_hex(F("SENT"), F("miso"), FLASH_REPLY, k);
  if (late) {
    Serial.print(F("ERR the reply for byte "));
    Serial.print(late);
    Serial.println(F(" was loaded late (WCOL): it went out as the MOSI byte before it; SCK too fast for this AVR (README)"));
  } else if (n == 4 && got[0] == 0x9F) {
    Serial.println(F("OK answered the JEDEC ID command with EF 40 18"));
  } else {
    Serial.println(F("ERR want a 4-byte frame starting 9F"));
  }
  Serial.flush();
}

static void spi_flash_begin() {
  pinMode(MISO, OUTPUT);          // through a divider to JB pin 4
  SPCR = _BV(SPE);                // peripheral, mode 0, MSB first; SS, SCK and MOSI are inputs
  spi_clear_flags();
  SPDR = FLASH_REPLY[0];
  timer0_irq(false);
  cs_seen_high = SS_PINREG & _BV(SS_BIT);
  Serial.println(F("INFO SPI flash: SS, SCK, MOSI from JB pins 1-3, MISO to JB pin 4; ID EF 40 18"));
  if (!cs_seen_high) Serial.println(F("ERR CS (JB pin 1) reads 0: frames start once it has been 1"));
}

static void poll_spi_flash() {
  if (SS_PINREG & _BV(SS_BIT)) cs_seen_high = true;
  else if (cs_seen_high) flash_frame();
}

// ------------------------------------------------------- monitor-spi: both ends, bit-banged
static void mon_spi_begin() {
  pin_out(PIN_CS, HIGH);
  pin_out(SCK, LOW);
  pin_out(MOSI, HIGH);
  pin_out(MISO, HIGH);            // a flash lets MISO go: the pull-up's 1
}

static void fire_mon_spi() {      // a controller reads a flash's JEDEC ID, mode 0: one program plays both
  FastPin cs = fast_pin(PIN_CS), sck = fast_pin(SCK), mo = fast_pin(MOSI), mi = fast_pin(MISO);
  fp_write(cs, false);
  delayMicroseconds(SPI_HALF_US);
  for (uint8_t i = 0; i < sizeof JEDEC_READ; i++) {
    for (int8_t b = 7; b >= 0; b--) {
      fp_write(mo, JEDEC_READ[i] >> b & 1);
      fp_write(mi, FLASH_REPLY[i] >> b & 1);
      delayMicroseconds(SPI_HALF_US);
      fp_write(sck, true);        // both ends sample here
      delayMicroseconds(SPI_HALF_US);
      fp_write(sck, false);
    }
  }
  delayMicroseconds(SPI_HALF_US);
  fp_write(mo, true);
  fp_write(mi, true);
  fp_write(cs, true);
  print_hex(F("SENT"), F("mosi"), JEDEC_READ, sizeof JEDEC_READ);
  print_hex(F("SENT"), F("miso"), FLASH_REPLY, sizeof JEDEC_READ);
  uint16_t w[sizeof JEDEC_READ];
  for (uint8_t i = 0; i < sizeof JEDEC_READ; i++) w[i] = (uint16_t)FLASH_REPLY[i] << 8 | JEDEC_READ[i];
  info_monitor_sees(w, sizeof JEDEC_READ);
}

// ------------------------------------------------------- monitor-i2c: both ends, bit-banged
static void bb_scl_up() {         // let SCL go, wait for it to read 1
  fp_od(bb_scl, true);
  for (uint16_t i = 0; i < 1000 && !fp_read(bb_scl); i++) delayMicroseconds(1);
  if (!fp_read(bb_scl)) bb_ok = false;
}

static void bb_bit(bool b) {      // SCL is low before and after
  delayMicroseconds(1);           // SDA moves 1 us after SCL fell
  fp_od(bb_sda, b);
  delayMicroseconds(I2C_HALF_US - 1);
  bb_scl_up();
  delayMicroseconds(I2C_HALF_US);
  fp_od(bb_scl, false);
}

static void bb_byte(uint8_t v, bool ack) {
  for (int8_t i = 7; i >= 0; i--) bb_bit(v >> i & 1);
  bb_bit(!ack);                   // the ninth clock: 0 is ACK
}

static void bb_start(bool repeated) {
  if (repeated) {                 // SCL is low: SDA up, then SCL up
    delayMicroseconds(1);
    fp_od(bb_sda, true);
    delayMicroseconds(I2C_HALF_US - 1);
    bb_scl_up();
    delayMicroseconds(I2C_HALF_US);
  }
  fp_od(bb_sda, false);           // SDA falls while SCL is high
  delayMicroseconds(I2C_HALF_US);
  fp_od(bb_scl, false);
}

static void bb_stop() {           // SCL is low
  delayMicroseconds(1);
  fp_od(bb_sda, false);
  delayMicroseconds(I2C_HALF_US - 1);
  bb_scl_up();
  delayMicroseconds(I2C_HALF_US);
  fp_od(bb_sda, true);            // SDA rises while SCL is high
}

static void mon_i2c_begin() {     // TWI off (release_all): SDA and SCL are plain inputs, PORT 0
  bb_sda = fast_pin(SDA);
  bb_scl = fast_pin(SCL);
  check_i2c_lines();
}

static void fire_mon_i2c() {      // a controller reads 2 bytes of register 10 from an EEPROM at 0x50
  if (!fp_read(bb_sda) || !fp_read(bb_scl)) {
    Serial.println(F("ERR SDA or SCL reads 0: pull-ups to 3.3 V missing, or the bus is held low"));
    return;
  }
  bb_ok = true;
  uint8_t d0 = eeprom_byte(EEPROM_REG), d1 = eeprom_byte(EEPROM_REG + 1);
  bb_start(false);
  bb_byte(EEPROM_ADDR << 1, true);        // the controller: the address with W; the EEPROM ACKs
  bb_byte(EEPROM_REG, true);              // the register; ACK
  bb_start(true);
  bb_byte(EEPROM_ADDR << 1 | 1, true);    // the address with R; ACK
  bb_byte(d0, true);                      // the EEPROM's bytes: the controller ACKs the first
  bb_byte(d1, false);                     // and NACKs the last
  bb_stop();
  const uint8_t ctl[] = {EEPROM_ADDR << 1, EEPROM_REG, EEPROM_ADDR << 1 | 1}, tgt[] = {d0, d1};
  print_hex(F("SENT"), F("ctl"), ctl, sizeof ctl);
  print_hex(F("SENT"), F("tgt"), tgt, sizeof tgt);
  if (!bb_ok) Serial.println(F("ERR SCL stayed 0 after it was let go: pull-up missing?"));
  uint16_t w[3] = {EEPROM_REG, d0, d1};
  info_monitor_sees(w, 3);
}

// -------------------------------------------------------------------------- pulse (MEASURE)
// Timer1 in fast PWM (mode 14, TOP = ICR1), OC1A non-inverted: high from BOTTOM for OCR1A + 1
// ticks, then low to TOP (bringup.py measure times high pulses on a line that idles low). OCR1A is double-buffered, so a new width starts cleanly at the next period;
// the widths are exact in timer ticks (62.5 ns at 16 MHz), as good as the board's clock.
static uint16_t us_ticks(uint16_t us) { return us * TICKS_PER_US; }   // up to 4095 us at 16 MHz

static void pulse_begin() {
  pin_out(PIN_TX, LOW);
  TCCR1B = 0;
  TCCR1A = _BV(COM1A1);                    // normal mode, clear OC1A on match...
  TCCR1C = _BV(FOC1A);                     // ...forced now: OC1A starts at 0, the idle level
  ICR1 = us_ticks(PULSE_PERIOD_US) - 1;
  OCR1A = us_ticks(PULSE_US[0]) - 1;
  TCNT1 = ICR1 - 16;                       // BOTTOM, the first pulse's start, comes 1 us on
  TCCR1A = _BV(COM1A1) | _BV(WGM11);
  TCCR1B = _BV(WGM13) | _BV(WGM12) | _BV(CS10);
  TIFR1 = _BV(TOV1);
  pulse_k = 1;
  Serial.print(F("INFO high pulses of 1, 10, 100, 1000 us in turn, one each 4000 us, idle low, on pin "));
  Serial.println(PIN_TX);
}

// latency: the chip raises a request on SCK; this board answers with CS high LATENCY_US[k] later,
// k in turn, and lowers CS when the request ends. Interrupts stay off from the wait to the answer,
// and the wait polls SCK every few cycles, so an answer is late by a few of this board's cycles at
// most, under 1 % of 50 us. A wait gives up after about 8 ms and lets interrupts in, so keys
// and this board's own lines (sent by interrupt) still get through between requests.
static uint8_t latency_k;
static const uint8_t LATENCY_FIX = 14;     // cycles: the poll's exit, the switch and the CS write

static void latency_begin() {
  pin_out(PIN_CS, LOW);                    // the answer: low until a request
  pinMode(SCK, INPUT);                     // the request (the chip drives it through the divider)
  latency_k = 0;
  Serial.print(F("INFO answers a rise on pin "));
  Serial.print(SCK);
  Serial.print(F(" with pin "));
  Serial.print(PIN_CS);
  Serial.println(F(" high 50, 200, 1000 us later in turn"));
}

static bool latency_wait(bool high) {      // SCK at `high`; false after 2 Timer1 overflows
  uint8_t n = 2;
  TIFR1 = _BV(TOV1);
  while (((PINB & _BV(SCK_BIT)) != 0) != high) {
    if (TIFR1 & _BV(TOV1)) {
      TIFR1 = _BV(TOV1);
      if (--n == 0) return false;
    }
  }
  return true;
}

static void poll_latency() {
  FastPin cs = fast_pin(PIN_CS);
  uint8_t sreg = SREG;
  cli();
  while (latency_wait(true)) {             // each request in a row, interrupts off throughout
    switch (latency_k) {
      case 0: __builtin_avr_delay_cycles(50UL * (F_CPU / 1000000UL) - LATENCY_FIX); break;
      case 1: __builtin_avr_delay_cycles(200UL * (F_CPU / 1000000UL) - LATENCY_FIX); break;
      default: __builtin_avr_delay_cycles(1000UL * (F_CPU / 1000000UL) - LATENCY_FIX); break;
    }
    *cs.out |= cs.mask;
    latency_wait(false);
    *cs.out &= ~cs.mask;
    latency_k = latency_k == 2 ? 0 : latency_k + 1;
  }
  SREG = sreg;
}

static void poll_pulse() {
  if (TIFR1 & _BV(TOV1)) {                 // TOP: the width written now starts a period later
    TIFR1 = _BV(TOV1);
    OCR1A = us_ticks(PULSE_US[pulse_k]) - 1;
    pulse_k = (pulse_k + 1) & 3;
  }
}

// ------------------------------------------------------------------------------------- modes
static void setup_mode(uint8_t m) {
  release_all();
  cur_mode = m;
  switch (m) {
    case M_UART_TX: uart_tx_begin(); break;
    case M_UART_RX:
    case M_MON_UART: uart_line_begin(); break;         // UART idle
    case M_I2C_EEPROM: i2c_eeprom_begin(); break;
    case M_SPI_FLASH: spi_flash_begin(); break;
    case M_I2C_CTL_WRITE:
    case M_I2C_CTL_READ:
    case M_MON_I2C_DEV: wire_begin(0); break;
    case M_SPI_CTL:
    case M_MON_SPI_DEV: spi_controller_begin(); break;
    case M_MON_SPI: mon_spi_begin(); break;
    case M_MON_I2C: mon_i2c_begin(); break;
    case M_PULSE: pulse_begin(); break;
    case M_LATENCY: latency_begin(); break;
    default: break;
  }
}

static void fire(uint8_t m) {
  switch (m) {
    case M_UART_RX:
    case M_MON_UART: {
      uart_send(UART_BYTES, sizeof UART_BYTES);
      print_hex(F("SENT"), NULL, UART_BYTES, sizeof UART_BYTES);
      uint16_t w[sizeof UART_BYTES];
      for (uint8_t i = 0; i < sizeof UART_BYTES; i++) w[i] = UART_BYTES[i];
      if (m == M_MON_UART) info_monitor_sees(w, sizeof UART_BYTES);
      break;
    }
    case M_I2C_CTL_WRITE: fire_i2c_ctl_write(); break;
    case M_I2C_CTL_READ: fire_i2c_ctl_read(); break;
    case M_SPI_CTL: fire_spi_ctl(); break;
    case M_MON_SPI: fire_mon_spi(); break;
    case M_MON_I2C: fire_mon_i2c(); break;
    case M_MON_SPI_DEV: fire_mon_spi_dev(); break;
    case M_MON_I2C_DEV: fire_mon_i2c_dev(); break;
    default: break;
  }
  Serial.print(F("DONE "));
  Serial.println(mode_name(m));
}

static void pick_mode(uint8_t m) {
  Serial.print(F("MODE "));
  Serial.println(mode_name(m));
  if (m != cur_mode || !one_shot(m)) {
    setup_mode(m);
    if (one_shot(m)) delay(SETTLE_MS);
  }
  if (one_shot(m)) fire(m);
}

static void poll_mode() {
  switch (cur_mode) {
    case M_UART_TX: poll_uart_tx(); break;
    case M_I2C_EEPROM: poll_i2c_eeprom(); break;
    case M_SPI_FLASH: poll_spi_flash(); break;
    case M_PULSE: poll_pulse(); break;
    case M_LATENCY: poll_latency(); break;
    default: break;
  }
}

void setup() {
  Serial.begin(USB_BAUD);
  for (uint32_t t0 = millis(); !Serial && millis() - t0 < 3000;) {}   // the 32U4's USB serial
  release_all();
  print_ready();
}

void loop() {
  if (Serial.available()) {
    char c = Serial.read();
    if (c == '?') {
      print_ready();
      print_menu();
    } else if (c == 'v') {
      print_ready();
    } else if (c != '\r' && c != '\n' && c != ' ') {
      uint8_t m = mode_for_key(c);
      if (m == M_NONE) {
        Serial.print(F("ERR unknown command '"));
        Serial.print(c);
        Serial.println(F("': '?' lists them"));
      } else {
        pick_mode(m);
      }
    }
  }
  poll_mode();
}
