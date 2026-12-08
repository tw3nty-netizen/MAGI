# Windows STA fix — MUST be before ALL other imports
import sys
if sys.platform == "win32":
    sys.coinit_flags = 0  # MTA threading — required for Bleak WinRT callbacks

import argparse
import asyncio
import collections
import colorsys
import json
import logging
import math
import random
import time
from pathlib import Path

from aiohttp import web
from bleak import BleakClient, BleakScanner

# =========================================================
# TERMINAL DOGMA — MAGI LIGHT CONTROL SYSTEM v5
# EVA-01 Inspired BLE Controller
#
# What's new in v5
#   • Per-device write engine: latest-frame-wins queue, FPS cap,
#     duplicate-frame skipping, auto-reconnect after repeated write errors.
#   • Real crossfades between patterns (transition_ms), working intensity
#     (colour saturation), gamma correction, swap / mirror sides.
#   • Scenes run in the background and hand back to the previous pattern.
#   • Smarter reconnects: a light that drops rejoins the running show
#     without restarting the other light. Serialised BLE scanning.
#   • New patterns: Unit-00, Unit-02, Heartbeat, NERV Alert, Third Impact,
#     custom Solid/Breathe/Wave, Shuffle. New "Sync Success" scene.
#   • Sleep timer with fade-out, state saved to disk (--resume), BLE /scan.
#   • Built-in control panel at http://localhost:8765/
#   • Pattern crashes are logged instead of silently killing the show.
# =========================================================

log = logging.getLogger("magi")

# ── DEVICE DATABASE ───────────────────────────────────────
LIGHTS = {
    "Set_1": {
        "name":    "QHM (Green)",
        "address": "36:46:40:1F:54:0C",
        "service": "0000ffd5-0000-1000-8000-00805f9b34fb",
        "uuid":    "0000ffd9-0000-1000-8000-00805f9b34fb",
        "type":    "triones",
        "cmd_on":  bytes([0xCC, 0x23, 0x33]),
        "cmd_off": bytes([0xCC, 0x24, 0x33]),
    },
    "Set_2": {
        "name":    "Melk (Purple)",
        "address": "BE:28:05:00:09:3B",
        "service": "0000fff0-0000-1000-8000-00805f9b34fb",
        "uuid":    "0000fff3-0000-1000-8000-00805f9b34fb",
        "type":    "fff0",
        "cmd_on":  bytes([0x7E, 0x00, 0x04, 0x01, 0x00, 0x00, 0x00, 0x00, 0xEF]),
        "cmd_off": bytes([0x7E, 0x00, 0x04, 0x00, 0x00, 0x00, 0x00, 0x00, 0xEF]),
    },
}
STATE_FILE = Path(__file__).resolve().with_name("magi_state.json")

# ── TRIONES HARDWARE MODES ────────────────────────────────
class HWMode:
    SMOOTH_RAINBOW  = 37
    PULSATING_RGB   = 97
    RGB_STROBE      = 98
    RED_STROBE      = 49
    HARD_RAINBOW    = 56

# ── COLOURS ───────────────────────────────────────────────
PURPLE = (128,   0, 255)
GREEN  = ( 57, 255,  20)
RED    = (255,   0,   0)
BLACK  = (  0,   0,   0)
OCEAN  = (  0, 180, 255)
WHITE  = (255, 255, 255)
ORANGE = (255, 102,   0)
GOLD   = (255, 215,   0)
MAGENTA= (255,   0, 255)
BLUE   = ( 20,  80, 255)

# ── RUNTIME PARAMETERS (POST /params) ─────────────────────
PARAMS = {
    "speed":         1.0,   # animation speed multiplier
    "brightness":    1.0,   # 0..1 master dimmer
    "intensity":     1.0,   # colour saturation: 0 = washed out, 1 = normal, 2 = boosted
    "transition_ms": 600,   # crossfade length when switching patterns
    "gamma":         1.0,   # 1.0 = off, ~2.2 = perceptual (smoother fades on cheap LEDs)
    "max_fps":       25,    # per-device BLE write cap
    "shuffle_s":     60,    # seconds per pattern in shuffle mode
    "swap":          False, # swap left/right colours
    "mirror":        False, # both lights show the left colour
}
PARAM_SPEC = {
    "speed":         (0.05, 5.0, float),
    "brightness":    (0.0, 1.0, float),
    "intensity":     (0.0, 2.0, float),
    "transition_ms": (0, 5000, int),
    "gamma":         (1.0, 3.0, float),
    "max_fps":       (5, 60, int),
    "shuffle_s":     (10, 3600, int),
}
BOOL_PARAMS = ("swap", "mirror")

def apply_params(data):
    """Validate and apply a dict of params. Raises ValueError on bad values."""
    for k, (lo, hi, typ) in PARAM_SPEC.items():
        if k in data:
            PARAMS[k] = max(lo, min(hi, typ(float(data[k]))))
    for k in BOOL_PARAMS:
        if k in data:
            v = data[k]
            if isinstance(v, str):
                v = v.strip().lower() in ("1", "true", "yes", "on")
            PARAMS[k] = bool(v)

# ── GLOBAL STATE ──────────────────────────────────────────
links           = {}        # key -> DeviceLink
current_task    = None
current_pattern = "idle"
BOOT_PATTERN    = None
_boot_triggered = False
hw_owned        = set()     # devices currently running a hardware mode
switch_lock     = None      # created in main()
scan_lock       = None
timer_task      = None
STATE = {
    "custom":       [GREEN, PURPLE],  # colours used by solid / custom_* patterns
    "shuffle_now":  None,
    "fade_mult":    1.0,              # used by sleep timer + blackout fade
    "timer_end":    None,
    "timer_fade_s": 0,
    "started":      time.time(),
}

# ── COLOUR / MATH HELPERS ────────────────────────────────
def clamp(x, lo=0, hi=255):
    return max(lo, min(hi, int(x)))

def hsv(h, s=1.0, v=1.0):
    r, g, b = colorsys.hsv_to_rgb(h % 1.0, s, v)
    return int(r * 255), int(g * 255), int(b * 255)

def lerp(a, b, t):
    return a + (b - a) * t

def lerp_color(c1, c2, t):
    t = max(0.0, min(1.0, t))
    return tuple(int(lerp(c1[i], c2[i], t)) for i in range(3))

def smoothstep(t):
    t = max(0.0, min(1.0, t))
    return t * t * (3 - 2 * t)

def noise_wave(t):
    return (
        math.sin(t) * 0.5 +
        math.sin(t * 1.73 + 0.4) * 0.3 +
        math.sin(t * 2.31 + 1.2) * 0.2
    )

def spd(base):
    return max(0.02, base / max(0.05, float(PARAMS["speed"])))

def to_hex(c):
    return "#%02x%02x%02x" % tuple(clamp(x) for x in c)

def parse_color(value, default=WHITE):
    """Accepts '#rrggbb', 'rgb', [r,g,b] or {'r':..,'g':..,'b':..}."""
    if value is None:
        return default
    if isinstance(value, str):
        s = value.strip().lstrip("#")
        if len(s) == 3:
            s = "".join(ch * 2 for ch in s)
        if len(s) != 6:
            raise ValueError(f"bad hex colour: {value!r}")
        return tuple(int(s[i:i + 2], 16) for i in (0, 2, 4))
    if isinstance(value, dict):
        return tuple(clamp(value.get(ch, 255)) for ch in ("r", "g", "b"))
    if isinstance(value, (list, tuple)) and len(value) == 3:
        return tuple(clamp(x) for x in value)
    raise ValueError(f"bad colour: {value!r}")

