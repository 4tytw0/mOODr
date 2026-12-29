"""m00Dr without Qt: the generator, its web remote and a Circuit Tracks, for the T2E phone.

Runs in Termux with nothing but `websockets`:

    pip install websockets
    python composer/headless.py            # then http://localhost:8808 in Chrome

One port serves both the page (remote.html, the same one the window's web
remote uses) and the WebSocket it talks to, with the same messages, so brain/
works against it too (`--port 8808`).

MIDI goes through the browser, because Android gives Termux no ALSA: the page
gets circuit.js added, which opens a second WebSocket and passes the Circuit's
clock and Start/Stop in, and m00Dr's notes out, over Web MIDI. Chrome allows
that on localhost only, and freezes the page in the background.

Everything runs on the asyncio loop except the internal clock, which ticks on
its own thread and hands its callbacks over (see `_soon`).
"""

import argparse
import asyncio
import html
import json
import random
import signal
import sys
import threading
import time
from http import HTTPStatus
from pathlib import Path

from websockets.asyncio.server import broadcast, serve
from websockets.datastructures import Headers
from websockets.exceptions import ConnectionClosed
from websockets.http11 import Response

from . import midi_io, oracle, theory
from .clock import CONTINUE, START, STOP, TIMING_CLOCK, MidiClock, MidiClockSlave
from .playback import (ACID_CHANNEL, ACID_STEPS, ARP_CHANNEL, ARP_RATE_TICKS, ARP_SOUND_NAMES,
                       BASS_CHANNEL, BASS_SOUNDS, CHORD_CHANNEL, CHORD_SOUND_NAMES, CLOSED_HAT,
                       DRUM_CHANNEL, DRUM_SOURCES, KICK, OPEN_HAT, SNARE, PlaybackEngine,
                       acid_note_for_step)

PORT = 8808
POLL_SECONDS = 0.04
PADS = 7
SLOTS = 4
REST = "\u00b7"
HERE = Path(__file__).parent
ARP_PATTERNS = {"Down": "down", "Up": "up", "Up-Down": "up_down", "Random": "random"}

# The Circuit Tracks' default channels: Synth 1 on 1, Synth 2 on 2, drums on 10,
# where each drum track is one note. It has two synths for m00Dr's four pitched
# parts, so the arp shares Synth 1 with the chords and the acid Synth 2 with the bass.
CIRCUIT_CHANNELS = {CHORD_CHANNEL: 0, ARP_CHANNEL: 0, BASS_CHANNEL: 1, ACID_CHANNEL: 1,
                    DRUM_CHANNEL: 9}
CIRCUIT_DRUMS = {KICK: 60, SNARE: 62, CLOSED_HAT: 64, OPEN_HAT: 65}
# Circuit Tracks hardware controls into m00Dr: MIDI 1 (ch3, silent internally) sets
# the next progression's key/root; Mixer knob 8 (ch10 CC 53, free) or CC 19 morphs drums.
CIRCUIT_ROOT_CHANNEL = 2
CIRCUIT_KNOB8_CHANNEL, CIRCUIT_KNOB8_CC = 9, 53
DRUM_MUTATION_CC = 19
CLOCK_PAUSE_SECONDS = 0.25
CLOCK_MEASURE_TICKS = 48   # 2 beats at 24 PPQN

DEFAULT_STATE_FILE = Path.home() / ".local/state/m00dr/headless.json"
SAVED_CONTROLS = (
    "key", "mode", "loop", "octave", "humanize", "chords", "bass", "stabs",
    "arp", "arpPattern", "arpRate", "acid", "acidNoise", "acidWide",
    "drums", "drumMutate", "bpm", "slot0", "slot1", "slot2", "slot3",
)


class Control:
    """One of the remote's controls. `changed` runs when the value really changes."""

    def __init__(self, value, changed=None, enabled=True):
        self.value, self.changed, self.enabled = value, changed, enabled

    def clean(self, value):
        """The value to store, or None to refuse it."""
        return value

    def set(self, value) -> None:
        value = self.clean(value)
        if value is None or value == self.value:
            return
        self.value = value
        if self.changed:
            self.changed(value)

    def state(self) -> dict:
        return {"enabled": self.enabled, "value": self.value}


