"""Hardware backend: two round GC9A01 240x240 panels on one SPI bus (Linux spidev + gpiod).

Both panels share clock, data, data/command and reset. Each has its own chip select, which this
module drives as a plain GPIO so a whole pixel transfer stays inside one chip-select window even
though spidev splits it into several writes. The backlight is one PWM channel for both eyes.

Run this file for a wiring check, before starting the eyes:

    python3 -m microduck_eyes.display.gc9a01            test pattern on both panels
    python3 -m microduck_eyes.display.gc9a01 --off      blank the panels and turn the backlight off

Settings live in the [gc9a01] section of eyes.toml (see config.Gc9a01Cfg).
"""
from __future__ import annotations

import glob
import os
import time

import numpy as np

from ..config import Config, Gc9a01Cfg
from .base import Rect
from .effects import to_rgb565_bytes

# Vendor initialisation for the 1.28" 240x240 GC9A01 module: (command, data bytes).
_INIT: tuple[tuple[int, bytes], ...] = (
    (0xEF, b""), (0xEB, b"\x14"), (0xFE, b""), (0xEF, b""), (0xEB, b"\x14"),
    (0x84, b"\x40"), (0x85, b"\xFF"), (0x86, b"\xFF"), (0x87, b"\xFF"), (0x88, b"\x0A"),
    (0x89, b"\x21"), (0x8A, b"\x00"), (0x8B, b"\x80"), (0x8C, b"\x01"), (0x8D, b"\x01"),
    (0x8E, b"\xFF"), (0x8F, b"\xFF"),
    (0xB6, b"\x00\x20"),
    (0x3A, b"\x05"),                     # 16 bits per pixel
    (0x90, b"\x08\x08\x08\x08"), (0xBD, b"\x06"), (0xBC, b"\x00"), (0xFF, b"\x60\x01\x04"),
    (0xC3, b"\x13"), (0xC4, b"\x13"), (0xC9, b"\x22"), (0xBE, b"\x11"), (0xE1, b"\x10\x0E"),
    (0xDF, b"\x21\x0C\x02"),
    (0xF0, b"\x45\x09\x08\x08\x26\x2A"), (0xF1, b"\x43\x70\x72\x36\x37\x6F"),
    (0xF2, b"\x45\x09\x08\x08\x26\x2A"), (0xF3, b"\x43\x70\x72\x36\x37\x6F"),
    (0xED, b"\x1B\x0B"), (0xAE, b"\x77"), (0xCD, b"\x63"),
    (0x70, b"\x07\x07\x04\x0E\x0F\x09\x07\x08\x03"), (0xE8, b"\x34"),
    (0x62, b"\x18\x0D\x71\xED\x70\x70\x18\x0F\x71\xEF\x70\x70"),
    (0x63, b"\x18\x11\x71\xF1\x70\x70\x18\x13\x71\xF3\x70\x70"),
    (0x64, b"\x28\x29\xF1\x01\xF1\x00\x07"),
    (0x66, b"\x3C\x00\xCD\x67\x45\x45\x10\x00\x00\x00"),
    (0x67, b"\x00\x3C\x00\x00\x00\x01\x54\x10\x32\x98"),
    (0x74, b"\x10\x85\x80\x00\x00\x4E\x00"), (0x98, b"\x3E\x07"),
    (0x35, b""),                         # tearing effect line on
)


class _Backlight:
    """PWM backlight through sysfs, or a plain GPIO held high when there is no PWM channel."""

    def __init__(self, cfg: Gc9a01Cfg, gpio):
        self._dir = None
        self._gpio = gpio
        self._pin = cfg.backlight_pin
        self._period = max(int(1e9 / cfg.backlight_hz), 1000)
        self._last = None
        for chip in sorted(glob.glob("/sys/class/pwm/pwmchip*")):
            if cfg.backlight_pwm and cfg.backlight_pwm in os.path.realpath(chip):
                chan = os.path.join(chip, "pwm0")
                try:
                    if not os.path.isdir(chan):
                        self._write(os.path.join(chip, "export"), "0")
                        time.sleep(0.05)
                    self._write(os.path.join(chan, "period"), str(self._period))
                    self._write(os.path.join(chan, "duty_cycle"), "0")
                    self._write(os.path.join(chan, "enable"), "1")
                    self._dir = chan
                except OSError:
                    self._dir = None
                break
        if self._dir is None:
            self._gpio.claim(self._pin, False)

    @staticmethod
    def _write(path: str, value: str) -> None:
        with open(path, "w") as fh:
            fh.write(value)

    @property
    def is_pwm(self) -> bool:
        return self._dir is not None

    def set(self, level: float) -> None:
        level = min(max(float(level), 0.0), 1.0)
        if level == self._last:
            return
        self._last = level
        if self._dir is not None:
            self._write(os.path.join(self._dir, "duty_cycle"), str(int(self._period * level)))
        else:
            self._gpio.set(self._pin, level > 0.0)