# ── PROTOCOL HELPERS ──────────────────────────────────────
def color_cmd(cfg, r, g, b, brightness=0):
    r = clamp(r); g = clamp(g); b = clamp(b); w = clamp(brightness)
    if cfg["type"] == "triones":
        return bytes([0x56, r, g, b, w, 0xF0, 0xAA])
    return bytes([0x7E, 0x00, 0x05, 0x03, r, g, b, 0x00, 0xEF])

def mode_cmd(mode, speed=0x30):
    return bytes([0xBB, mode & 0xFF, speed & 0xFF, 0x44])

# ── DEVICE LINK (write engine) ────────────────────────────
class DeviceLink:
    """One per light. Commands (power/mode) are sent in order; colour frames
    are coalesced so only the newest frame is ever sent (no BLE backlog)."""

    KEEPALIVE_S = 5.0          # resend an unchanged frame at most this often
    MAX_CONSEC_ERRORS = 40     # force a reconnect after this many failed writes

    def __init__(self, key, cfg):
        self.key, self.cfg = key, cfg
        self.client = None
        self.pending = None
        self.last_sent = None
        self.last_write_t = 0.0
        self.cmds = collections.deque()
        self.wake = asyncio.Event()
        self.writes = 0
        self.errors = 0
        self.consec_errors = 0
        self.last_error = None
        self.connected_at = None

    @property
    def connected(self):
        return self.client is not None and self.client.is_connected

    def set_color(self, data):
        self.pending = data
        self.wake.set()

    def command(self, data, delay=0.0, clear_pending=False):
        if clear_pending:
            self.pending = None
        self.cmds.append((data, delay))
        self.wake.set()

    async def _write(self, data):
        try:
            await self.client.write_gatt_char(self.cfg["uuid"], data, response=False)
            self.writes += 1
            self.consec_errors = 0
            self.last_write_t = time.monotonic()
            return True
        except Exception as e:
            self.errors += 1
            self.consec_errors += 1
            self.last_error = str(e) or type(e).__name__
            if self.consec_errors == 1 or self.consec_errors % 25 == 0:
                log.warning("[%s] write failed (%d in a row): %s", self.key, self.consec_errors, self.last_error)
            if self.consec_errors == self.MAX_CONSEC_ERRORS:
                log.warning("[%s] too many write errors — forcing reconnect", self.key)
                asyncio.create_task(self._force_disconnect())
            return False

    async def _force_disconnect(self):
        try:
            if self.client:
                await self.client.disconnect()
        except Exception:
            pass

    async def run(self):
        while True:
            await self.wake.wait()
            self.wake.clear()
            while True:
                if not self.connected:
                    self.cmds.clear()
                    self.pending = None
                    break
                delay = 0.0
                if self.cmds:
                    data, delay = self.cmds.popleft()
                    is_color = False
                elif self.pending is not None:
                    data, self.pending = self.pending, None
                    is_color = True
                    if data == self.last_sent and time.monotonic() - self.last_write_t < self.KEEPALIVE_S:
                        continue
                else:
                    break
                ok = await self._write(data)
                if is_color:
                    if ok:
                        self.last_sent = data
                else:
                    self.last_sent = None  # power/mode changes state; allow colour resend
                await asyncio.sleep(max(delay, 1.0 / PARAMS["max_fps"]))

# ── OUTPUT ENGINE (targets → crossfade → post-process → links) ──
_targets = {k: BLACK for k in LIGHTS}   # what the pattern asked for
_shown   = {k: BLACK for k in LIGHTS}   # after crossfade, before post-processing
_trans   = {"src": None, "start": 0.0, "dur": 0.0}
_trans_task = None

def post_process(c):
    r, g, b = (max(0.0, min(255.0, float(x))) for x in c)
    inten = PARAMS["intensity"]
    if inten != 1.0:
        grey = 0.299 * r + 0.587 * g + 0.114 * b
        r, g, b = (grey + (x - grey) * inten for x in (r, g, b))
    gamma = PARAMS["gamma"]
    scale = PARAMS["brightness"] * STATE["fade_mult"]
    out = []
    for x in (r, g, b):
        x = max(0.0, min(255.0, x))
        if gamma != 1.0:
            x = 255.0 * (x / 255.0) ** gamma
        out.append(clamp(round(x * scale)))
    return tuple(out)

def _render(key):
    c = _targets[key]
    src = _trans["src"]
    if src is not None and _trans["dur"] > 0:
        p = (time.monotonic() - _trans["start"]) / _trans["dur"]
        if p < 1.0:
            c = lerp_color(src[key], c, smoothstep(p))
    _shown[key] = c
    if key in hw_owned:
        return
    link = links.get(key)
    if link:
        link.set_color(color_cmd(LIGHTS[key], *post_process(c)))

def refresh_outputs():
    for k in LIGHTS:
        _render(k)

def begin_transition():
    global _trans_task
    dur = PARAMS["transition_ms"] / 1000.0
    if dur <= 0:
        _trans["src"] = None
        return
    _trans.update(src=dict(_shown), start=time.monotonic(), dur=dur)
    if _trans_task is None or _trans_task.done():
        _trans_task = asyncio.create_task(_transition_ticker())

async def _transition_ticker():
    # keeps crossfades smooth even for patterns that rarely send frames
    while _trans["src"] is not None:
        if time.monotonic() - _trans["start"] >= _trans["dur"]:
            _trans["src"] = None
        refresh_outputs()
        await asyncio.sleep(1 / 30)

# ── SEND API (used by patterns) ───────────────────────────
async def write(key, data):
    """Raw write, kept for compatibility — queued as an ordered command."""
    link = links.get(key)
    if link:
        link.command(data)

async def send_color(key, r, g, b, brightness=0):
    _targets[key] = (r, g, b)
    _render(key)

async def send_both(c1, c2=None):
    if c2 is None:
        c2 = c1
    if PARAMS["mirror"]:
        c2 = c1
    if PARAMS["swap"]:
        c1, c2 = c2, c1
    for i, k in enumerate(LIGHTS):
        _targets[k] = c1 if i % 2 == 0 else c2
    refresh_outputs()

async def send_mode(key, mode, speed=0x30):
    if LIGHTS[key]["type"] == "triones":
        hw_owned.add(key)
        await write(key, mode_cmd(mode, speed))

def hw_speed(base):
    # Triones speed byte: lower = faster
    return clamp(base / max(0.05, PARAMS["speed"]), 1, 255)

async def power_on_all():
    for link in links.values():
        link.command(link.cfg["cmd_on"], delay=0.3)

async def power_off_all():
    for link in links.values():
        link.command(link.cfg["cmd_off"], clear_pending=True)

def any_connected():
    return any(l.connected for l in links.values())

def connection_status():
    return {k: bool(links.get(k) and links[k].connected) for k in LIGHTS}

# ── ORIGINAL SOFTWARE PATTERNS ───────────────────────────
async def pattern_synchro_test():
    log.info("Initiating Synchro Test...")
    delay = 0.5
    while delay > 0.08:
        await send_both(GREEN, PURPLE); await asyncio.sleep(spd(delay))
        await send_both(PURPLE, GREEN); await asyncio.sleep(spd(delay))
        delay *= 0.9
    while True:
        await send_both(GREEN, PURPLE); await asyncio.sleep(spd(1.0))

async def pattern_lilin_breath():
    log.info("Running Pulse of the Lilin...")
    steps = 60
    while True:
        for i in range(steps):
            r = i / steps
            await send_both(tuple(GREEN[j] * r for j in range(3)), tuple(PURPLE[j] * (1 - r) for j in range(3)))
            await asyncio.sleep(spd(0.10))
        for i in range(steps):
            r = i / steps
            await send_both(tuple(GREEN[j] * (1 - r) for j in range(3)), tuple(PURPLE[j] * r for j in range(3)))
            await asyncio.sleep(spd(0.10))

