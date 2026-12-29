"""A USB 2.0 low-speed host and its wire, written from the USB 2.0 text and nothing of ours: no import from
`emu`, its own CRCs, NRZI, stuffing and descriptor parsing. `Wire` ties it to one device engine, tick by
tick; time is in the device's clock ticks, and the host's bit is any real number of them.

What it holds the device to (USB 2.0 section): the reply starts 2 to 6.5 bit times after the EOP's SE0-to-J
(§7.1.18.1); each packet at 1.5 Mb/s ±1.5 % (§7.1.11), each transition within 95 ns of its bit time and each
pair within 150 ns (table 7-10); an SE0 of 1.25 to 1.5 us that starts -40 to +100 ns after the last bit ends
(table 7-10), then a driven J (§7.1.7.4.1); SYNC, stuffing, PID check, CRC16 and packet sizes (§7.1.9, §8.3,
§8.4); DATA0/1 (§8.6); it drives only to answer, and never while the host does."""
import random
from dataclasses import dataclass, field

J, K, SE0 = (0, 1), (1, 0), (0, 0)     # low speed: J is D- high
PIDS = {"OUT": 1, "IN": 9, "SETUP": 13, "DATA0": 3, "DATA1": 11, "ACK": 2, "NAK": 10, "STALL": 14}
NAMES = {v: k for k, v in PIDS.items()}


class ProtocolError(AssertionError):
    pass


def crc(bits, width, poly):
    """USB 2.0 §8.3.5: the register starts at all 1s, bits go in as sent, the complement goes out MSB first."""
    reg, top = (1 << width) - 1, 1 << (width - 1)
    for b in bits:
        out = bool(reg & top) != bool(b)
        reg = reg << 1 & (2 * top - 1)
        if out:
            reg ^= poly
    return [1 - (reg >> i & 1) for i in reversed(range(width))]


def lsb(v, n):
    return [v >> i & 1 for i in range(n)]


def pid_bits(name):
    v = PIDS[name]
    return lsb(v | (~v & 15) << 4, 8)


def token_bits(name, addr, ep):
    f = lsb(addr, 7) + lsb(ep, 4)
    return pid_bits(name) + f + crc(f, 5, 0b00101)


def data_bits(name, data):
    f = [b for byte in data for b in lsb(byte, 8)]
    return pid_bits(name) + f + crc(f, 16, 0x8005)


def line_states(bits):
    """SYNC and `bits` as J/K per bit time: stuffed, then NRZI from an idle J."""
    out, ones, now = [], 0, J
    for b in [0] * 7 + [1] + list(bits):
        now = now if b else (K if now == J else J)
        out.append(now)
        ones = ones + 1 if b else 0
        if ones == 6:
            now, ones = (K if now == J else J), 0
            out.append(now)
    return out


@dataclass
class Margins:
    """The worst seen, in ns or bit times."""
    reply: list = field(default_factory=list)       # bit times from the EOP's J to the reply's K
    rate: list = field(default_factory=list)        # a packet's bit rate over 1.5 Mb/s, minus 1
    next_jitter: float = 0.0
    paired_jitter: float = 0.0
    se0: list = field(default_factory=list)         # the reply's SE0, ns
    se0_offset: list = field(default_factory=list)  # from the last bit's end, ns