class _Gpio:
    """Output lines looked up by name (the board names header pins PIN_<n>) with gpiod v2."""

    def __init__(self):
        import gpiod
        from gpiod.line import Direction, Value

        self._gpiod, self._Direction, self._Value = gpiod, Direction, Value
        self._requests: dict[str, tuple[object, int]] = {}

    def claim(self, name: str, initial: bool) -> None:
        gpiod = self._gpiod
        for path in sorted(glob.glob("/dev/gpiochip*")):
            with gpiod.Chip(path) as chip:
                try:
                    offset = chip.line_offset_from_id(name)
                except OSError:
                    continue
            settings = gpiod.LineSettings(direction=self._Direction.OUTPUT,
                                          output_value=self._Value.ACTIVE if initial else self._Value.INACTIVE)
            req = gpiod.request_lines(path, consumer="microduck-eyes", config={offset: settings})
            self._requests[name] = (req, offset)
            return
        raise RuntimeError(f"GPIO line '{name}' not found on any gpiochip")

    def set(self, name: str, high: bool) -> None:
        req, offset = self._requests[name]
        req.set_value(offset, self._Value.ACTIVE if high else self._Value.INACTIVE)

    def close(self) -> None:
        for req, _ in self._requests.values():
            req.release()
        self._requests.clear()