async def pattern_emergency():
    log.info("EMERGENCY: BERSERK MODE")
    while True:
        await send_both(RED);   await asyncio.sleep(spd(0.5))
        await send_both(BLACK); await asyncio.sleep(spd(0.5))

async def pattern_static():
    log.info("Standard Setup Confirmed.")
    while True:
        await send_both(GREEN, PURPLE)
        await asyncio.sleep(2)

async def pattern_tidal_wave():
    log.info("Running Tidal Wave...")
    t, SPEED, PHASE = 0.0, 0.035, math.pi * 0.75
    def wave_color(w):
        if w < 0.5:
            return lerp_color(GREEN, OCEAN, w * 2)
        return lerp_color(OCEAN, PURPLE, (w - 0.5) * 2)
    def mw(ph):
        raw = math.sin(t + ph) * 0.65 + math.sin(t * 1.8 + ph + 0.9) * 0.35
        return (raw + 1) / 2
    while True:
        await send_both(wave_color(mw(0)), wave_color(mw(PHASE)))
        t += SPEED * PARAMS["speed"]
        await asyncio.sleep(0.05)

async def pattern_evangelion():
    log.info("EVA-01 AWAKENING SEQUENCE")
    t = 0.0
    while True:
        env = math.sin(t * 0.8) ** 2
        intensity = 0.2 + 0.8 * env
        if env > 0.92:
            await send_both(WHITE)
        else:
            await send_both(tuple(int(c * intensity) for c in GREEN), tuple(int(c * intensity) for c in PURPLE))
        t += 0.07 * PARAMS["speed"]
        await asyncio.sleep(0.05)

# ── MAGI v3 PATTERNS ─────────────────────────────────────
async def pattern_at_field():
    log.info("Deploying A.T. Field...")
    while True:
        for i in range(90):
            t = i / 90
            pulse = math.sin(t * math.pi)
            gold = (255, int(120 + pulse * 135), int(pulse * 40))
            edge = max(0, (pulse - 0.82) * 800)
            await send_both((clamp(gold[0] + edge), clamp(gold[1] + edge), clamp(gold[2] + edge)))
            await asyncio.sleep(spd(0.02))

async def pattern_dummy_plug():
    log.info("DUMMY SYSTEM ENGAGED")
    palette = [PURPLE, RED, ORANGE, WHITE, BLACK]
    while True:
        base1, base2 = random.choice(palette), random.choice(palette)
        flick1 = tuple(clamp(c + random.randint(-50, 50)) for c in base1)
        flick2 = tuple(clamp(c + random.randint(-80, 80)) for c in base2)
        if random.random() > 0.94: flick1 = WHITE
        if random.random() > 0.97: flick2 = RED
        await send_both(flick1, flick2)
        await asyncio.sleep(spd(random.uniform(0.02, 0.12)))

async def pattern_magi():
    log.info("MAGI COMPUTATION ACTIVE")
    colours = [GREEN, ORANGE, RED, OCEAN, WHITE, PURPLE]
    t = 0.0
    while True:
        i1 = int((math.sin(t) + 1) * 2.5)
        i2 = int((math.sin(t + 1.7) + 1) * 2.5)
        await send_both(colours[i1 % len(colours)], colours[i2 % len(colours)])
        t += 0.35 * PARAMS["speed"]
        await asyncio.sleep(0.06)

async def pattern_angel_arrival():
    log.info("ANGEL DETECTED")
    while True:
        for _ in range(10):
            await send_both(BLACK); await asyncio.sleep(spd(0.15))
        for i in range(100):
            k = (i / 100) ** 2
            await send_both((int(40 * k), int(120 * k), int(255 * k)))
            await asyncio.sleep(spd(0.03))
        for _ in range(4):
            await send_both(WHITE); await asyncio.sleep(spd(0.05))
        for i in range(80):
            pulse = (math.sin(i * 0.25) + 1) / 2
            await send_both((int(255 * pulse), 0, int(40 * pulse)))
            await asyncio.sleep(spd(0.04))

async def pattern_longinus():
    log.info("SPEAR OF LONGINUS")
    t = 0.0
    while True:
        c1 = hsv((t * 0.008) % 1.0)
        c2 = hsv((t * 0.008 + 0.18) % 1.0)
        await send_both((255, int(c1[1] * 0.3), int(c1[2] * 0.5)), (255, int(c2[1] * 0.3), int(c2[2] * 0.5)))
        t += PARAMS["speed"]
        await asyncio.sleep(0.03)

async def pattern_lcl():
    log.info("LCL IMMERSION")
    t = 0.0
    while True:
        w1 = (noise_wave(t) + 1) / 2
        w2 = (noise_wave(t + 2.4) + 1) / 2
        await send_both(lerp_color((255, 40, 0), ORANGE, w1), lerp_color((255, 40, 0), ORANGE, w2))
        t += 0.03 * PARAMS["speed"]
        await asyncio.sleep(0.04)

async def pattern_sync_ratio():
    log.info("SYNCHRONIZATION RATIO INCREASING")
    chaos, t = 1.0, 0.0
    while True:
        phase_error = math.sin(t * 0.4) * chaos
        p1 = (math.sin(t) + 1) / 2
        p2 = (math.sin(t + phase_error) + 1) / 2
        await send_both(lerp_color(PURPLE, GREEN, p1), lerp_color(PURPLE, GREEN, p2))
        chaos *= 0.999
        t += 0.08 * PARAMS["speed"]
        await asyncio.sleep(0.04)

async def pattern_plasma_core():
    log.info("S² ENGINE PLASMA CORE")
    t = 0.0
    while True:
        c1 = hsv(0.72 + 0.04 * math.sin(t), 1.0, 0.45 + 0.55 * ((noise_wave(t) + 1) / 2))
        c2 = hsv(0.33 + 0.05 * math.sin(t + 1.6), 1.0, 0.45 + 0.55 * ((noise_wave(t + 2) + 1) / 2))
        await send_both(c1, c2)
        t += 0.05 * PARAMS["speed"]
        await asyncio.sleep(0.035)

# ── NEW v5 PATTERNS ──────────────────────────────────────
async def pattern_unit00():
    log.info("UNIT-00 // PROTOTYPE ACTIVATION")
    deep, pale = (10, 40, 170), (190, 225, 255)
    t = 0.0
    while True:
        w1 = (math.sin(t) + 1) / 2
        w2 = (math.sin(t + math.pi * 0.6) + 1) / 2
        await send_both(lerp_color(deep, pale, w1 ** 1.5), lerp_color(deep, pale, w2 ** 1.5))
        t += 0.025 * PARAMS["speed"]
        await asyncio.sleep(0.04)

async def pattern_unit02():
    log.info("UNIT-02 // PRODUCTION MODEL")
    hot = (255, 220, 180)
    t = 0.0
    while True:
        c1 = lerp_color(RED, ORANGE, (noise_wave(t * 2.0) + 1) / 2)
        c2 = lerp_color(RED, ORANGE, (noise_wave(t * 2.0 + 1.3) + 1) / 2)
        if random.random() < 0.025: c1 = hot
        if random.random() < 0.025: c2 = hot
        await send_both(c1, c2)
        t += 0.06 * PARAMS["speed"]
        await asyncio.sleep(0.035)

def _beat(phase):
    """Two-peak 'lub-dub' envelope over one 0..1 cycle."""
    return max(math.exp(-((phase - 0.08) / 0.045) ** 2),
               0.65 * math.exp(-((phase - 0.30) / 0.05) ** 2))

