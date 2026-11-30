#!/usr/bin/env python3
"""WN90LP-Simulator: ersetzt die Ecowitt WN90LP am RS485 (Modbus-RTU-Slave) über einen USB-RS485-Adapter.

Protokoll nach "WN90LP ModbusRTU V1.0.5" (doc/): FC 0x03/0x06, Exceptions 01/02/03/08, Sonderkommando FD FD FD,
Datenregister 0x0160–0x016E (Aktualisierung wie die Station alle 8,75 s, Wind alle 2 s), Messregister 0x9C92–0x9C9A.

Aufrufe:
  python wn90lp_sim.py serve COM7                 # Simulator starten (Steuerung über 127.0.0.1:5090)
  python wn90lp_sim.py serve COM7 --log sim.log   # zusätzlich jedes Telegramm in eine Datei
  python wn90lp_sim.py cmd "set temp 25" "stat"   # Befehle an den laufenden Simulator
  python wn90lp_sim.py sniff COM7                 # nur mitlesen (z. B. Gerät <-> echte Station)
  python wn90lp_sim.py selftest                   # Protokoll gegen die Beispiele des Datenblatts prüfen

Befehle: siehe "cmd help". Jede Antwort endet mit "OK" oder "ERR <Grund>".
Benötigt: pyserial.
"""
import argparse
import random
import socket
import socketserver
import sys
import threading
import time
from datetime import datetime

DEFAULT_PORT = 5090
INVALID = 0xFFFF
DEVICE_CODE = 0x90
SLOW_S = 8.75  # 0x0165–0x0168, 0x016C–0x016E
FAST_S = 2.0   # 0x0169–0x016B
BAUDS = {1: 4800, 2: 9600, 3: 19200, 4: 115200}


def crc16(data: bytes) -> int:
    crc = 0xFFFF
    for b in data:
        crc ^= b
        for _ in range(8):
            crc = (crc >> 1) ^ 0xA001 if crc & 1 else crc >> 1
    return crc


def with_crc(data: bytes) -> bytes:
    c = crc16(data)
    return bytes(data) + bytes([c & 0xFF, c >> 8])


def crc_ok(frame: bytes) -> bool:
    return len(frame) >= 4 and crc16(frame[:-2]) == frame[-2] | (frame[-1] << 8)


def hexs(data: bytes) -> str:
    return " ".join(f"{b:02X}" for b in data)


def zeit() -> str:
    return datetime.now().strftime("%H:%M:%S.%f")[:-3]


# Name: (Einheit, Register, Messregister, schnell, kodieren, dekodieren)
QUANTITIES = {
    "light": ("lx", 0x0165, 0x9C92, False, lambda v: round(v / 10), lambda r: r * 10),
    "uvi": ("", 0x0166, 0x9C93, False, lambda v: round(v * 10), lambda r: r / 10),
    "temp": ("°C", 0x0167, 0x9C94, False, lambda v: round(v * 10) + 400, lambda r: (r - 400) / 10),
    "hum": ("%", 0x0168, 0x9C95, False, lambda v: round(v), lambda r: r),
    "wind": ("m/s", 0x0169, 0x9C96, True, lambda v: round(v * 10), lambda r: r / 10),
    "gust": ("m/s", 0x016A, 0x9C97, True, lambda v: round(v * 10), lambda r: r / 10),
    "dir": ("°", 0x016B, 0x9C98, True, lambda v: round(v), lambda r: r),
    "press": ("hPa", 0x016D, 0x9C9A, False, lambda v: round(v * 10), lambda r: r / 10),
    "rain": ("mm", 0x016E, None, False, None, lambda r: r / 100),
}