class Toggle(Control):
    def __init__(self, value, changed=None, enabled=True, label=None):
        super().__init__(value, changed, enabled)
        self.label = label

    def clean(self, value):
        return bool(value)

    def state(self) -> dict:
        return super().state() | ({"label": self.label} if self.label else {})


class Range(Control):
    def __init__(self, value, low, high, changed=None):
        super().__init__(value, changed)
        self.low, self.high = low, high

    def clean(self, value):
        if isinstance(value, bool) or not isinstance(value, (int, float)):
            return None
        return int(min(max(value, self.low), self.high))

    def state(self) -> dict:
        return super().state() | {"min": self.low, "max": self.high}


class Bpm(Control):
    """Text, as the page and the roller expect from the window's field."""

    def clean(self, value):
        try:
            bpm = float(value)
        except (TypeError, ValueError):
            return None
        return f"{bpm:g}" if 20 <= bpm <= 300 else None


class Choice(Control):
    def __init__(self, items, value=None, changed=None, enabled=True):
        self.items = list(items)
        super().__init__(value if value is not None else self.items[0], changed, enabled)

    def clean(self, value):
        return str(value) if str(value) in self.items else None


class Slot(Control):
    """A progression slot: the value is the scale degree, shown as its label."""

    def __init__(self, degree, changed):
        super().__init__(degree, changed)
        self.items: list[str] = []

    def clean(self, value):
        if isinstance(value, int) and not isinstance(value, bool):
            return value if 0 <= value < len(self.items) else None
        return self.items.index(value) if value in self.items else None


class CircuitOutput:
    """Stands in for midi_io.MidiOutput: moves m00Dr's notes onto the Circuit's
    channels and drops the rest. Program changes would switch the Circuit's own
    patches, and it is usually the clock master, so it is never sent a clock.

    Two parts can hold the same note on one synth, so a note goes off only when
    the last of them lets go, and is retriggered when a second one plays it.
    """

    def __init__(self, emit):
        self._emit = emit
        self._held: dict[tuple[int, int], set[int]] = {}
        self._lock = threading.Lock()   # the clock's thread and the loop both send

    def send(self, message: list[int]) -> None:
        kind, part = message[0] & 0xF0, message[0] & 0x0F
        if message[0] >= 0xF0 or part not in CIRCUIT_CHANNELS:
            return
        with self._lock:
            if kind == 0xB0 and message[1] == midi_io.ALL_NOTES_OFF:
                for key in [k for k, parts in self._held.items() if part in parts]:
                    self._release(key, part)
                return
            if kind not in (0x80, 0x90):
                return
            note = message[1]
            if part == DRUM_CHANNEL:
                note = CIRCUIT_DRUMS.get(note)
            if note is None or not 0 <= note <= 127:
                return
            key = (CIRCUIT_CHANNELS[part], note)
            if kind == 0x80 or message[2] == 0:
                self._release(key, part)
                return
            if self._held.get(key):
                self._emit([0x80 | key[0], note, 0])
            self._held.setdefault(key, set()).add(part)
            self._emit([0x90 | key[0], note, message[2]])

    def _release(self, key: tuple[int, int], part: int) -> None:
        parts = self._held.get(key)
        if not parts or part not in parts:
            return
        parts.discard(part)
        if not parts:
            del self._held[key]
            self._emit([0x80 | key[0], key[1], 0])

    def all_notes_off(self, channel: int) -> None:
        self.send([0xB0 | channel, midi_io.ALL_NOTES_OFF, 0])


class BrowserInput:
    """Stands in for midi_io.MidiInput, for MidiClockSlave."""

    def __init__(self):
        self._callback = None

    def set_callback(self, callback) -> None:
        self._callback = callback

    def cancel_callback(self) -> None:
        self._callback = None

    def deliver(self, message: list[int]) -> None:
        if self._callback:
            self._callback(message, 0.0)