class Gc9a01Display:
    """Display backend for the robot. Index 0 is the left eye, 1 the right."""

    def __init__(self, cfg: Config):
        import spidev

        self.cfg = cfg
        hw = self.hw = cfg.gc9a01
        self.size = cfg.panel.size
        self._gpio = _Gpio()
        self._cs = (hw.cs_left_pin, hw.cs_right_pin)
        for pin in self._cs:
            self._gpio.claim(pin, True)          # chip selects idle high
        self._gpio.claim(hw.dc_pin, True)
        self._gpio.claim(hw.reset_pin, True)
        self._spi = spidev.SpiDev()
        self._spi.open(hw.spi_bus, hw.spi_device)
        self._spi.max_speed_hz = hw.speed_hz
        self._spi.mode = 0
        self._backlight = _Backlight(hw, self._gpio)
        self._brightness = 1.0
        self.bytes_sent = 0
        self._pending: list = []
        self._reset()
        self._init_panels()
        black = np.zeros((self.size, self.size, 3), np.uint8)
        for i in (0, 1):
            self.show(i, black, (0, 0, self.size, self.size))
        self.flip()
        self._backlight.set(self._brightness)

    # ---- low level ------------------------------------------------------
    def _select(self, which: tuple[int, ...], on: bool) -> None:
        for i in which:
            self._gpio.set(self._cs[i], not on)

    def _command(self, cmd: int, data: bytes = b"") -> None:
        self._gpio.set(self.hw.dc_pin, False)
        self._spi.writebytes2(bytes((cmd,)))
        if len(data):
            self._gpio.set(self.hw.dc_pin, True)
            self._spi.writebytes2(data)
            self.bytes_sent += len(data)

    def _reset(self) -> None:
        self._gpio.set(self.hw.reset_pin, True)
        time.sleep(0.02)
        self._gpio.set(self.hw.reset_pin, False)
        time.sleep(0.02)
        self._gpio.set(self.hw.reset_pin, True)
        time.sleep(0.15)

    def _init_panels(self) -> None:
        both = (0, 1)
        self._select(both, True)
        for cmd, data in _INIT:
            self._command(cmd, data)
        madctl = (0x08 if self.hw.bgr else 0x00) | (self.hw.madctl & 0xF7)
        self._command(0x36, bytes((madctl,)))
        self._command(0x21 if self.hw.invert else 0x20)
        self._command(0x11)                  # sleep out
        self._select(both, False)
        time.sleep(0.12)
        self._select(both, True)
        self._command(0x29)                  # display on
        self._select(both, False)
        time.sleep(0.02)

    # ---- Display protocol -----------------------------------------------
    @property
    def brightness(self) -> float:
        return self._brightness

    @brightness.setter
    def brightness(self, value: float) -> None:
        self._brightness = min(max(float(value), 0.0), 1.0)
        self._backlight.set(self._brightness)

    def show(self, index: int, frame: np.ndarray, dirty: Rect) -> None:
        """Queue one eye's changed region. Nothing reaches the panel until flip()."""
        x0, y0, x1, y1 = dirty
        x0, y0 = max(int(x0), 0), max(int(y0), 0)
        x1, y1 = min(int(x1), self.size), min(int(y1), self.size)
        if x1 <= x0 or y1 <= y0:
            return
        pixels = to_rgb565_bytes(np.ascontiguousarray(frame[y0:y1, x0:x1]))
        self._pending.append((index, x0, y0, x1, y1, pixels))

    def _write_rows(self, index: int, x0: int, x1: int, y0: int, y1: int, pixels) -> None:
        which = (index,)
        self._select(which, True)
        self._command(0x2A, bytes((x0 >> 8, x0 & 0xFF, (x1 - 1) >> 8, (x1 - 1) & 0xFF)))
        self._command(0x2B, bytes((y0 >> 8, y0 & 0xFF, (y1 - 1) >> 8, (y1 - 1) & 0xFF)))
        self._command(0x2C, pixels)
        self._select(which, False)

    def flip(self, draw_extra=None) -> None:
        """Send everything queued since the last flip.

        The two panels share one bus, so they cannot be written at the same instant. Sending one
        whole eye and then the other makes the second trail visibly (a blink closes on one eye
        first). Instead each region is cut into bands of a few rows and the eyes take turns, so
        both lids move down the glass together, a couple of milliseconds apart.
        """
        pending, self._pending = self._pending, []
        if not pending:
            return
        queues = []
        for index, x0, y0, x1, y1, pixels in pending:
            row_bytes = (x1 - x0) * 2
            rows = max(4, self.hw.band_bytes // row_bytes) if len(pending) > 1 else (y1 - y0)
            view = memoryview(pixels)
            bands = []
            for top in range(y0, y1, rows):
                bottom = min(top + rows, y1)
                bands.append((index, x0, x1, top, bottom,
                              view[(top - y0) * row_bytes:(bottom - y0) * row_bytes]))
            queues.append(bands)
        for step in range(max(len(q) for q in queues)):
            for bands in queues:
                if step < len(bands):
                    self._write_rows(*bands[step])

    def close(self, blank: bool = True) -> None:
        if blank:
            self._backlight.set(0.0)
            both = (0, 1)
            self._select(both, True)
            self._command(0x28)              # display off
            self._command(0x10)              # sleep in
            self._select(both, False)
        self._spi.close()
        self._gpio.close()


def test_pattern(size: int, index: int) -> np.ndarray:
    """Red top, green bottom-left, blue bottom-right, a white marker at the top centre,
    and one white square on the left eye or two on the right eye."""
    f = np.zeros((size, size, 3), np.uint8)
    half = size // 2
    f[:half] = (255, 0, 0)
    f[half:, :half] = (0, 255, 0)
    f[half:, half:] = (0, 0, 255)
    f[20:50, half - 8:half + 8] = (255, 255, 255)
    y = half - 20
    if index == 0:
        f[y:y + 40, half - 20:half + 20] = (255, 255, 255)
    else:
        f[y:y + 40, half - 55:half - 15] = (255, 255, 255)
        f[y:y + 40, half + 15:half + 55] = (255, 255, 255)
    return f


def _main(argv=None) -> None:
    import argparse

    from .. import config as config_mod

    ap = argparse.ArgumentParser(prog="microduck_eyes.display.gc9a01", description="GC9A01 wiring check")
    ap.add_argument("--config", help="path to eyes.toml")
    ap.add_argument("--off", action="store_true", help="blank the panels, backlight off, and exit")
    ap.add_argument("--seconds", type=float, default=0.0, help="hold the pattern this long, then blank (0 leaves it on)")
    args = ap.parse_args(argv)
    cfg = config_mod.load(args.config)
    display = Gc9a01Display(cfg)
    if args.off:
        display.close()
        return
    size = cfg.panel.size
    t0 = time.perf_counter()
    for i in (0, 1):
        display.show(i, test_pattern(size, i), (0, 0, size, size))
    display.flip()
    ms =(time.perf_counter() - t0) * 1000.0
    print(f"backlight: {'PWM' if display._backlight.is_pwm else 'GPIO'}   "
          f"two full frames in {ms:.0f} ms at {cfg.gc9a01.speed_hz / 1e6:.0f} MHz")
    print("expect: red top half, green bottom-left, blue bottom-right, a white bar at the top centre;")
    print("        one white square on the LEFT eye, two on the RIGHT eye")
    if args.seconds > 0:
        time.sleep(args.seconds)
        display.close()
    else:
        display.close(blank=False)


if __name__ == "__main__":
    _main()