class Wire:
    """`engine`: an emu Engine (`cycle(wire)`, `drv`), lines D+, D-, pull-up, spare."""

    def __init__(self, engine, tick_ns=25.0, host_ppm=0, phase=0.0, jitter_ns=0.0, skew_ns=0.0, seed=1):
        self.e, self.ns = engine, tick_ns
        self.bit = 1e9 / 1.5e6 / tick_ns * (1 + host_ppm / 1e6)
        self.phase, self.jitter, self.skew = phase, jitter_ns / tick_ns, skew_ns / tick_ns
        self.rng = random.Random(seed)
        self.t = 0
        self.log, self._same = [], {}  # per tick: the wire, and which lines the device drives
        self.wave = []                 # the host's own drive to come: (time, line, level or None)
        self.host = [None, None]
        self.margins = Margins()
        self.eop_j = 0                 # when the last EOP's SE0 ended
        self.listening = False         # the device may drive
        self.packets = []              # (tick, who, text)
        self.feed = {}                 # tick: a word the chip's own host writes into its TX FIFO

    # ---- the wire
    def tick(self):
        while self.wave and self.wave[0][0] <= self.t:
            _, line, v = self.wave.pop(0)
            self.host[line] = v
        if self.t in self.feed:
            self.e.tx.append(self.feed[self.t])
        dev = list(self.e.drv)
        plugged = dev[2] == 1
        w = []
        for i, pull in enumerate((0, int(plugged))):   # 15 kohm down at the host, 1.5 kohm up at the device
            if dev[i] is not None and self.host[i] is not None:
                raise ProtocolError(f"tick {self.t}: both drive line {i}")
            w.append(next((v for v in (dev[i], self.host[i]) if v is not None), pull))
        if not self.listening and (dev[0] is not None or dev[1] is not None):
            raise ProtocolError(f"tick {self.t}: the device drives unasked")
        seen = tuple(w), (dev[0] is not None, dev[1] is not None)
        self.log.append(self._same.setdefault(seen, seen))
        self.e.cycle(w + [1 if dev[2] is None else dev[2], 1])
        self.t += 1

    def run(self, ticks):
        for _ in range(int(ticks)):
            self.tick()

    def ms(self, n):
        self.run(n * 1e6 / self.ns)

    # ---- the host's transmitter
    def _drive(self, at, state, last=None):
        order = (0, 1) if state != K else (1, 0)       # with skew, a transition passes through SE0
        for i, line in enumerate(order):
            v = None if state is None else state[line]
            late = self.skew if i and state in (J, K) and last in (J, K) else 0
            self.wave.append((at + late, line, v))

    def send(self, bits, who="host", text="", flip=None):
        """A packet from the next tick: SYNC, `bits`, EOP. `flip` inverts one line bit."""
        states = line_states(bits)
        if flip is not None:
            states[flip] = J if states[flip] == K else K
        t0 = self.t + self.phase
        last = J
        self._drive(t0, J)
        t0 += 1e-9
        for i, s in enumerate(states):
            if s != last:
                j = self.rng.uniform(-self.jitter, self.jitter) if i else 0
                self._drive(t0 + i * self.bit + j, s, last)
            last = s
        end = t0 + len(states) * self.bit
        self._drive(end, SE0)
        self.eop_j = end + 2 * self.bit
        self._drive(self.eop_j, J)
        self._drive(self.eop_j + self.bit, None)
        self.wave.sort(key=lambda x: x[0])
        self.packets.append((self.t, who, text))
        while self.wave:
            self.tick()

    def se0(self, ticks):
        self.eop_j = self.t + ticks
        self._drive(self.t, SE0)
        self._drive(self.eop_j, J)
        self._drive(self.t + ticks + self.bit, None)
        while self.wave:
            self.tick()

    def resume(self, ms=20):
        """K, then an EOP (§7.1.7.7). The text wants at least 20 ms of it."""
        self._drive(self.t, K)
        self.ms(ms)
        self.se0(2 * self.bit)

    # ---- the host's receiver
    def receive(self, timeout_bits=16):
        """The next packet's bytes, or None after `timeout_bits` of silence from the last EOP."""
        self.listening = True
        got = self._receive(timeout_bits)
        self.listening = False
        return got

    def _receive(self, timeout_bits):
        while self.log[-1][0] != K:
            if self.t > self.eop_j + timeout_bits * self.bit:
                return None
            if self.log[-1][0] != J:
                raise ProtocolError(f"tick {self.t}: {self.log[-1][0]} before a SYNC")
            self.tick()
        start = self.t - 1
        while self.log[-1][0] != SE0 or self.log[-2][0] != SE0 or self.log[-3][0] != SE0:
            if self.t > start + 120 * self.bit:
                raise ProtocolError("babble")
            self.tick()
        while self.log[-1][0] == SE0:
            self.tick()
        if self.log[-1][0] != J:
            raise ProtocolError(f"SE0 ends in {self.log[-1][0]}")
        end = self.t - 1                                # the first J tick
        while any(self.log[-1][1]):                     # the device lets go
            self.tick()
            if self.t > end + 2 * self.bit:
                raise ProtocolError("the device holds the bus after its EOP")
        # the J is a bit time long, with no tolerance given: half of one passes here
        if not all(all(who) for _, who in self.log[start:end + int(self.bit / 2)]):
            raise ProtocolError("lines not driven from the SYNC to the EOP's J")
        self.eop_j = end
        return self._decode(start, end)

    def _decode(self, start, end):
        m, ns = self.margins, self.ns
        reply = (start - self._reply_from) / self.bit
        m.reply.append(reply)
        if not 2 <= reply <= 6.5:
            raise ProtocolError(f"the reply starts {reply:.2f} bit times after the EOP")
        states = [s for s, _ in self.log[start:end]]
        if (1, 1) in states:
            raise ProtocolError("SE1 in a packet")
        edges = [start] + [start + i for i in range(1, len(states)) if states[i] != states[i - 1]]
        se0 = edges.pop()
        width = (end - se0) * ns
        m.se0.append(width)
        if not 1250 <= width <= 1500:
            raise ProtocolError(f"an EOP of {width} ns")
        spans = list(zip(edges, edges[1:] + [se0]))
        runs = [round((b - a) / self.bit) for a, b in spans]
        if not 1 <= min(runs) <= max(runs) <= 7:
            raise ProtocolError(f"{min(runs)} to {max(runs)} bit times without a transition")
        # to the last J or K, as the SE0 has a tolerance of its own; 1.5e-3: the nominal bits per ns
        m.rate.append(sum(runs[:-1]) / ((edges[-1] - start) * ns * 1.5e-3) - 1)
        if abs(m.rate[-1]) > 0.015:
            raise ProtocolError(f"a bit rate {m.rate[-1]:+.2%} off")
        for i, ((a, b), n) in enumerate(zip(spans, runs)):
            off = (b - a - n * self.bit) * ns
            if b == se0:
                m.se0_offset.append(off)
                if not -40 <= off <= 100:
                    raise ProtocolError(f"the SE0 starts {off:.0f} ns from the last bit's end")
            else:
                m.next_jitter = max(m.next_jitter, abs(off))
                if i:
                    pair = (b - edges[i - 1] - (n + runs[i - 1]) * self.bit) * ns
                    m.paired_jitter = max(m.paired_jitter, abs(pair))
        if m.next_jitter > 95 or m.paired_jitter > 150:
            raise ProtocolError(f"jitter {m.next_jitter:.0f} ns next, {m.paired_jitter:.0f} ns paired")
        raw = [b for n in runs for b in [0] + [1] * (n - 1)]
        bits, ones = [], 0
        for b in raw:
            if ones == 6:
                if b:
                    raise ProtocolError("a stuff error")
                ones = 0
                continue
            bits.append(b)
            ones = ones + 1 if b else 0
        if bits[:8] != [0] * 7 + [1] or len(bits) % 8:
            raise ProtocolError(f"a bad SYNC or length: {bits}")
        by = [sum(b << k for k, b in enumerate(bits[i:i + 8])) for i in range(8, len(bits), 8)]
        if by[0] >> 4 != ~by[0] & 15 or by[0] & 15 not in NAMES:
            raise ProtocolError(f"a bad PID {by[0]:#x}")
        name = NAMES[by[0] & 15]
        if name.startswith("DATA"):
            if len(by) < 3 or crc(bits[16:-16], 16, 0x8005) != bits[-16:]:
                raise ProtocolError("a bad CRC16")
            by = by[1:-2]
        elif len(by) != 1:
            raise ProtocolError("a handshake with data")
        else:
            by = []
        self.packets.append((start, "device", f"{name} {bytes(by).hex()}".strip()))
        return name, bytes(by)