async def pattern_heartbeat():
    log.info("PILOT VITALS MONITOR")
    phase = 0.0
    while True:
        e1 = 0.05 + 0.95 * _beat(phase)
        e2 = 0.05 + 0.95 * _beat((phase - 0.06) % 1.0)
        await send_both(tuple(c * e1 for c in RED), tuple(c * e2 for c in (200, 0, 60)))
        phase = (phase + 0.03 * PARAMS["speed"]) % 1.0   # ~60 bpm at speed 1
        await asyncio.sleep(0.03)

async def pattern_nerv_alert():
    log.info("NERV CONDITION RED")
    t = 0.0
    while True:
        v1 = max(0.0, math.sin(t)) ** 3
        v2 = max(0.0, math.sin(t + math.pi)) ** 3
        await send_both(lerp_color((25, 0, 0), RED, v1), lerp_color((25, 8, 0), ORANGE, v2))
        t += 0.22 * PARAMS["speed"]
        await asyncio.sleep(0.03)

async def pattern_third_impact():
    log.info("THIRD IMPACT")
    glow = (255, 140, 90)
    while True:
        p = 0.0
        while p < 1.0:
            if p < 0.65:                                   # slow crescendo
                k = p / 0.65
                c = lerp_color((30, 0, 0), RED, k / 0.6) if k < 0.6 else lerp_color(RED, glow, (k - 0.6) / 0.4)
                await send_both(c, tuple(x * 0.85 for x in c))
            elif p < 0.85:                                 # unstable flicker
                prob = (p - 0.65) / 0.2
                await send_both(WHITE if random.random() < prob else RED,
                                WHITE if random.random() < prob else RED)
            elif p < 0.9:
                await send_both(WHITE)                     # impact
            else:
                await send_both(BLACK)                     # silence
            p += 0.0025 * PARAMS["speed"]                  # ~16 s per cycle
            await asyncio.sleep(0.04)

async def pattern_solid():
    log.info("MANUAL COLOUR LOCK")
    while True:
        await send_both(*STATE["custom"])
        await asyncio.sleep(2)

async def pattern_custom_breath():
    log.info("CUSTOM BREATH")
    t = 0.0
    while True:
        b = 0.12 + 0.88 * ((math.sin(t) + 1) / 2) ** 1.4
        c1, c2 = STATE["custom"]
        await send_both(tuple(x * b for x in c1), tuple(x * b for x in c2))
        t += 0.04 * PARAMS["speed"]
        await asyncio.sleep(0.04)

async def pattern_custom_wave():
    log.info("CUSTOM WAVE")
    t = 0.0
    while True:
        w = (math.sin(t) + 1) / 2
        c1, c2 = STATE["custom"]
        await send_both(lerp_color(c1, c2, w), lerp_color(c2, c1, w))
        t += 0.035 * PARAMS["speed"]
        await asyncio.sleep(0.04)

async def pattern_shuffle():
    log.info("SHUFFLE — MAGI SELECTING")
    pool = [k for k, v in PATTERNS.items() if v["group"] in ("classic", "magi", "units") and k != "static"]
    last = None
    try:
        while True:
            name = random.choice([p for p in pool if p != last])
            last = name
            STATE["shuffle_now"] = name
            begin_transition()
            try:
                await asyncio.wait_for(PATTERNS[name]["fn"](), timeout=PARAMS["shuffle_s"])
            except asyncio.TimeoutError:
                pass
    finally:
        STATE["shuffle_now"] = None

# ── HARDWARE PATTERNS ───────────────────────────────────
async def pattern_hw_rainbow():
    log.info("Running NERV Rainbow (hardware on triones)...")
    sent_speed = None
    t = 0.0
    while True:
        if PARAMS["speed"] != sent_speed:       # live speed changes
            sent_speed = PARAMS["speed"]
            await send_mode("Set_1", HWMode.SMOOTH_RAINBOW, speed=hw_speed(0x40))
        raw = (math.sin(t) * 0.65 + math.sin(t * 1.8 + 0.9) * 0.35 + 1) / 2
        await send_color("Set_2", *lerp_color(OCEAN, PURPLE, raw))
        t += 0.035 * PARAMS["speed"]
        await asyncio.sleep(0.05)

async def pattern_hw_rgb_strobe():
    log.info("Running SEELE Strobe (hardware on triones)...")
    sent_speed = None
    while True:
        if PARAMS["speed"] != sent_speed:
            sent_speed = PARAMS["speed"]
            await send_mode("Set_1", HWMode.RGB_STROBE, speed=hw_speed(0x10))
        await send_color("Set_2", *RED);   await asyncio.sleep(spd(0.4))
        await send_color("Set_2", *BLACK); await asyncio.sleep(spd(0.4))

# ── PATTERN METADATA ─────────────────────────────────────
def _p(fn, label, theme, group, hw=False):
    return {"fn": fn, "label": label, "theme": theme, "group": group, "hw": hw}

PATTERNS = {
    "synchro":       _p(pattern_synchro_test,  "SYNCHRO TEST",      "green",  "classic"),
    "breath":        _p(pattern_lilin_breath,  "LILIN BREATH",      "purple", "classic"),
    "berserk":       _p(pattern_emergency,     "BERSERK",           "red",    "classic"),
    "static":        _p(pattern_static,        "STATIC",            "orange", "classic"),
    "tidal":         _p(pattern_tidal_wave,    "TIDAL WAVE",        "cyan",   "classic"),
    "evangelion":    _p(pattern_evangelion,    "AWAKENING",         "white",  "classic"),
    "atfield":       _p(pattern_at_field,      "A.T. FIELD",        "gold",   "magi"),
    "dummy":         _p(pattern_dummy_plug,    "DUMMY PLUG",        "red",    "magi"),
    "magi":          _p(pattern_magi,          "MAGI COMPUTATION",  "orange", "magi"),
    "angel":         _p(pattern_angel_arrival, "ANGEL ARRIVAL",     "blue",   "magi"),
    "longinus":      _p(pattern_longinus,      "SPEAR OF LONGINUS", "red",    "magi"),
    "lcl":           _p(pattern_lcl,           "LCL IMMERSION",     "orange", "magi"),
    "sync_ratio":    _p(pattern_sync_ratio,    "SYNC RATIO",        "green",  "magi"),
    "plasma":        _p(pattern_plasma_core,   "S² ENGINE",         "purple", "magi"),
    "unit00":        _p(pattern_unit00,        "UNIT-00",           "blue",   "units"),
    "unit02":        _p(pattern_unit02,        "UNIT-02",           "red",    "units"),
    "heartbeat":     _p(pattern_heartbeat,     "PILOT VITALS",      "red",    "units"),
    "nerv_alert":    _p(pattern_nerv_alert,    "NERV ALERT",        "orange", "units"),
    "third_impact":  _p(pattern_third_impact,  "THIRD IMPACT",      "white",  "units"),
    "solid":         _p(pattern_solid,         "SOLID COLOUR",      "white",  "custom"),
    "custom_breath": _p(pattern_custom_breath, "CUSTOM BREATHE",    "purple", "custom"),
    "custom_wave":   _p(pattern_custom_wave,   "CUSTOM WAVE",       "cyan",   "custom"),
    "shuffle":       _p(pattern_shuffle,       "SHUFFLE",           "gold",   "meta"),
    "rainbow":       _p(pattern_hw_rainbow,    "RAINBOW",           "gold",   "hardware", hw=True),
    "strobe":        _p(pattern_hw_rgb_strobe, "SEELE STROBE",      "pink",   "hardware", hw=True),
}
CUSTOM_PATTERNS = ("solid", "custom_breath", "custom_wave")