class Station:
    """Registermodell der WN90LP. Gesetzte Werte sind 'gemessen'; in die Datenregister kommen sie wie bei der
    echten Station erst im Takt (8,75 s bzw. 2 s), außer der Takt ist abgeschaltet (interval 0)."""

    def __init__(self):
        self.defaults()

    def defaults(self):
        self.baud_code = 2
        self.address = 0x90
        self.id_msb, self.id_lsb = 0x0000, 0x2B9B
        self.interval = True
        self.rain_rate = 0.0       # mm/h
        self.raw = {}              # aktuelle Rohwerte (ohne rain)
        self.pub = {}              # Datenregister
        self.rain_total = 0        # 0.01 mm, 0x016E = untere 16 Bit
        self.rain_frac = 0.0
        self.rain_invalid = False
        # Werte aus dem Beispiel des Datenblatts (Ecowitt-PC-Software)
        for name, v in (("light", 390), ("uvi", 0), ("temp", 20.7), ("hum", 40), ("wind", 0.5), ("gust", 0.5),
                        ("dir", 254), ("press", 1002.6)):
            self.set(name, v)
        now = time.monotonic()
        self.last_fast = self.last_slow = self.last_rain = now
        self.publish(True)
        self.publish(False)

    # --- Werte ---
    def set(self, name, value):
        if name == "rain":
            self.rain_invalid = False
            self.rain_total = max(0, round(value * 100))
            self.rain_frac = 0.0
            return
        raw = QUANTITIES[name][4](value)
        self.raw[name] = min(max(raw, 0), 0xFFFE)  # 0xFFFF nur über "inv"/"raw"

    def set_raw(self, name, raw):
        if name == "rain":
            self.rain_invalid = raw == INVALID
            if not self.rain_invalid:
                self.rain_total = (self.rain_total & ~0xFFFF) | raw
        else:
            self.raw[name] = raw

    def set_invalid(self, name):
        if name == "rain":
            self.rain_invalid = True
        else:
            self.raw[name] = INVALID

    def rain_add(self, mm):
        self.rain_invalid = False
        self.rain_frac += mm * 100
        whole = int(self.rain_frac)
        self.rain_total += whole
        self.rain_frac -= whole

    def rain_reset(self):
        """wie Stromausfall der Station: Zähler beginnt bei 0"""
        self.rain_invalid = False
        self.rain_total = 0
        self.rain_frac = 0.0

    def current(self, name):
        if name == "rain":
            return INVALID if self.rain_invalid else self.rain_total & 0xFFFF
        return self.raw[name]

    def rain01(self):
        return INVALID if self.rain_invalid else (self.rain_total // 10) & 0xFFFF

    # --- Takt ---
    def publish(self, fast):
        for name, q in QUANTITIES.items():
            if q[3] == fast:
                self.pub[name] = self.current(name)
        if not fast:
            self.pub["rain01"] = self.rain01()

    def tick(self):
        now = time.monotonic()
        if self.rain_rate > 0:
            self.rain_add(self.rain_rate * (now - self.last_rain) / 3600)
        self.last_rain = now
        if not self.interval:
            self.publish(True)
            self.publish(False)
            return
        if now - self.last_fast >= FAST_S:
            self.last_fast = now
            self.publish(True)
        if now - self.last_slow >= SLOW_S:
            self.last_slow = now
            self.publish(False)

    # --- Modbus ---
    def read_register(self, reg):
        fixed = {0x0160: DEVICE_CODE, 0x0161: self.baud_code, 0x0162: self.address, 0x0163: self.id_msb,
                 0x0164: self.id_lsb, 0x016C: self.pub["rain01"], 0x9C99: 0}
        if reg in fixed:
            return fixed[reg]
        for name, q in QUANTITIES.items():
            if reg == q[1]:
                return self.pub[name]
            if reg == q[2]:
                return self.current(name)  # Messung auf Anforderung: aktueller Wert
        return None

    def write_register(self, reg, value):
        """0 = ok, sonst Exception-Code"""
        if reg == 0x0161:
            if value not in BAUDS:
                return 0x03
            self.baud_code = value
            return 0
        if reg == 0x0162:
            if not 1 <= value <= 252:
                return 0x03
            self.address = value
            return 0
        return 0x02


def register_name(reg):
    for name, q in QUANTITIES.items():
        if reg in (q[1], q[2]):
            return name
    return {0x0160: "code", 0x0161: "baud", 0x0162: "addr", 0x0163: "id_msb", 0x0164: "id_lsb", 0x016C: "rain01",
            0x9C99: "reserve"}.get(reg, "?")


class Slave:
    """Antwortlogik (ohne Schnittstelle) inkl. Fehler-Einstreuung."""

    def __init__(self, station):
        self.st = station
        self.offline = False
        self.delay_ms = 0
        self.force_exc = 0
        self.corrupt_crc = False
        self.drop_percent = 0
        self.fc6_echo = False
        self.reset_stats()

    def reset_stats(self):
        self.stats = {"frames": 0, "replies": 0, "foreign": 0, "crcErrors": 0, "exceptions": 0, "dropped": 0}
        self.reads = {}  # reg -> [anzahl, letzte, vorletzte]

    def handle(self, f: bytes):
        """liefert (Antwort oder None, Notiz)"""
        self.stats["frames"] += 1
        if self.offline:
            self.stats["dropped"] += 1
            return None, "offline"
        if len(f) == 7 and f[:3] == b"\xFD\xFD\xFD":
            if not crc_ok(f):
                self.stats["crcErrors"] += 1
                return None, "Sonderkommando, CRC falsch"
            if f[3] in BAUDS:
                self.st.baud_code = f[3]
            if 1 <= f[4] <= 252:
                self.st.address = f[4]
            return self._out(with_crc(bytes([0xFD, 0xFD, 0xFD, self.st.baud_code, self.st.address]))), "Sonderkommando"
        if len(f) < 4 or f[0] != self.st.address:
            self.stats["foreign"] += 1
            return None, "andere Adresse/Müll"
        if not crc_ok(f):
            self.stats["crcErrors"] += 1
            return self._exc(f[1], 0x08), "CRC falsch"
        if self.drop_percent and random.randrange(100) < self.drop_percent:
            self.stats["dropped"] += 1
            return None, "verworfen (drop)"
        if self.force_exc:
            return self._exc(f[1], self.force_exc), "exc erzwungen"
        if f[1] == 0x03:
            return self._read(f), None
        if f[1] == 0x06:
            return self._write(f), None
        return self._exc(f[1], 0x01), None

    def _read(self, f):
        if len(f) != 8:
            return self._exc(3, 0x03)
        start, count = (f[2] << 8) | f[3], (f[4] << 8) | f[5]
        if not 1 <= count <= 125:
            return self._exc(3, 0x03)
        values = [self.st.read_register(start + i) for i in range(count)]
        if None in values:
            return self._exc(3, 0x02)
        now = time.monotonic()
        for i in range(count):
            r = self.reads.setdefault(start + i, [0, None, None])
            r[0] += 1
            r[2], r[1] = r[1], now
        payload = b"".join(v.to_bytes(2, "big") for v in values)
        return self._out(with_crc(bytes([f[0], 0x03, 2 * count]) + payload))

    def _write(self, f):
        if len(f) != 8:
            return self._exc(6, 0x03)
        reg, value = (f[2] << 8) | f[3], (f[4] << 8) | f[5]
        err = self.st.write_register(reg, value)
        if err:
            return self._exc(6, err)
        if self.fc6_echo:
            return self._out(with_crc(f[:6]))
        return self._out(with_crc(bytes([f[0], 0x06, 0x02, f[4], f[5]])))  # Format laut Datenblatt

    def _exc(self, function, code):
        self.stats["exceptions"] += 1
        return self._out(with_crc(bytes([self.st.address, function | 0x80, code])))

    def _out(self, frame):
        if self.corrupt_crc:
            frame = frame[:-2] + bytes([frame[-2] ^ 0xFF, frame[-1] ^ 0x5A])
        return frame


class Console:
    """Befehle (Text rein, Zeilen raus). Thread-sicher über self.lock."""

    HELP = """\
WN90LP-Simulator – Befehle (Antwort endet mit OK oder ERR):
  help | status (s) | stat | stat reset | defaults
  set <q> <wert>         physikalischer Wert; q: light uvi temp hum wind gust dir press rain
                         (lx, –, °C, %, m/s, m/s, °, hPa, mm)
  raw <q> <0..65535|0x..> Registerwert roh
  inv <q|all>            ungültig (0xFFFF)
  rain <mm> | rain add <mm> | rain rate <mm/h> | rain reset (Stromausfall der Station)
                         Zähler 0x016E in 0,01 mm, läuft bei 655,35 mm über; 0x016C in 0,1 mm
  interval 0|1           1: Register wie die Station alle 8,75 s / Wind 2 s, 0: sofort
  addr <1..252> | baud <4800|9600|19200|115200> | id <msb> <lsb>
  offline 0|1            keine Antworten (Station abgezogen)
  delay <ms>             Antwort verzögern (Timeout der Firmware: 2000 ms)
  exc <code>             jede Anfrage mit dieser Exception beantworten, 0 = aus
  crc 0|1                Antworten mit falscher CRC
  drop <0..100>          Prozent der Anfragen unbeantwortet lassen
  fc6 doc|std            Antwort auf FC 06 wie im Datenblatt (doc) oder als Standard-Echo
  log 0|1                jedes Telegramm auf der Simulator-Ausgabe"""

    def __init__(self, station, slave, link=None):
        self.st, self.sl, self.link = station, slave, link
        self.lock = threading.RLock()
        self.log = False

    def execute(self, line):
        with self.lock:
            try:
                out = self._execute(line.split())
                return out + ["OK"]
            except ValueError as e:
                return [f"ERR {e}"]

    def _execute(self, a):
        if not a:
            return []
        cmd, args = a[0].lower(), a[1:]

        def arg(i, conv=str):
            if len(args) <= i:
                raise ValueError("Argument fehlt (help)")
            try:
                return conv(args[i].replace(",", ".") if conv is float else args[i])
            except ValueError:
                raise ValueError(f"ungültiges Argument '{args[i]}'")

        def flag(i):
            v = arg(i).lower()
            if v in ("1", "on", "ein"):
                return True
            if v in ("0", "off", "aus"):
                return False
            raise ValueError("0 oder 1 erwartet")

        def quantity(i):
            q = arg(i).lower()
            if q not in QUANTITIES:
                raise ValueError(f"unbekannte Größe '{q}'")
            return q

        def uint(s):
            return int(s, 0)

        if cmd in ("help", "h", "?"):
            return self.HELP.splitlines()
        if cmd in ("status", "s"):
            return self.status()
        if cmd == "set":
            q = quantity(0)
            self.st.set(q, arg(1, float))
            return [self.value_line(q)]
        if cmd == "raw":
            q = quantity(0)
            v = arg(1, uint)
            if not 0 <= v <= 0xFFFF:
                raise ValueError("0..65535")
            self.st.set_raw(q, v)
            return [self.value_line(q)]
        if cmd == "inv":
            if arg(0).lower() == "all":
                for q in QUANTITIES:
                    self.st.set_invalid(q)
                return self.status()[:len(QUANTITIES)]
            q = quantity(0)
            self.st.set_invalid(q)
            return [self.value_line(q)]
        if cmd == "rain":
            sub = arg(0).lower() if args else ""
            if sub == "reset":
                self.st.rain_reset()
            elif sub == "add":
                self.st.rain_add(max(0.0, arg(1, float)))
            elif sub == "rate":
                self.st.rain_rate = max(0.0, arg(1, float))
            elif sub:
                self.st.set("rain", arg(0, float))
            return [self.value_line("rain")]
        if cmd == "interval":
            self.st.interval = flag(0)
            return []
        if cmd == "addr":
            v = arg(0, uint)
            if not 1 <= v <= 252:
                raise ValueError("1..252")
            self.st.address = v
            return []
        if cmd == "baud":
            v = arg(0, int)
            codes = {b: c for c, b in BAUDS.items()}
            if v not in codes:
                raise ValueError("4800|9600|19200|115200")
            self.st.baud_code = codes[v]
            return []
        if cmd == "id":
            self.st.id_msb, self.st.id_lsb = arg(0, uint) & 0xFFFF, arg(1, uint) & 0xFFFF
            return []
        if cmd == "offline":
            self.sl.offline = flag(0)
            return []
        if cmd == "delay":
            self.sl.delay_ms = max(0, arg(0, int))
            return []
        if cmd == "exc":
            self.sl.force_exc = arg(0, uint) & 0xFF
            return []
        if cmd == "crc":
            self.sl.corrupt_crc = flag(0)
            return []
        if cmd == "drop":
            self.sl.drop_percent = min(100, max(0, arg(0, int)))
            return []
        if cmd == "fc6":
            v = arg(0).lower()
            if v not in ("doc", "std"):
                raise ValueError("doc oder std")
            self.sl.fc6_echo = v == "std"
            return []
        if cmd == "log":
            self.log = flag(0)
            return []
        if cmd == "stat":
            if args and args[0] == "reset":
                self.sl.reset_stats()
                return []
            return self.stat_lines()
        if cmd == "defaults":
            self.st.defaults()
            self.sl.__init__(self.st)
            self.log = False
            return []
        raise ValueError(f"unbekannter Befehl '{cmd}' (help)")

    def value_line(self, q):
        unit = QUANTITIES[q][0]
        cur, pub = self.st.current(q), self.st.pub[q]
        wert = "ungültig" if cur == INVALID else f"{QUANTITIES[q][5](cur):g}"
        line = f"VAL {q:<5} {wert:>9} {unit:<3} reg=0x{QUANTITIES[q][1]:04X} raw=0x{cur:04X} pub=0x{pub:04X}"
        if q == "rain":
            line += (f" total={self.st.rain_total} (0,01 mm) 0x016C=0x{self.st.pub['rain01']:04X}"
                     f" rate={self.st.rain_rate:g} mm/h")
        return line

    def status(self):
        lines = [self.value_line(q) for q in QUANTITIES]
        lines.append(f"CFG addr={self.st.address} (0x{self.st.address:02X}) baud={BAUDS[self.st.baud_code]}"
                     f" id=0x{self.st.id_msb:04X}{self.st.id_lsb:04X} interval={int(self.st.interval)}"
                     + (f" port={self.link.port}" if self.link else ""))
        lines.append(f"FAULT offline={int(self.sl.offline)} delay={self.sl.delay_ms} exc={self.sl.force_exc}"
                     f" crc={int(self.sl.corrupt_crc)} drop={self.sl.drop_percent}"
                     f" fc6={'std' if self.sl.fc6_echo else 'doc'} log={int(self.log)}")
        return lines

    def stat_lines(self):
        now = time.monotonic()
        lines = ["STAT " + " ".join(f"{k}={v}" for k, v in self.sl.stats.items())]
        for reg in sorted(self.sl.reads):
            n, last, prev = self.sl.reads[reg]
            line = f"STAT 0x{reg:04X} {register_name(reg):<7} reads={n} last={now - last:.1f}s"
            if prev is not None:
                line += f" interval={last - prev:.1f}s"
            lines.append(line)
        return lines


class Link:
    """Serielle Schnittstelle: Telegramme zusammensetzen, Echo verwerfen, Antworten (verzögert) senden."""

    IDLE_S = 0.05  # Rest im Puffer nach so viel Ruhe als Telegramm behandeln

    def __init__(self, port, station, slave, console, logfile=None):
        import serial
        self.port, self.st, self.sl, self.console = port, station, slave, console
        self.ser = serial.Serial(port, BAUDS[station.baud_code], timeout=0.002)
        self.baud_code = station.baud_code
        self.buf = b""
        self.last_rx = 0.0
        self.echo = b""
        self.echo_until = 0.0
        self.pending = None  # (fällig, frame)
        self.logfile = open(logfile, "a", encoding="utf-8") if logfile else None

    def log(self, text):
        line = f"{zeit()} {text}"
        if self.console.log:
            print(line, flush=True)
        if self.logfile:
            self.logfile.write(line + "\n")
            self.logfile.flush()

    def run(self):
        while True:
            with self.console.lock:
                self.st.tick()
                if self.pending and time.monotonic() >= self.pending[0]:
                    self._send(self.pending[1])
                    self.pending = None
                if not self.pending and self.st.baud_code != self.baud_code:
                    self.baud_code = self.st.baud_code
                    self.ser.baudrate = BAUDS[self.baud_code]
                    self.log(f"-- Baudrate jetzt {BAUDS[self.baud_code]}")
            data = self.ser.read(self.ser.in_waiting or 1)
            now = time.monotonic()
            if data:
                self.buf += data
                self.last_rx = now
            with self.console.lock:
                self._frames(now)

    def _frames(self, now):
        while self.buf:
            if self.echo and now > self.echo_until:
                self.echo = b""
            if self.echo:
                n = len(self.echo)
                if self.buf[:n] == self.echo[:len(self.buf)]:
                    if len(self.buf) < n:
                        return  # Echo noch unvollständig
                    self.buf = self.buf[n:]
                    self.echo = b""
                    continue
                self.echo = b""
            if self.buf[:3] == b"\xFD\xFD\xFD":
                need = 7
            elif len(self.buf) >= 2 and self.buf[1] in (0x03, 0x06):
                need = 8
            else:
                need = None
            if need and len(self.buf) >= need:
                frame, self.buf = self.buf[:need], self.buf[need:]
            elif now - self.last_rx > self.IDLE_S:
                frame, self.buf = self.buf, b""
            else:
                return
            self._handle(frame)

    def _handle(self, frame):
        reply, note = self.sl.handle(frame)
        self.log(f"RX {hexs(frame)}" + (f" ({note})" if note else ""))
        if reply is not None:
            due = time.monotonic() + self.sl.delay_ms / 1000
            self.pending = (due, reply)
            if not self.sl.delay_ms:
                self._send(reply)
                self.pending = None

    def _send(self, frame):
        self.ser.write(frame)
        self.ser.flush()
        self.echo = frame  # falls der Adapter das Gesendete zurückliefert; sonst verfällt es
        self.echo_until = time.monotonic() + 0.2 + len(frame) * 10 / BAUDS[self.baud_code]
        self.sl.stats["replies"] += 1
        self.log(f"TX {hexs(frame)}" + (f" (+{self.sl.delay_ms} ms)" if self.sl.delay_ms else ""))


class ControlHandler(socketserver.StreamRequestHandler):
    def handle(self):
        for raw in self.rfile:
            line = raw.decode("utf-8", "replace").strip()
            if not line:
                continue
            for out in self.server.console.execute(line):
                self.wfile.write((out + "\n").encode("utf-8"))
            self.wfile.flush()


def serve(args):
    station = Station()
    station.address = args.addr
    station.baud_code = {b: c for c, b in BAUDS.items()}[args.baud]
    slave = Slave(station)
    console = Console(station, slave)
    console.log = args.verbose
    link = Link(args.serial, station, slave, console, args.log)
    console.link = link

    socketserver.ThreadingTCPServer.allow_reuse_address = True
    server = socketserver.ThreadingTCPServer(("127.0.0.1", args.port), ControlHandler)
    server.daemon_threads = True
    server.console = console
    threading.Thread(target=server.serve_forever, daemon=True).start()
    print(f"{zeit()} WN90LP-Simulator an {args.serial}, Adresse {station.address}, {args.baud} Baud, "
          f"Steuerung 127.0.0.1:{args.port}", flush=True)

    if sys.stdin and sys.stdin.isatty():
        def eingabe():
            for line in sys.stdin:
                for out in console.execute(line.strip()):
                    print(out, flush=True)
        threading.Thread(target=eingabe, daemon=True).start()
    try:
        link.run()
    except KeyboardInterrupt:
        pass


def cmd(args):
    try:
        s = socket.create_connection(("127.0.0.1", args.port), timeout=5)
    except OSError as e:
        sys.exit(f"Simulator nicht erreichbar auf 127.0.0.1:{args.port} ({e}) – läuft 'serve'?")
    f = s.makefile("rw", encoding="utf-8", newline="\n")
    fehler = False
    for befehl in args.befehl:
        f.write(befehl + "\n")
        f.flush()
        for line in f:
            line = line.rstrip("\n")
            print(line)
            if line == "OK" or line.startswith("ERR"):
                fehler |= line.startswith("ERR")
                break
    s.close()
    sys.exit(1 if fehler else 0)


def sniff(args):
    import serial
    ser = serial.Serial(args.serial, args.baud, timeout=0.002)
    print(f"{zeit()} mitlesen an {args.serial}, {args.baud} Baud", flush=True)
    buf, last = b"", 0.0
    while True:
        data = ser.read(ser.in_waiting or 1)
        now = time.monotonic()
        if data:
            buf += data
            last = now
        elif buf and now - last > args.gap / 1000:
            print(f"{zeit()} {hexs(buf)}" + ("" if crc_ok(buf) else "  (CRC?)"), flush=True)
            buf = b""


def selftest(_args):
    """Beispiele 1–8 aus dem Datenblatt (WN90LP ModbusRTU V1.0.5)."""
    st = Station()
    st.interval = False
    sl = Slave(st)
    fails = 0

    def check(name, request, expected):
        nonlocal fails
        st.tick()
        reply, note = sl.handle(bytes.fromhex(request))
        got = hexs(reply) if reply else f"keine Antwort ({note})"
        exp = expected
        ok = got == exp
        fails += not ok
        print(f"{'ok  ' if ok else 'FAIL'} {name}: {request.upper()} -> {got}" + ("" if ok else f"  erwartet {exp}"))

    st.set_raw("light", 0x07B0)
    check("Beispiel 1 Licht", "90 03 01 65 00 01 89 68", "90 03 02 07 B0 46 1D")
    for name, raw in (("light", 0x06E7), ("uvi", 0x000D), ("temp", 0x0296), ("hum", 0x003C), ("wind", 0),
                      ("gust", 0), ("dir", 0x0096), ("press", 0x271A)):
        st.set_raw(name, raw)
    st.rain_reset()
    check("Beispiel 2 Block 0x0165 x9", "90 03 01 65 00 09 88 AE",
          "90 03 12 06 E7 00 0D 02 96 00 3C 00 00 00 00 00 96 00 00 27 1A " + hexs(
              with_crc(bytes.fromhex("90 03 12 06 E7 00 0D 02 96 00 3C 00 00 00 00 00 96 00 00 27 1A"))[-2:]))
    check("Beispiel 3 Baud 4800", "90 06 01 61 00 01 04 A9", "90 06 02 00 01 84 95")
    check("Beispiel 4 Adresse 0x34", "90 06 01 62 00 34 34 BE", "90 06 02 00 34 44 82")
    st.address = 0x90
    check("Beispiel 5 FD lesen", "FD FD FD 00 00 E9 88", "FD FD FD 01 90 E8 74")
    check("Beispiel 6 FD 9600", "FD FD FD 02 00 E8 E8", "FD FD FD 02 90 E8 84")
    check("Beispiel 7 FD Adresse 1", "FD FD FD 00 01 28 48", "FD FD FD 02 01 29 28")
    st.address = 0x90
    check("Beispiel 8 CRC-Fehler", "90 03 01 65 00 01 89 69", "90 83 08 11 1B")
    check("Exception 02 Adresse", hexs(with_crc(bytes.fromhex("90 03 01 70 00 01"))),
          hexs(with_crc(bytes.fromhex("90 83 02"))))
    check("Exception 01 Funktion", hexs(with_crc(bytes.fromhex("90 04 01 65 00 01"))),
          hexs(with_crc(bytes.fromhex("90 84 01"))))
    check("fremde Adresse", hexs(with_crc(bytes.fromhex("91 03 01 65 00 01"))), "keine Antwort (andere Adresse/Müll)")
    # Kodierung und Regenzähler
    st.set("temp", -10.5)
    check("Temperatur -10,5 °C = 0x0127", hexs(with_crc(bytes.fromhex("90 03 01 67 00 01"))),
          hexs(with_crc(bytes.fromhex("90 03 02 01 27"))))
    st.set("rain", 655.36)
    check("Regenzähler Überlauf 655,36 mm", hexs(with_crc(bytes.fromhex("90 03 01 6C 00 03"))),
          hexs(with_crc(bytes.fromhex("90 03 06 19 99 27 1A 00 00"))))
    print("Selbsttest", "bestanden" if not fails else f"{fails} Fehler")
    sys.exit(1 if fails else 0)


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = ap.add_subparsers(dest="aktion", required=True)
    p = sub.add_parser("serve", help="Simulator starten")
    p.add_argument("serial", help="COM-Port des USB-RS485-Adapters")
    p.add_argument("--port", type=int, default=DEFAULT_PORT, help="TCP-Port der Steuerung (nur 127.0.0.1)")
    p.add_argument("--addr", type=lambda s: int(s, 0), default=0x90, help="Modbus-Adresse (Standard 144)")
    p.add_argument("--baud", type=int, default=9600, choices=sorted(BAUDS.values()))
    p.add_argument("--log", help="jedes Telegramm in diese Datei schreiben")
    p.add_argument("-v", "--verbose", action="store_true", help="Telegramme auf der Ausgabe (wie 'log 1')")
    p.set_defaults(fn=serve)
    p = sub.add_parser("cmd", help="Befehle an den laufenden Simulator")
    p.add_argument("befehl", nargs="+")
    p.add_argument("--port", type=int, default=DEFAULT_PORT)
    p.set_defaults(fn=cmd)
    p = sub.add_parser("sniff", help="nur mitlesen")
    p.add_argument("serial")
    p.add_argument("--baud", type=int, default=9600)
    p.add_argument("--gap", type=float, default=5, help="ms Ruhe = Telegrammende")
    p.set_defaults(fn=sniff)
    p = sub.add_parser("selftest", help="Protokoll gegen das Datenblatt prüfen")
    p.set_defaults(fn=selftest)
    args = ap.parse_args()
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8")
    args.fn(args)


if __name__ == "__main__":
    main()