class Stall(Exception):
    pass


class Host:
    """Transactions and transfers (USB 2.0 §8.5, §8.6, §9.4), three tries each."""

    def __init__(self, wire: Wire, gap=2.0, spare_ticks=400, recovery=400, address_recovery=400):
        self.w, self.gap, self.spare = wire, gap, spare_ticks   # gap: bit times between a transaction's packets
        self.recovery, self.address_recovery = recovery, address_recovery   # ticks: 10 and 2 ms on a real bus
        self.addr, self.toggle = 0, {}
        self.naks = self.retries = 0
        self.drop_acks = 0                                       # the next n ACKs never reach the device
        self.frame = self.next_frame = 0                         # ticks between keep-alives, 0 for none
        self.corrupt = []                                        # line bits to flip in the next packets sent

    def _packet(self, name, bits, text=""):
        # the packet's EOP J ends a bit time after eop_j; the next SYNC at `gap`
        w = self.w
        while w.t < w.eop_j + self.gap * w.bit:
            w.tick()
        w.send(bits, text=f"{name} {text}".strip(), flip=self.corrupt.pop(0) if self.corrupt else None)
        w._reply_from = w.eop_j

    def _token(self, name, ep):
        if self.frame and self.w.t >= self.next_frame:
            self.keep_alive()
        self._packet(name, token_bits(name, self.addr, ep), f"{self.addr}.{ep}")

    def _data(self, name, data):
        self._packet(name, data_bits(name, data), bytes(data).hex())

    def pause(self, ticks):
        end = self.w.t + ticks
        while self.w.t < end:
            if self.frame and self.w.t >= self.next_frame:
                self.keep_alive()
            self.w.tick()

    def _try(self, once):
        for _ in range(3):
            r = once()
            self.pause(self.spare)
            if r is not None:
                return r
            self.retries += 1
        raise ProtocolError("three tries without an answer")

    def setup(self, request):
        def once():
            self._token("SETUP", 0)
            self._data("DATA0", request)
            r = self.w.receive()
            if r is not None and r[0] != "ACK":
                raise ProtocolError(f"SETUP answered {r}")
            return r
        self._try(once)
        self.toggle[0] = 1

    def in_(self, ep, size=8):
        """One IN: the data, or None for a NAK."""
        dropped = None                               # the packet whose ACK was dropped, due again

        def once():
            nonlocal dropped
            self._token("IN", ep)
            r = self.w.receive()
            if r is None or r[0] == "NAK":
                return r
            if r[0] == "STALL":
                raise Stall
            want = self.toggle.get(ep, 0)
            if not r[0].startswith("DATA") or len(r[1]) > size:
                raise ProtocolError(f"IN answered {r}")
            if r != (dropped or (f"DATA{want}", r[1])):
                raise ProtocolError(f"{r}, wanted {dropped or f'DATA{want}'}")
            if self.drop_acks:                       # as if noise ate it: the device must send the same again
                self.drop_acks -= 1
                dropped = r
                return None
            self._packet("ACK", pid_bits("ACK"))
            self.toggle[ep] = want ^ 1
            return r
        r = self._try(once)
        if r[0] == "NAK":
            self.naks += 1
            return None
        return r[1]

    def out(self, ep, data):
        def once():
            self._token("OUT", ep)
            self._data(f"DATA{self.toggle[ep]}", data)
            r = self.w.receive()
            if r is not None and r[0] == "STALL":
                raise Stall
            return r
        r = self._try(once)
        if r[0] != "ACK":
            raise ProtocolError(f"OUT answered {r}")
        self.toggle[ep] ^= 1

    def control_read(self, rtype, req, value, index, length):
        self.setup([rtype, req, value & 255, value >> 8, index & 255, index >> 8, length & 255, length >> 8])
        got = b""
        while len(got) < length:
            d = self.in_(0)
            if d is None:
                continue
            got += d
            if len(d) < 8:
                break
        if len(got) > length:
            raise ProtocolError(f"{len(got)} bytes for a request of {length}")
        self.toggle[0] = 1                           # the status stage is DATA1, both ways
        self.out(0, b"")
        return got

    def control_write(self, rtype, req, value, index):
        self.setup([rtype, req, value & 255, value >> 8, index & 255, index >> 8, 0, 0])
        d = None
        while d is None:
            d = self.in_(0)
        if d:
            raise ProtocolError("data in a status stage")

    def reset(self, ms=10):
        self.w.se0(ms * 1e6 / self.w.ns)
        self.addr, self.toggle = 0, {}
        self.next_frame = self.w.t
        self.pause(self.recovery)

    def keep_alive(self):
        """Low speed has no SOF: the hub sends an EOP every frame (§11.8.4.1)."""
        self.next_frame = max(self.next_frame + self.frame, self.w.t)
        self.w.se0(2 * self.w.bit)

    def set_address(self, a):
        self.control_write(0x00, 5, a, 0)
        self.pause(self.address_recovery)
        self.addr = a

    def enumerate(self, addr=5, reset_ms=0.01):
        """The requests Linux makes of a new low-speed HID device, in its order: a 64-byte read of the device
        descriptor at address 0, a second reset, then the address and the rest."""
        while self.w.log[-1:] != [(J, (False, False))]:   # plugged: D- up
            self.w.tick()
        self.w.run(200)
        self.reset(reset_ms)
        first = self.control_read(0x80, 6, 0x0100, 0, 64)
        self.reset(reset_ms)
        self.keep_alive()
        self.w.run(200)
        self.set_address(addr)
        dev = self.control_read(0x80, 6, 0x0100, 0, 18)
        if dev != first or len(dev) != 18 or dev[1] != 1 or dev[7] != 8:
            raise ProtocolError(f"device descriptor {dev.hex()}")
        head = self.control_read(0x80, 6, 0x0200, 0, 9)
        total = head[2] | head[3] << 8
        cfg = self.control_read(0x80, 6, 0x0200, 0, total)
        if cfg[:9] != head or len(cfg) != total:
            raise ProtocolError("config descriptor")
        parts, i = {}, 0
        while i < total:
            parts[cfg[i + 1]] = cfg[i:i + cfg[i]]
            i += cfg[i]
        if i != total or parts[4][5] != 3:
            raise ProtocolError("config descriptor parts")
        self.control_write(0x00, 9, cfg[5], 0)
        self.toggle = {}
        self.keep_alive()
        self.w.run(200)
        try:
            self.control_write(0x21, 0x0A, 0, 0)          # SET_IDLE
        except Stall:
            pass
        size = parts[0x21][7] | parts[0x21][8] << 8
        rep = self.control_read(0x81, 6, 0x2200, 0, size)
        if len(rep) != size:
            raise ProtocolError("report descriptor")
        self.endpoint = parts[5][2] & 15
        return dev, cfg, rep