# Backwards-compatible alias for older code references.
PATTERN_MAP = {k: v["fn"] for k, v in PATTERNS.items()}

# ── CINEMATIC SCENES ─────────────────────────────────────
async def scene_step(c1, c2=None, duration=0.25):
    await send_both(c1, c2)
    await asyncio.sleep(max(0.01, duration))

async def scene_eva_launch():
    log.info("EVA LAUNCH SEQUENCE")
    for _ in range(2):
        await scene_step(RED, duration=0.18)
        await scene_step(BLACK, duration=0.12)
    await scene_step(WHITE, duration=0.08)
    await scene_step(PURPLE, GREEN, duration=0.8)
    await scene_step(GREEN, PURPLE, duration=1.2)

async def scene_angel_alert():
    log.info("ANGEL ALERT SEQUENCE")
    for _ in range(3):
        await scene_step(BLUE, duration=0.25)
        await scene_step(BLACK, duration=0.12)
    await scene_step(WHITE, duration=0.08)
    for _ in range(6):
        await scene_step(RED, duration=0.16)
        await scene_step(BLACK, duration=0.10)

async def scene_sync_success():
    log.info("SYNCHRONISATION SUCCESSFUL")
    for i in range(30):
        w = i / 29
        await scene_step(lerp_color(PURPLE, GREEN, w), lerp_color(RED, GREEN, w), duration=0.04)
    for _ in range(3):
        await scene_step(WHITE, duration=0.06)
        await scene_step(GREEN, duration=0.12)
    await scene_step(GREEN, duration=1.0)

async def scene_blackout():
    log.info("BLACKOUT SEQUENCE")
    try:
        for level in range(20, -1, -1):   # fades whatever is currently showing
            STATE["fade_mult"] = level / 20
            refresh_outputs()
            await asyncio.sleep(0.05)
        await power_off_all()
    finally:
        STATE["fade_mult"] = 1.0

SCENES = {
    "launch":       {"fn": scene_eva_launch,   "label": "EVA LAUNCH",   "theme": "purple", "resume": True,  "power_on": True},
    "angel_alert":  {"fn": scene_angel_alert,  "label": "ANGEL ALERT",  "theme": "blue",   "resume": True,  "power_on": True},
    "sync_success": {"fn": scene_sync_success, "label": "SYNC SUCCESS", "theme": "green",  "resume": True,  "power_on": True},
    "blackout":     {"fn": scene_blackout,     "label": "BLACKOUT",     "theme": "orange", "resume": False, "power_on": False},
}

# ── PATTERN / SCENE SWITCHING ─────────────────────────────
async def cancel_current_pattern():
    global current_task
    if current_task and not current_task.done() and current_task is not asyncio.current_task():
        current_task.cancel()
        try:
            await current_task
        except (asyncio.CancelledError, Exception):
            pass

async def _pattern_runner(name):
    try:
        await PATTERNS[name]["fn"]()
    except asyncio.CancelledError:
        raise
    except Exception:
        log.exception("Pattern '%s' crashed", name)

async def activate_pattern(name, transition=True):
    global current_task, current_pattern
    async with switch_lock:
        await cancel_current_pattern()
        hw_owned.clear()
        if transition:
            begin_transition()
        current_pattern = name
        await power_on_all()
        current_task = asyncio.create_task(_pattern_runner(name))
    log.info("Pattern → %s", name)
    schedule_save()

async def activate_scene(name):
    global current_task, current_pattern
    async with switch_lock:
        prev = current_pattern
        if prev.startswith("scene:"):
            prev = STATE.get("scene_return", "idle")
        await cancel_current_pattern()
        hw_owned.clear()
        _trans["src"] = None          # scenes are meant to be punchy
        STATE["scene_return"] = prev
        current_pattern = "scene:" + name
        if SCENES[name]["power_on"]:
            await power_on_all()
        current_task = asyncio.create_task(_run_scene(name, prev))

async def _run_scene(name, prev):
    global current_pattern
    try:
        await SCENES[name]["fn"]()
    except asyncio.CancelledError:
        raise
    except Exception:
        log.exception("Scene '%s' crashed", name)
    if name == "blackout":
        current_pattern = "idle"
        schedule_save()
    elif SCENES[name]["resume"] and prev in PATTERNS:
        asyncio.create_task(activate_pattern(prev))

async def go_idle(power_off=True):
    global current_pattern
    async with switch_lock:
        await cancel_current_pattern()
        hw_owned.clear()
        _trans["src"] = None
        current_pattern = "idle"
        if power_off:
            await power_off_all()
    schedule_save()

async def _boot_activate():
    await asyncio.sleep(2)   # give the other light a moment to connect too
    log.info("Boot pattern: %s", BOOT_PATTERN)
    await activate_pattern(BOOT_PATTERN, transition=False)

# ── SLEEP TIMER ───────────────────────────────────────────
async def _sleep_timer(seconds, fade_s):
    try:
        await asyncio.sleep(max(0.0, seconds - fade_s))
        steps = max(1, int(fade_s * 20))
        for i in range(steps):
            STATE["fade_mult"] = 1.0 - (i + 1) / steps
            refresh_outputs()
            await asyncio.sleep(fade_s / steps)
        log.info("Sleep timer elapsed — lights off")
        await go_idle()
        STATE["fade_mult"] = 1.0
    except asyncio.CancelledError:
        STATE["fade_mult"] = 1.0
        if current_pattern != "idle":
            refresh_outputs()
        raise
    finally:
        STATE["timer_end"] = None

def set_timer(minutes, fade_s=30):
    global timer_task
    if timer_task and not timer_task.done():
        timer_task.cancel()
    if minutes <= 0:
        return
    seconds = minutes * 60.0
    fade_s = max(0.0, min(float(fade_s), seconds))
    STATE["timer_end"] = time.time() + seconds
    STATE["timer_fade_s"] = fade_s
    timer_task = asyncio.create_task(_sleep_timer(seconds, fade_s))

def timer_status():
    if not STATE["timer_end"]:
        return None
    return {"remaining_s": max(0, int(STATE["timer_end"] - time.time())), "fade_s": STATE["timer_fade_s"]}

# ── PERSISTENCE ───────────────────────────────────────────
_save_task = None

def schedule_save():
    global _save_task
    if _save_task is None or _save_task.done():
        _save_task = asyncio.create_task(_save_later())

async def _save_later():
    await asyncio.sleep(1.5)
    write_state()

def write_state():
    pattern = current_pattern
    if pattern.startswith("scene:"):
        pattern = STATE.get("scene_return", "idle")
    data = {"pattern": pattern if pattern in PATTERNS else "idle",
            "params": PARAMS,
            "custom": [to_hex(c) for c in STATE["custom"]]}
    try:
        tmp = STATE_FILE.with_suffix(".tmp")
        tmp.write_text(json.dumps(data, indent=2))
        tmp.replace(STATE_FILE)
    except Exception as e:
        log.warning("Could not save state: %s", e)

def load_state():
    """Restore params/custom colours. Returns the saved pattern name (or None)."""
    try:
        data = json.loads(STATE_FILE.read_text())
    except FileNotFoundError:
        return None
    except Exception as e:
        log.warning("Ignoring unreadable state file: %s", e)
        return None
    try:
        apply_params(data.get("params", {}))
        custom = data.get("custom")
        if custom and len(custom) == 2:
            STATE["custom"] = [parse_color(c) for c in custom]
    except ValueError as e:
        log.warning("Bad value in state file: %s", e)
    p = data.get("pattern")
    return p if p in PATTERNS else None

