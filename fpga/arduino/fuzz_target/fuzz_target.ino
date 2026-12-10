// A device with a planted bug, for the chip's fuzz unit to find (demo step 13, against real
// firmware): `bringup.py campaign-external` fuzzes it from engine 0 over SPI with a ready line,
// the bus of toolchain/emu/fuzz/devices.py. This sketch is the same four state machines as there,
// so the chip's corpus can be checked with TableDevice.reached().
//
// Classic AVR boards (Uno, Nano, Mega 2560, Leonardo/Micro): the hardware SPI in peripheral mode.
// Uncompiled here (no Arduino toolchain on the verification machine): check it builds first.
//
// The bus, per frame (the chip is the controller, SPI mode 0, MSB first, SCK 1 MHz):
//   CS falls; then per message byte i (4 bytes): the chip sends the byte; the device steps its
//   state machine, loads the reply, and toggles RDY (rises for i even, falls for i odd); the chip
//   waits for that edge (its latency is a fingerprint token), then clocks the reply in. CS rises.
//   A device in a hang state never moves RDY again: the chip times out (1 ms), a hang, and
//   raises CS. CS rising always resets the device: state 0, RDY low.
//
// Pins (Basys 3 Pmod JB, 3.3 V, NOT 5 V tolerant):
//   JB1 (IO0) SCK  -> the board's SCK pin       JB2 (IO1) MOSI -> MOSI
//   JB3 (IO2) MISO <- MISO, through a divider    JB4 (IO3) CS   -> SS
//   JB7 (IO4) RDY  <- RDY_PIN, through a divider GND -- GND (JB5 or JB11)
//   A divider for a 5 V output into a 3.3 V input: 1.8 kOhm in series, 3.3 kOhm to GND.
//   The chip's 3.3 V outputs read as high on a 5 V AVR (VIH 0.6 Vcc = 3.0 V), with little margin.
//
// USB serial, 115200: 'u' unlock, 'l' leak, 'h' hang, 'm' magic (the device to be), '?' status.

#include <Arduino.h>

const uint8_t RDY_PIN = 9;
const uint8_t LEN = 4;

enum Dev : uint8_t { UNLOCK, LEAK, HANG, MAGIC };
Dev dev = UNLOCK;
const char *const NAMES[] = {"unlock", "leak", "hang", "magic"};

volatile uint8_t *cs_in, *rdy_out;
uint8_t cs_mask, rdy_mask;
uint32_t frames = 0, unlocked = 0, hangs = 0;

static inline bool cs_high() { return *cs_in & cs_mask; }
static inline void rdy(bool v) {
  if (v) *rdy_out |= rdy_mask;
  else *rdy_out &= ~rdy_mask;
}

// devices.py's _seq: match the key in order, restart on its first byte; `n` is the unlocked state
static uint8_t seq_step(uint8_t s, uint8_t b, const uint8_t *key, uint8_t n, bool stay) {
  if (stay && s == n) return n;
  if (s < n && b == key[s]) return s + 1;
  if (b == key[0]) return 1;
  return 0;
}

static const uint8_t KEY[] = {0xA5, 0x3C, 0x7E};

// The new state after byte b in state s; 0xFF marks a hang (the device stops).
static uint8_t step(uint8_t s, uint8_t b) {
  switch (dev) {
    case UNLOCK:
    case LEAK:
      return seq_step(s, b, KEY, 3, true);
    case HANG:
      if (s == 0) return b == 0x5A ? 1 : 0;
      if (s == 1) return b == 0xC3 ? 0xFF : (b == 0x5A ? 1 : 0);
      return 0;
    case MAGIC:
      if (s == 2) return 2;
      if (s == 0) return b == 0x4B ? 1 : 0;
      if (s == 1) return b == 0x1D ? 2 : 0;
      return 0;
  }
  return 0;
}

static uint8_t reply(uint8_t s) {
  switch (dev) {
    case UNLOCK: return s == 3 ? 0xE7 : s;          // progress shows in the reply
    case LEAK:   return s == 3 ? 0xE7 : 0;          // ... or only in RDY's latency
    case HANG:   return s == 1 ? 1 : 0;
    case MAGIC:  return s == 2 ? 0x99 : 0;          // no partial feedback: the control
  }
  return 0;
}

// leak: slower per matched byte, so RDY's latency leaks the progress. Each step lands well inside
// one of the chip's latency buckets (log2 of the wait in 25 ns cycles).
static void leak_delay(uint8_t s) {
  if (dev != LEAK) return;
  if (s == 1) delayMicroseconds(10);
  else if (s == 2) delayMicroseconds(30);
  else if (s == 3) delayMicroseconds(70);
}

void setup() {
  Serial.begin(115200);
  pinMode(SS, INPUT);
  pinMode(SCK, INPUT);
  pinMode(MOSI, INPUT);
  pinMode(MISO, OUTPUT);
  pinMode(RDY_PIN, OUTPUT);
  cs_in = portInputRegister(digitalPinToPort(SS));
  cs_mask = digitalPinToBitMask(SS);
  rdy_out = portOutputRegister(digitalPinToPort(RDY_PIN));
  rdy_mask = digitalPinToBitMask(RDY_PIN);
  rdy(false);
  SPCR = _BV(SPE);           // SPI on, peripheral (MSTR 0), mode 0, MSB first
  (void)SPSR;
  (void)SPDR;
  Serial.println(F("fuzz_target: u unlock, l leak, h hang, m magic, ? status"));
  Serial.print(F("MODE "));
  Serial.println(NAMES[dev]);
}

static void status() {
  Serial.print(F("MODE "));
  Serial.print(NAMES[dev]);
  Serial.print(F(" frames "));
  Serial.print(frames);
  Serial.print(F(" planted "));
  Serial.print(unlocked);
  Serial.print(F(" hangs "));
  Serial.println(hangs);
}

static bool wait_byte() {    // false: CS rose first
  while (!(SPSR & _BV(SPIF)))
    if (cs_high()) return false;
  return true;
}

void loop() {
  if (Serial.available()) {
    char c = Serial.read();
    if (c == 'u') dev = UNLOCK;
    else if (c == 'l') dev = LEAK;
    else if (c == 'h') dev = HANG;
    else if (c == 'm') dev = MAGIC;
    if (c == 'u' || c == 'l' || c == 'h' || c == 'm') frames = unlocked = hangs = 0;
    if (c != '\r' && c != '\n') status();
  }
  if (cs_high()) return;
  noInterrupts();            // one frame with nothing in the way: RDY's latency stays put
  uint8_t s = 0;
  bool planted = false;
  for (uint8_t i = 0; i < LEN; i++) {
    if (!wait_byte()) goto done;
    s = step(s, SPDR);
    if (s == 0xFF) {         // the hang: never move RDY again; the chip times out, raises CS
      hangs++;
      while (!cs_high()) {
      }
      goto done;
    }
    if ((dev == UNLOCK || dev == LEAK) && s == 3) planted = true;
    if (dev == MAGIC && s == 2) planted = true;
    SPDR = reply(s);
    leak_delay(s);
    rdy(!(i & 1));           // RDY: rise, fall, rise, fall
    if (!wait_byte()) goto done;
    (void)SPDR;
  }
  while (!cs_high()) {
  }
done:
  rdy(false);
  if (SPSR & _BV(SPIF)) (void)SPDR;
  frames++;
  if (planted) unlocked++;
  interrupts();
}