def reading_html(cast: oracle.Cast) -> str:
    """The cast named, for the page: the hexagram, then its two trigrams."""
    h, esc = cast.hexagram, html.escape

    def named(t):
        return f'<span style="font-size:20px">{t.glyph}</span>&nbsp;{esc(t.name)} ({esc(t.image)})'

    return (f'<div style="line-height:130%"><span style="font-size:30px">{h.glyph}</span>&nbsp;&nbsp;'
            f"{h.number} &middot; {esc(h.name)} &mdash; {esc(h.meaning)}<br>"
            f"{named(h.upper)} over {named(h.lower)}</div>")


class Composer:
    """What app.MainWindow does, minus the window. `emit` gets the Circuit's MIDI,
    possibly on the clock's thread; `soon` runs a call on the loop's thread."""

    def __init__(self, emit, soon=lambda call, *args: call(*args),
                 rng: random.Random | None = None, state_file: Path | None = None):
        self.output = CircuitOutput(emit)
        self._state_file = state_file
        self._saving_paused = True
        self.master = MidiClock(self.output)
        self._input = BrowserInput()
        self.slave = MidiClockSlave(self._input)
        self.engine = e = PlaybackEngine(
            self.output, self.master, rng=rng,
            on_loop_complete=lambda: soon(self._reload),
            on_chord_change=lambda p: soon(self._chord_changed, p),
            on_acid_step=lambda s: soon(self._acid_stepped, s))
        # The arp and acid share the Circuit's synths, so they wait to be asked for.
        e.arp_enabled = e.acid_enabled = False

        self.reading = "no hexagram cast yet"
        self.cast_lines: list[int] | None = None
        self._pending_lines: list[int] | None = None
        self._pending_cast = False
        self._sounding_slot: int | None = None
        self._acid_step: int | None = None
        self._start_pending = False
        self._auto_sync = True
        self._clocks: list[float] = []
        self._measured_bpm: float | int | None = None
        self._previews: dict[int, list[list[int]]] = {}

        def engine(attr, convert=lambda v: v):
            return lambda value: setattr(e, attr, convert(value))

        def part(name, channel, on):
            return Toggle(on, engine(f"{name.lower()}_enabled"),
                          label=f"{name} ch{CIRCUIT_CHANNELS[channel] + 1}")

        self.controls: dict[str, Control] = {
            "key": Choice(theory.Note_Dict, "E", self._scale_changed),
            "mode": Choice(theory.Modes, "Minor 7", self._scale_changed),
            "loop": Choice(["1", "2", "3", "4"], "4"),
            "octave": Range(0, -1, 1, engine("octave_shift")),
            "humanize": Toggle(True, engine("humanize_velocity")),
            "chords": part("Chords", CHORD_CHANNEL, True),
            "bass": part("Bass", BASS_CHANNEL, True),
            "stabs": Toggle(False, engine("stab_enabled"), label="Stabs"),
            "sync": Toggle(False, self._sync_changed),
            "arp": part("Arp", ARP_CHANNEL, False),
            "arpPattern": Choice(ARP_PATTERNS, "Down", engine("arp_pattern", ARP_PATTERNS.get)),
            "arpRate": Choice(ARP_RATE_TICKS, "1/8", engine("arp_rate")),
            "acid": part("Acid", ACID_CHANNEL, False),
            "acidNoise": Range(100, 0, 100, engine("acid_noise", lambda v: v / 100)),
            "acidWide": Toggle(True, engine("acid_wide_deviation")),
            "drums": part("Drums", DRUM_CHANNEL, True),
            "drumMutate": Range(0, 0, 100, engine("drum_mutation", lambda v: v / 100)),
            "bpm": Bpm("80", lambda v: setattr(self.master, "bpm", float(v))),
            # The desktop's SunVox patches: the Circuit picks its own sounds.
            "chordSound": Choice(CHORD_SOUND_NAMES, enabled=False),
            "bassSound": Choice(BASS_SOUNDS, enabled=False),
            "arpSound": Choice(ARP_SOUND_NAMES, enabled=False),
            "drumSource": Choice(DRUM_SOURCES, enabled=False),
            "circuit": Toggle(True, enabled=False, label="Bass→Ch2"),
        }
        self.slots = [Slot(i, None) for i in range(SLOTS)]
        self.controls |= {f"slot{i}": slot for i, slot in enumerate(self.slots)}
        for name in SAVED_CONTROLS:
            prev = self.controls[name].changed
            self.controls[name].changed = (lambda v, fn=prev: (fn(v) if fn else None, self._save_state()))
        self.clicks = {"play": self.play, "stop": self.stop, "roll": self.roll,
                       "randomize": self._randomize_acid,
                       "drumsRandomize": e.randomize_drum_pattern}
        self._scale_changed()
        self._load_state()
        self._saving_paused = False

    def _load_state(self) -> None:
        if not self._state_file:
            return
        try:
            saved = json.loads(self._state_file.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return
        if not isinstance(saved, dict):
            return
        # Apply key and mode first so slot items match the restored scale.
        for name in SAVED_CONTROLS:
            if name in saved:
                self.controls[name].set(saved[name])

    def _save_state(self) -> None:
        if not self._state_file or self._saving_paused:
            return
        data = {name: self.controls[name].value for name in SAVED_CONTROLS}
        try:
            self._state_file.parent.mkdir(parents=True, exist_ok=True)
            tmp = self._state_file.with_suffix(".tmp")
            tmp.write_text(json.dumps(data), encoding="utf-8")
            tmp.replace(self._state_file)
        except OSError:
            pass

    # -- the scale and the progression ---------------------------------------

    def _scale_changed(self, _value=None) -> None:
        """Key or mode: the slots go back to the first four degrees."""
        mode = self.controls["mode"].value
        intervals = theory.determine_mode(mode)
        self._roots = theory.to_midi_conversion(
            theory.note_to_midi_int(self.controls["key"].value) + 48, intervals)
        degrees = theory.from_midi_conversion(self._roots, intervals)
        self._chords = theory.root_mode_to_midi_chord(self._roots, degrees, mode)
        self._numerals = list(intervals)
        self._names = theory.chord_names(self._roots, degrees, mode)
        self.engine.set_scale(self._roots)
        labels = [f"{n}  ·  {name}" for n, name in zip(self._numerals, self._names)]
        for i, slot in enumerate(self.slots):
            slot.items, slot.value = labels, i

    def _progression(self):
        degrees = [slot.value for slot in self.slots][:int(self.controls["loop"].value)]
        return [self._chords[d] for d in degrees], [self._roots[d] for d in degrees]

    def _reload(self) -> None:
        """At the loop boundary, where a Roll or a changed slot lands."""
        self.engine.set_progression(*self._progression())
        self._land_cast()

    def roll(self) -> None:
        cast = oracle.roll(self.controls["key"].value, self.controls["mode"].value,
                           [slot.value for slot in self.slots])
        self._pending_cast, self._pending_lines = True, cast.lines
        was_paused = self._saving_paused
        self._saving_paused = True
        try:
            self.controls["key"].set(cast.key)
            self.controls["mode"].set(cast.mode)
            for slot, degree in zip(self.slots, cast.slots):
                slot.set(degree)
        finally:
            self._saving_paused = was_paused
        self._save_state()
        self.reading = reading_html(cast)
        if not self.engine.is_playing:
            self._land_cast()

    def set_root_note(self, note: int) -> None:
        """Sets the key/root from a MIDI note while keeping slot 1 on the tonic
        and preserving the remaining slots' scale degrees."""
        if not 0 <= note <= 127:
            return
        degrees = [0, *(slot.value for slot in self.slots[1:])]
        was_paused = self._saving_paused
        self._saving_paused = True
        try:
            self.controls["key"].set(theory.midi_int_to_note(note))
            for slot, degree in zip(self.slots, degrees):
                if degree < len(slot.items):
                    slot.set(degree)
        finally:
            self._saving_paused = was_paused
        self._save_state()

    def _land_cast(self) -> None:
        if self._pending_lines is not None:
            self.cast_lines, self._pending_lines = self._pending_lines, None
        if self._pending_cast:
            self._pending_cast = False
            self.engine.randomize_acid_pattern()
            self.engine.randomize_drum_pattern()

    def _randomize_acid(self) -> None:
        self._pending_cast = False
        self.engine.randomize_acid_pattern()

    # -- the transport ---------------------------------------------------------

    def play(self) -> None:
        if self.engine.is_playing:
            return
        self.engine.load_progression(*self._progression())
        self._land_cast()
        self.engine.start()
        self.controls["sync"].enabled = False

    def stop(self) -> None:
        self._start_pending = False
        self.engine.stop()
        self.master.stop()
        self.controls["sync"].enabled = True

    def _sync_changed(self, external: bool) -> None:
        if external:
            self.slave.start()
        else:
            self.slave.stop()
        self.engine.set_clock(self.slave if external else self.master)
        self.controls["bpm"].enabled = not external

    def _track_clock_bpm(self, now: float) -> None:
        """Measures incoming 24-PPQN 0xF8 pulses over two beats (48 intervals) and
        updates controls['bpm'] once two consecutive readings agree, so both the UI
        and brain/roller.py follow the Circuit's real tempo."""
        if self._clocks and (now <= self._clocks[-1] or now - self._clocks[-1] > CLOCK_PAUSE_SECONDS):
            self._clocks.clear()
        self._clocks.append(now)
        if len(self._clocks) <= CLOCK_MEASURE_TICKS:
            return
        span = now - self._clocks[0]
        self._clocks = [now]
        if span <= 0:
            return
        raw = (CLOCK_MEASURE_TICKS / 24.0) * 60.0 / span
        near = round(raw)
        bpm = near if abs(raw - near) < 0.3 else round(raw, 1)
        steady = bpm == self._measured_bpm
        self._measured_bpm = bpm
        if steady and 20 <= bpm <= 300:
            self.controls["bpm"].set(bpm)

    def circuit_in(self, message: list[int], now: float | None = None) -> None:
        """The Circuit's clock, transport and hardware controls. Its first clock
        while stopped turns 'Ext sync' on, once, so unticking it sticks."""
        if not message:
            return
        status = message[0]
        kind, channel = status & 0xF0, status & 0x0F
        if kind == 0xB0 and len(message) >= 3:
            cc, val = message[1], message[2]
            if (cc == DRUM_MUTATION_CC or (channel == CIRCUIT_KNOB8_CHANNEL and cc == CIRCUIT_KNOB8_CC)) and 0 <= val <= 127:
                self.controls["drumMutate"].set(round(val * 100 / 127))
            return
        if kind == 0x90 and channel == CIRCUIT_ROOT_CHANNEL and len(message) >= 3 and message[2] > 0:
            self.set_root_note(message[1])
            return
        if status not in (TIMING_CLOCK, START, CONTINUE, STOP):
            return
        if status == TIMING_CLOCK:
            self._track_clock_bpm(time.monotonic() if now is None else now)
        sync = self.controls["sync"]
        if self._auto_sync and not self.engine.is_playing:
            self._auto_sync = False
            sync.set(True)
        if not sync.value:
            return
        if status in (START, CONTINUE):
            self.stop()
            # The downbeat is the first clock after Start, not Start itself.
            self._start_pending = True
        elif status == STOP:
            self.stop()
        elif self._start_pending:
            self._start_pending = False
            self.play()
        else:
            self._input.deliver(message)

    def circuit_gone(self) -> None:
        """Unplugged or the page closed: back to the internal clock, stopped if
        the Circuit was driving (nothing would ever tick again)."""
        self._auto_sync = True
        self._clocks.clear()
        self._measured_bpm = None
        if self.controls["sync"].value:
            self.stop()
            self.controls["sync"].set(False)

    def _chord_changed(self, position: int | None) -> None:
        self._sounding_slot = position

    def _acid_stepped(self, step: int | None) -> None:
        self._acid_step = step

    # -- the pads ----------------------------------------------------------------

    def press(self, pad: int) -> None:
        if pad in self._previews or not 0 <= pad < min(PADS, len(self._chords)):
            return
        shift, notes = self.controls["octave"].value, []
        if self.controls["chords"].value:
            notes += midi_io.midi_message_gen(0x90 | CHORD_CHANNEL, self._chords, pad,
                                              humanize=self.controls["humanize"].value,
                                              octave_shift=shift)
        if self.controls["bass"].value:
            notes.append(midi_io.bass_message_gen(0x90 | BASS_CHANNEL, self._roots, pad, shift))
        self._previews[pad] = notes   # so the release matches, whatever changes meanwhile
        for message in notes:
            self.output.send(message)

    def release(self, pad: int) -> None:
        for status, note, _ in self._previews.pop(pad, []):
            self.output.send([status & 0x0F | 0x80, note, 0])

    # -- what the page sees --------------------------------------------------------

    def snapshot(self) -> dict:
        controls = {}
        loop = int(self.controls["loop"].value)
        for name, control in self.controls.items():
            controls[name] = state = control.state()
            if isinstance(control, (Choice, Slot)):
                state["items"] = control.items
        for i, slot in enumerate(self.slots):
            controls[f"slot{i}"] |= {"value": slot.items[slot.value], "active": i < loop}
        playing_pad = None if self._sounding_slot is None else self.slots[self._sounding_slot].value
        home = self._roots[self.slots[self._sounding_slot or 0].value]
        acid = []
        for i, step in enumerate(self.engine.acid_pattern):
            note = acid_note_for_step(step.degree, home, self._roots)
            sounds = note is not None
            acid.append({"text": theory.midi_int_to_note(note) + "'" * bool(step.octave) if sounds else REST,
                         "rest": not sounds, "accent": step.accent and sounds,
                         "slide": step.slide and sounds, "playing": i == self._acid_step})
        mutation = self.controls["drumMutate"].value
        style = "House" if mutation < 25 else "2-step" if mutation < 75 else "Broken"
        return {
            "controls": controls, "playing": self.engine.is_playing, "reading": self.reading,
            "cast": self.cast_lines, "noiseLabel": f"Noise: {self.controls['acidNoise'].value}%",
            "drumLabel": f"{style}: {mutation}%",
            "pads": [{"numeral": self._numerals[i], "name": self._names[i], "playing": i == playing_pad}
                     if i < len(self._numerals) else {"numeral": "-", "name": "", "playing": False}
                     for i in range(PADS)],
            "acid": acid[:ACID_STEPS],
        }


class _UdpBridgeProtocol(asyncio.DatagramProtocol):
    """Localhost UDP MIDI bridge hook (for an android.media.midi background service
    when running with Chrome closed / screen off)."""

    def __init__(self, server: "Server"):
        self._server = server

    def connection_made(self, transport) -> None:
        self._server._udp_transport = transport

    def datagram_received(self, data: bytes, addr) -> None:
        self._server._on_udp_datagram(data, addr)


class Server:
    """The page, its WebSocket, the Circuit's (circuit.js or UDP bridge), and
    optionally the in-process I Ching dice roller."""

    def __init__(self, port: int = PORT, *, state_file: Path | None = None,
                 roller: bool = False, roller_seed: int | None = None,
                 roller_bars: int = 4, udp_port: int | None = None):
        self.port = port
        self.udp_port = udp_port
        self._roller_enabled = roller
        self._roller_seed = roller_seed
        self._roller_bars = roller_bars
        self._pages: dict = {}          # connection -> pads it holds down
        self._circuits: set = set()     # connections passing MIDI
        self._udp_peers: set = set()    # (host, port) UDP MIDI bridge peers
        self._udp_transport = None
        self._outbox: list[list[int]] = []
        self._outbox_lock = threading.Lock()
        self._last = ""
        self._loop: asyncio.AbstractEventLoop | None = None
        self.composer = Composer(self._emit, self._soon, state_file=state_file)

    def _soon(self, call, *args) -> None:
        if self._loop is not None and not self._loop.is_closed():
            try:
                self._loop.call_soon_threadsafe(call, *args)
            except RuntimeError:
                pass

    def _emit(self, message: list[int]) -> None:
        with self._outbox_lock:
            self._outbox.append(message)
            if len(self._outbox) > 1:
                return   # a flush is already on its way
        self._soon(self._flush)

    def _flush(self) -> None:
        with self._outbox_lock:
            messages, self._outbox = self._outbox, []
        if not messages:
            return
        payload = json.dumps({"midi": messages})
        if self._circuits:
            broadcast(self._circuits, payload)
        if self._udp_transport and self._udp_peers:
            raw = payload.encode("utf-8")
            for peer in list(self._udp_peers):
                try:
                    self._udp_transport.sendto(raw, peer)
                except OSError:
                    self._udp_peers.discard(peer)

    def _on_udp_datagram(self, data: bytes, addr) -> None:
        try:
            parsed = json.loads(data.decode("utf-8"))
        except (UnicodeDecodeError, ValueError):
            if 1 <= len(data) <= 3:
                self._udp_peers.add(addr)
                self.composer.circuit_in(list(data))
            return
        if isinstance(parsed, dict):
            if parsed.get("gone"):
                self._udp_peers.discard(addr)
                if not self._circuits and not self._udp_peers:
                    self.composer.circuit_gone()
                return
            if parsed.get("hello"):
                self._udp_peers.add(addr)
                return
            items = parsed.get("midi") if "midi" in parsed else ([parsed["cc"]] if "cc" in parsed else [])
        elif isinstance(parsed, list):
            items = [parsed] if parsed and type(parsed[0]) is int else parsed
        else:
            return
        self._udp_peers.add(addr)
        for msg in items:
            if isinstance(msg, list) and msg and all(type(b) is int for b in msg):
                self.composer.circuit_in(msg)
        self._broadcast()

    def http(self, _connection, request):
        """Anything that isn't a WebSocket handshake gets the page or its script."""
        if request.headers.get("Upgrade", "").lower() == "websocket":
            return None
        path = request.path.split("?")[0]
        if path in ("/", "/index.html"):
            page = (HERE / "remote.html").read_text(encoding="utf-8").replace("__WS_PORT__", str(self.port))
            body = page.replace("</body>", '<script src="/circuit.js"></script>\n</body>').encode()
            status, kind = HTTPStatus.OK, "text/html"
        elif path == "/circuit.js":
            body, status, kind = (HERE / "circuit.js").read_bytes(), HTTPStatus.OK, "text/javascript"
        else:
            body, status, kind = b"not found", HTTPStatus.NOT_FOUND, "text/plain"
        return Response(status, status.phrase, Headers({
            "Content-Type": f"{kind}; charset=utf-8", "Content-Length": str(len(body)),
            "Cache-Control": "no-store", "Connection": "close"}), body)

    async def client(self, ws) -> None:
        try:
            if ws.request.path == "/circuit":
                await self._circuit_client(ws)
            else:
                await self._page_client(ws)
        except ConnectionClosed:
            pass

    async def _circuit_client(self, ws) -> None:
        self._circuits.add(ws)
        try:
            async for text in ws:
                try:
                    message = json.loads(text)
                except ValueError:
                    continue
                if isinstance(message, list) and message and all(type(b) is int for b in message):
                    self.composer.circuit_in(message)
                    if message[0] != TIMING_CLOCK:
                        self._broadcast()
        finally:
            self._circuits.discard(ws)
            if not self._circuits and not self._udp_peers:
                self.composer.circuit_gone()

    async def _page_client(self, ws) -> None:
        held = self._pages[ws] = set()
        try:
            await ws.send(json.dumps(self.composer.snapshot()))
            async for text in ws:
                try:
                    message = json.loads(text)
                    op = message["op"]
                except (ValueError, KeyError, TypeError):
                    continue
                if op == "ping":
                    await ws.send(json.dumps({"pong": message.get("t")}))
                    continue
                self._act(op, message, held)
                self._broadcast()
        finally:
            del self._pages[ws]
            for pad in held:   # a page that drops mid-press leaves no chord hanging
                self.composer.release(pad)

    def _act(self, op: str, message: dict, held: set) -> None:
        name, pad = message.get("id"), message.get("pad")
        if op == "click" and isinstance(name, str) and name in self.composer.clicks:
            self.composer.clicks[name]()
        elif op == "set" and isinstance(name, str):
            control = self.composer.controls.get(name)
            if control and control.enabled:
                control.set(message.get("value"))
        elif op == "press" and type(pad) is int:
            held.add(pad)
            self.composer.press(pad)
        elif op == "release" and pad in held:
            held.discard(pad)
            self.composer.release(pad)

    def _broadcast(self) -> None:
        if not self._pages:
            return
        text = json.dumps(self.composer.snapshot(), separators=(",", ":"))
        if text != self._last:
            self._last = text
            broadcast(self._pages, text)

    async def _run_roller(self) -> None:
        repo_root = str(HERE.parents[1])
        if repo_root not in sys.path:
            sys.path.insert(0, repo_root)
        from brain.roller import Roller, parse_args

        argv = ["--host", "127.0.0.1", "--port", str(self.port),
                "--bars", str(self._roller_bars),
                "--wait-for-play", "--no-midi", "--weights", "dice", "--arrange", "off"]
        if self._roller_seed is not None:
            argv += ["--seed", str(self._roller_seed)]
        await Roller(parse_args(argv)).run()

    async def run(self, host: str, ready: asyncio.Event | None = None,
                  stop: asyncio.Event | None = None) -> None:
        self._loop = asyncio.get_running_loop()
        stop = stop or asyncio.Event()
        for sig in (signal.SIGINT, signal.SIGTERM):
            try:
                self._loop.add_signal_handler(sig, stop.set)
            except (NotImplementedError, RuntimeError):   # non-main thread or non-Unix loop
                pass
        udp_transport = None
        if self.udp_port is not None:
            udp_transport, _ = await self._loop.create_datagram_endpoint(
                lambda: _UdpBridgeProtocol(self), local_addr=("127.0.0.1", self.udp_port))
            self.udp_port = udp_transport.get_extra_info("sockname")[1]
            print(f"m00Dr UDP MIDI bridge: 127.0.0.1:{self.udp_port}", flush=True)
        roller_task: asyncio.Task | None = None
        try:
            async with serve(self.client, host, self.port, process_request=self.http,
                             compression=None) as server:
                self.port = server.sockets[0].getsockname()[1]
                print(f"m00Dr: http://localhost:{self.port}", flush=True)
                if self._roller_enabled:
                    roller_task = asyncio.create_task(self._run_roller())
                if ready:
                    ready.set()
                while not stop.is_set():
                    self._broadcast()
                    try:
                        await asyncio.wait_for(stop.wait(), POLL_SECONDS)
                    except TimeoutError:
                        pass
                self.composer.stop()
                await asyncio.sleep(0.05)   # let the last note-offs out
        finally:
            if roller_task is not None:
                roller_task.cancel()
                try:
                    await roller_task
                except (asyncio.CancelledError, Exception):
                    pass
            self.composer.stop()
            if udp_transport is not None:
                udp_transport.close()


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description="m00Dr without the window, driving a Circuit Tracks")
    parser.add_argument("--host", default="127.0.0.1",
                        help="0.0.0.0 lets the whole network control it (default: this device only)")
    parser.add_argument("--port", type=int, default=PORT)
    parser.add_argument("--roller", action="store_true",
                        help="run the I Ching / dice roller in-process (no Qwen/llama-swap needed)")
    parser.add_argument("--roller-bars", type=int, default=4,
                        help="bars per cycle for --roller (default: 4)")
    parser.add_argument("--seed", type=int, default=None, help="seed for --roller")
    parser.add_argument("--udp-port", type=int, default=None,
                        help="optional localhost UDP MIDI port for a screen-off Android bridge")
    parser.add_argument("--no-save", action="store_true",
                        help="don't load or save controls across runs")
    args = parser.parse_args(argv)
    state_file = None if args.no_save else DEFAULT_STATE_FILE
    asyncio.run(Server(args.port, state_file=state_file, roller=args.roller,
                       roller_seed=args.seed, roller_bars=args.roller_bars,
                       udp_port=args.udp_port).run(args.host))
    return 0


if __name__ == "__main__":
    sys.exit(main())