# ── CONNECTION MANAGER ────────────────────────────────────
def on_connected(link):
    global _boot_triggered
    if BOOT_PATTERN and not _boot_triggered:
        _boot_triggered = True
        asyncio.create_task(_boot_activate())
        return
    if current_pattern == "idle":
        return
    link.command(link.cfg["cmd_on"], delay=0.3)
    if current_pattern in PATTERNS and PATTERNS[current_pattern]["hw"]:
        asyncio.create_task(activate_pattern(current_pattern, transition=False))  # re-send hw mode
    else:
        _render(link.key)   # rejoin the running show with the current frame

async def manage_device(link):
    cfg     = link.cfg
    key     = link.key
    address = cfg["address"].upper()
    retry   = 3
    loop    = asyncio.get_running_loop()

    while True:
        client = None
        try:
            log.info("[%s] Scanning for %s...", key, cfg["name"])
            async with scan_lock:   # concurrent scans break on several BLE stacks
                device = await BleakScanner.find_device_by_address(address, timeout=8)
            if not device:
                log.info("[%s] Not found — retry in %ss", key, retry)
                await asyncio.sleep(retry)
                retry = min(retry * 2, 30)
                continue

            log.info("[%s] Found %s — connecting...", key, device.name or address)
            dropped = asyncio.Event()
            client = BleakClient(device, timeout=15,
                                 disconnected_callback=lambda _c: loop.call_soon_threadsafe(dropped.set))
            await client.connect()
            link.client = client
            link.last_sent = None
            link.consec_errors = 0
            link.connected_at = time.time()
            log.info("[%s] Connected ✓  (%s)", key, cfg["type"])
            retry = 3
            on_connected(link)

            while client.is_connected:
                try:
                    await asyncio.wait_for(dropped.wait(), timeout=5)
                except asyncio.TimeoutError:
                    pass
            log.warning("[%s] Dropped — will retry.", key)

        except asyncio.CancelledError:
            raise
        except Exception as e:
            log.warning("[%s] Error: %s", key, e)
            log.debug("details", exc_info=True)
            await asyncio.sleep(retry)
            retry = min(retry * 2, 30)
        finally:
            link.connected_at = None if not link.connected else link.connected_at

# ── HTTP ──────────────────────────────────────────────────
def cors(r):
    r.headers["Access-Control-Allow-Origin"]  = "*"
    r.headers["Access-Control-Allow-Methods"] = "GET, POST, DELETE, OPTIONS"
    r.headers["Access-Control-Allow-Headers"] = "Content-Type"
    return r

@web.middleware
async def cors_middleware(request, handler):
    if request.method == "OPTIONS":
        return cors(web.Response(status=204))
    try:
        resp = await handler(request)
    except web.HTTPException as e:
        resp = web.json_response({"error": e.reason}, status=e.status)
    return cors(resp)

def jr(data, status=200):
    return web.json_response(data, status=status)

async def read_body(request):
    if not request.can_read_body:
        return {}
    try:
        data = await request.json()
    except Exception:
        raise ValueError("body must be JSON")
    if not isinstance(data, dict):
        raise ValueError("body must be a JSON object")
    return data

def pattern_list():
    return {k: {"label": v["label"], "theme": v["theme"], "group": v["group"], "hw": v["hw"]}
            for k, v in PATTERNS.items()}

def device_info():
    out = {}
    for k, cfg in LIGHTS.items():
        link = links.get(k)
        out[k] = {
            "name":      cfg["name"],
            "type":      cfg["type"],
            "connected": bool(link and link.connected),
            "color":     to_hex(post_process(_shown[k])),
            "hw":        k in hw_owned,
            "writes":    link.writes if link else 0,
            "errors":    link.errors if link else 0,
            "last_error": link.last_error if link else None,
            "uptime_s":  int(time.time() - link.connected_at) if link and link.connected and link.connected_at else 0,
        }
    return out

async def handle_index(request):
    return web.Response(text=INDEX_HTML, content_type="text/html")

async def handle_status(request):
    label = PATTERNS[current_pattern]["label"] if current_pattern in PATTERNS else current_pattern.upper()
    return jr({
        "pattern":     current_pattern,
        "label":       label,
        "connected":   any_connected(),
        "devices":     connection_status(),
        "device_info": device_info(),
        "params":      PARAMS,
        "custom":      [to_hex(c) for c in STATE["custom"]],
        "shuffle_now": STATE["shuffle_now"],
        "timer":       timer_status(),
        "patterns":    {k: {"label": v["label"], "theme": v["theme"]} for k, v in PATTERNS.items()},
    })

async def handle_patterns(request):
    return jr({
        "patterns":   pattern_list(),
        "scenes":     list(SCENES.keys()),
        "scene_info": {k: {"label": v["label"], "theme": v["theme"]} for k, v in SCENES.items()},
    })

async def handle_pattern(request):
    name = request.match_info["pattern"]
    if name not in PATTERNS:
        return jr({"error": "unknown pattern"}, 404)
    await activate_pattern(name)
    # Allowed while disconnected: lights pick the pattern up when they connect.
    return jr({"status": "ok", "pattern": name, "label": PATTERNS[name]["label"], "connected": any_connected()})

async def handle_scene(request):
    if not any_connected():
        return jr({"error": "no devices connected"}, 503)
    name = request.match_info["scene"]
    if name not in SCENES:
        return jr({"error": "unknown scene"}, 404)
    await activate_scene(name)
    return jr({"status": "ok", "scene": name, "pattern": current_pattern})

async def handle_power(request):
    action = request.match_info["action"]
    if action == "on":
        await power_on_all()
        refresh_outputs()
        return jr({"status": "ok", "power": "on"})
    if action == "off":
        await power_off_all()
        return jr({"status": "ok", "power": "off"})
    return jr({"error": "unknown power action"}, 404)

async def handle_color(request):
    """Body: {"hex": "#ff6600"} or {"r":..,"g":..,"b":..}
       optional: "hex2" (second light), "device": "Set_1"/"Set_2",
                 "pattern": "solid" | "custom_breath" | "custom_wave"."""
    try:
        data = await read_body(request)
        c1 = parse_color(data.get("hex") or data.get("color") or data)
        c2_raw = data.get("hex2") or data.get("color2")
        c2 = parse_color(c2_raw) if c2_raw else None
    except (ValueError, TypeError) as e:
        return jr({"error": f"bad body: {e}"}, 400)

    device = data.get("device")
    custom = list(STATE["custom"])
    if device:
        if device not in LIGHTS:
            return jr({"error": "unknown device"}, 404)
        custom[list(LIGHTS).index(device) % 2] = c1
    else:
        custom = [c1, c2 or c1]
    STATE["custom"] = custom

    target = data.get("pattern") or (current_pattern if current_pattern in CUSTOM_PATTERNS else "solid")
    if target not in CUSTOM_PATTERNS:
        return jr({"error": "pattern must be one of " + ", ".join(CUSTOM_PATTERNS)}, 400)
    if current_pattern == target:
        if target == "solid":
            await send_both(*custom)   # instant update while dragging a picker
        schedule_save()
    else:
        await activate_pattern(target)
    r, g, b = custom[0]
    return jr({"status": "ok", "r": r, "g": g, "b": b,
               "custom": [to_hex(c) for c in custom], "pattern": current_pattern})

async def handle_params(request):
    try:
        apply_params(await read_body(request))
    except (ValueError, TypeError) as e:
        return jr({"error": str(e)}, 400)
    if current_pattern != "idle":
        refresh_outputs()   # brightness / gamma / swap apply instantly
    schedule_save()
    return jr({"status": "ok", "params": PARAMS})

async def handle_timer(request):
    if request.method == "DELETE":
        set_timer(0)
    elif request.method == "POST":
        try:
            data = await read_body(request)
            set_timer(float(data.get("minutes", 0)), float(data.get("fade_s", 30)))
        except (ValueError, TypeError) as e:
            return jr({"error": str(e)}, 400)
    await asyncio.sleep(0)
    return jr({"status": "ok", "timer": timer_status()})

async def handle_scan(request):
    results = await scan_nearby(timeout=5)
    return jr({"devices": results})

async def handle_shutdown(request):
    set_timer(0)
    await go_idle()
    log.info("System Offline.")
    return jr({"status": "ok", "pattern": "idle"})

async def scan_nearby(timeout=5.0):
    async with scan_lock:
        found = await BleakScanner.discover(timeout=timeout, return_adv=True)
    rows = []
    for addr, (dev, adv) in found.items():
        rows.append({"address": addr, "name": dev.name or adv.local_name,
                     "rssi": adv.rssi, "services": list(adv.service_uuids or [])})
    rows.sort(key=lambda r: r["rssi"] or -999, reverse=True)
    return rows

# ── CONTROL PANEL ─────────────────────────────────────────
INDEX_HTML = r"""<!doctype html><html lang=en><head><meta charset=utf-8>
<meta name=viewport content="width=device-width,initial-scale=1">
<title>MAGI // Terminal Dogma</title>
<style>
:root{--bg:#07080a;--panel:#0e1013;--line:#262a31;--txt:#d9dde3;--dim:#7d848f;--org:#ff6a00;--grn:#39ff14;--pur:#8a2be2;--red:#ff2a2a}
*{box-sizing:border-box}body{margin:0;background:var(--bg);color:var(--txt);font:14px/1.4 ui-monospace,Consolas,Menlo,monospace}
header{padding:14px 20px;border-bottom:2px solid var(--org);display:flex;flex-wrap:wrap;gap:18px;align-items:center;justify-content:space-between}
h1{margin:0;font-size:18px;letter-spacing:.2em;color:var(--org)}h1 small{display:block;color:var(--dim);font-size:11px;letter-spacing:.12em}
.devs{display:flex;gap:18px}.dev{display:flex;gap:10px;align-items:center}
.sw{width:38px;height:38px;border:1px solid var(--line);border-radius:4px;transition:background .2s}
.dot{width:8px;height:8px;border-radius:50%;background:var(--red);display:inline-block}.dot.on{background:var(--grn);box-shadow:0 0 6px var(--grn)}
main{display:grid;gap:14px;padding:14px;grid-template-columns:repeat(auto-fit,minmax(320px,1fr));max-width:1200px;margin:auto}
section{background:var(--panel);border:1px solid var(--line);padding:14px}
h2{margin:0 0 10px;font-size:11px;letter-spacing:.25em;color:var(--dim);text-transform:uppercase}
.gl{color:var(--dim);font-size:11px;letter-spacing:.2em;margin:12px 0 6px}
.grid{display:grid;grid-template-columns:repeat(auto-fill,minmax(140px,1fr));gap:6px}
button{background:#15181c;color:var(--txt);border:1px solid var(--line);border-left:3px solid var(--c,var(--org));padding:9px 8px;font:inherit;font-size:12px;text-align:left;cursor:pointer;letter-spacing:.05em}
button:hover{background:#1d2127}button.active{background:var(--c,var(--org));color:#000;font-weight:bold}
.row{display:flex;gap:8px;align-items:center;margin:7px 0;flex-wrap:wrap}label{min-width:112px;color:var(--dim);font-size:12px}
input[type=range]{flex:1;accent-color:var(--org)}output{width:52px;text-align:right}
input[type=color]{width:56px;height:36px;border:1px solid var(--line);background:none;padding:0;cursor:pointer}
input[type=number]{width:72px;background:#15181c;color:var(--txt);border:1px solid var(--line);padding:7px;font:inherit}
.sub{color:var(--dim);font-size:12px}#msg{color:var(--org);min-height:1.2em;font-size:12px}#pat{font-size:13px}
</style></head><body>
<header><h1>TERMINAL DOGMA<small>MAGI LIGHT CONTROL SYSTEM v5</small></h1>
<div class=devs id=devs></div><div><div id=pat></div><div id=msg></div></div></header>
<main>
<section style="grid-column:1/-1"><h2>Patterns</h2><div id=groups></div></section>
<section><h2>Scenes</h2><div class=grid id=scenes></div></section>
<section><h2>Parameters</h2><div id=params></div>
<div class=row><label>Swap sides</label><input type=checkbox id=swap><label>Mirror</label><input type=checkbox id=mirror></div></section>
<section><h2>Manual colour</h2>
<div class=row><label style="min-width:0">Left</label><input type=color id=c1 value="#39ff14"><label style="min-width:0;margin-left:14px">Right</label><input type=color id=c2 value="#8000ff"></div>
<div class=row><button data-cp=solid style="--c:#e8e8e8">SOLID</button><button data-cp=custom_breath style="--c:#8a2be2">BREATHE</button><button data-cp=custom_wave style="--c:#00e5ff">WAVE</button></div></section>
<section><h2>Power &amp; sleep timer</h2>
<div class=row><button data-power=on style="--c:#39ff14">POWER ON</button><button data-power=off style="--c:#ff2a2a">POWER OFF</button><button id=shutdown style="--c:#ff2a2a">SHUTDOWN</button></div>
<div class=row><label>Lights off in</label><input type=number id=tmin value=30 min=1> <span class=sub>min</span><button id=tset>SET</button><button id=tclr>CANCEL</button></div>
<div class=sub id=tstat></div></section>
</main>
<script>
const $=s=>document.querySelector(s);
const THEME={green:'#39ff14',purple:'#8a2be2',red:'#ff2a2a',orange:'#ff6a00',cyan:'#00e5ff',white:'#e8e8e8',gold:'#ffd700',pink:'#ff4fa3',blue:'#2f6bff'};
const SLIDERS=[['speed','Speed',0.05,5,0.05],['brightness','Brightness',0,1,0.01],['intensity','Intensity',0,2,0.05],['transition_ms','Crossfade ms',0,5000,50],['gamma','Gamma',1,3,0.05],['shuffle_s','Shuffle every s',10,600,5]];
const touched={},tq={};let cur='';
function flash(t){$('#msg').textContent=t;clearTimeout(flash.t);flash.t=setTimeout(()=>$('#msg').textContent='',3500)}
async function api(path,body,method){
  const o={method:method||(body!==undefined?'POST':'GET')};
  if(body!==undefined){o.headers={'Content-Type':'application/json'};o.body=JSON.stringify(body)}
  try{const r=await fetch(path,o);const j=await r.json().catch(()=>({}));if(!r.ok)flash(j.error||('HTTP '+r.status));return j}
  catch(e){flash('MAGI server unreachable');return null}
}
function throttle(k,fn){if(tq[k]){tq[k].next=fn;return}tq[k]={};fn();setTimeout(()=>{const n=tq[k].next;delete tq[k];if(n)n()},150)}
function btn(label,color,fn){const b=document.createElement('button');b.textContent=label;b.style.setProperty('--c',color);b.onclick=fn;return b}
function fmt(s){const m=Math.floor(s/60);return m+'m '+String(s%60).padStart(2,'0')+'s'}
function colours(){return {hex:$('#c1').value,hex2:$('#c2').value}}
async function init(){
  const p=await api('/patterns');if(!p){setTimeout(init,2000);return}
  const groups={};for(const [k,v] of Object.entries(p.patterns)){(groups[v.group]=groups[v.group]||[]).push([k,v])}
  for(const [g,items] of Object.entries(groups)){
    const h=document.createElement('div');h.className='gl';h.textContent=g.toUpperCase();$('#groups').appendChild(h);
    const d=document.createElement('div');d.className='grid';
    for(const [k,v] of items){const b=btn(v.label,THEME[v.theme]||'#ff6a00',()=>api('/pattern/'+k,{}));b.dataset.pattern=k;d.appendChild(b)}
    $('#groups').appendChild(d)}
  for(const [k,v] of Object.entries(p.scene_info||{}))$('#scenes').appendChild(btn(v.label,THEME[v.theme]||'#ff6a00',()=>api('/scene/'+k,{})));
  for(const [k,l,mn,mx,st] of SLIDERS){
    const row=document.createElement('div');row.className='row';
    row.innerHTML=`<label>${l}</label><input type=range min=${mn} max=${mx} step=${st} id=p_${k}><output id=o_${k}></output>`;
    $('#params').appendChild(row);const i=row.querySelector('input');
    i.oninput=()=>{$('#o_'+k).textContent=i.value;touched[k]=Date.now();throttle(k,()=>api('/params',{[k]:parseFloat(i.value)}))}}
  for(const k of ['swap','mirror'])$('#'+k).onchange=e=>api('/params',{[k]:e.target.checked});
  document.querySelectorAll('[data-cp]').forEach(b=>b.onclick=()=>api('/color',{...colours(),pattern:b.dataset.cp}));
  for(const id of ['#c1','#c2'])$(id).oninput=()=>{touched.colour=Date.now();if(['solid','custom_breath','custom_wave'].includes(cur))throttle('colour',()=>api('/color',{...colours(),pattern:cur}))};
  document.querySelectorAll('[data-power]').forEach(b=>b.onclick=()=>api('/power/'+b.dataset.power,{}));
  $('#shutdown').onclick=()=>api('/shutdown',{});
  $('#tset').onclick=()=>api('/timer',{minutes:parseFloat($('#tmin').value),fade_s:30});
  $('#tclr').onclick=()=>api('/timer',undefined,'DELETE');
  poll()}
async function poll(){
  const s=await api('/status');
  if(s){
    cur=s.pattern;
    $('#pat').textContent='ACTIVE: '+s.label+(s.shuffle_now?'  →  '+s.shuffle_now.toUpperCase():'');
    document.querySelectorAll('[data-pattern]').forEach(b=>b.classList.toggle('active',b.dataset.pattern===s.pattern));
    $('#devs').innerHTML=Object.entries(s.device_info).map(([k,d])=>`<div class=dev><div class=sw style="background:${d.hw?'conic-gradient(red,yellow,lime,cyan,blue,magenta,red)':d.color}"></div><div><span class="dot ${d.connected?'on':''}"></span> ${d.name}<div class=sub>${d.connected?'LINKED':'SEARCHING'}${d.errors?' · '+d.errors+' err':''}</div></div></div>`).join('');
    for(const [k] of SLIDERS){if(Date.now()-(touched[k]||0)>1500){$('#p_'+k).value=s.params[k];$('#o_'+k).textContent=s.params[k]}}
    $('#swap').checked=s.params.swap;$('#mirror').checked=s.params.mirror;
    if(Date.now()-(touched.colour||0)>3000){$('#c1').value=s.custom[0];$('#c2').value=s.custom[1]}
    $('#tstat').textContent=s.timer?'Lights off in '+fmt(s.timer.remaining_s):'No timer set';
  }
  setTimeout(poll,800)}
init();
</script></body></html>"""

# ── MAIN ──────────────────────────────────────────────────
async def main(args):
    global switch_lock, scan_lock, BOOT_PATTERN
    switch_lock = asyncio.Lock()
    scan_lock = asyncio.Lock()

    saved = load_state() if args.resume else None
    if BOOT_PATTERN is None and saved:
        BOOT_PATTERN = saved

    for key, cfg in LIGHTS.items():
        links[key] = DeviceLink(key, cfg)

    app = web.Application(middlewares=[cors_middleware])
    app.router.add_get("/", handle_index)
    for path, h in (("/status", handle_status), ("/shutdown", handle_shutdown)):
        app.router.add_route("GET", path, h)
        app.router.add_route("POST", path, h)
    app.router.add_get("/patterns", handle_patterns)
    app.router.add_get("/scan", handle_scan)
    app.router.add_post("/scene/{scene}", handle_scene)
    app.router.add_post("/power/{action}", handle_power)
    app.router.add_post("/pattern/{pattern}", handle_pattern)
    app.router.add_post("/color", handle_color)
    app.router.add_post("/params", handle_params)
    for m in ("GET", "POST", "DELETE"):
        app.router.add_route(m, "/timer", handle_timer)

    runner = web.AppRunner(app, access_log=None)
    await runner.setup()
    await web.TCPSite(runner, args.host, args.port).start()

    shown_host = "localhost" if args.host in ("127.0.0.1", "0.0.0.0", "localhost") else args.host
    print("\n══════════════════════════════════════════")
    print("  TERMINAL DOGMA — MAGI v5 ONLINE")
    print(f"  Control panel: http://{shown_host}:{args.port}/")
    print("  Patterns:", ", ".join(PATTERNS.keys()))
    if BOOT_PATTERN:
        print("  Boot pattern:", BOOT_PATTERN)
    print("══════════════════════════════════════════\n")

    tasks = []
    for link in links.values():
        tasks.append(asyncio.create_task(link.run()))
        tasks.append(asyncio.create_task(manage_device(link)))

    try:
        await asyncio.Event().wait()
    finally:
        log.info("Shutting down...")
        if args.off_on_exit:
            await power_off_all()
            await asyncio.sleep(0.6)   # let the writers flush the off commands
        await cancel_current_pattern()
        write_state()
        for t in tasks:
            t.cancel()
        for link in links.values():
            if link.client:
                try:
                    await asyncio.wait_for(link.client.disconnect(), timeout=3)
                except Exception:
                    pass
        await runner.cleanup()

async def scan_and_print():
    global scan_lock
    scan_lock = asyncio.Lock()
    print("Scanning for 8 seconds...")
    for r in await scan_nearby(timeout=8):
        known = next((k for k, c in LIGHTS.items() if c["address"].upper() == r["address"].upper()), "")
        print(f"{r['rssi']!s:>5} dBm  {r['address']}  {r['name'] or '-':<24} {known}")

if __name__ == "__main__":
    parser = argparse.ArgumentParser(description="MAGI BLE Light Controller v5")
    parser.add_argument("--pattern", choices=list(PATTERNS.keys()), default=None,
                        help="Pattern to activate on boot")
    parser.add_argument("--resume", action="store_true",
                        help="Restore last pattern, colours and parameters from magi_state.json")
    parser.add_argument("--host", default="localhost",
                        help="Bind address (use 0.0.0.0 to control from your phone on the LAN)")
    parser.add_argument("--port", type=int, default=8765)
    parser.add_argument("--off-on-exit", action="store_true", help="Turn the lights off when the server stops")
    parser.add_argument("--scan", action="store_true", help="List nearby BLE devices and exit")
    parser.add_argument("-v", "--verbose", action="store_true")
    args = parser.parse_args()

    logging.basicConfig(level=logging.DEBUG if args.verbose else logging.INFO,
                        format="%(asctime)s  %(message)s", datefmt="%H:%M:%S")
    logging.getLogger("bleak").setLevel(logging.WARNING)
    logging.getLogger("aiohttp").setLevel(logging.WARNING)

    BOOT_PATTERN = args.pattern
    try:
        asyncio.run(scan_and_print() if args.scan else main(args))
    except KeyboardInterrupt:
        print("\nManual Override Engaged.")
