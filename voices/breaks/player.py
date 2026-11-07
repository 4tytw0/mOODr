# /// script
# requires-python = ">=3.11"
# dependencies = ["numpy", "soundfile", "alsa-midi"]
# ///
"""Drum breaks on fader 8: a break sliced into 16ths, played on m00Dr's clock
and re-chopped as the progression goes on.

The breaks are samples/NN.wav, listed in breaks.json (built by
tools/build_breaks.py: 64 of the GAMEBREAKS breaks, one per hexagram, each a
loop of 1, 2 or 4 bars). Listens on ALSA sequencer client "m00Dr-Breaks"
and plays through pw-cat into the m800Dr Mixer's breaks strip, like
sunvox303.py.

Timing: m00Dr's MIDI Beat Clock (on its note port). Start begins the break's
first bar, every 6th pulse is a 16th, Stop silences it. Each 16th plays one
slice of the current bar of the break, eased towards m00Dr's tempo by
playing it faster or slower (within RATE_LIMITS; beyond that the slice is
cut short or leaves a gap, as a sampler's chopped break would).

What plays comes from m00Drc's roller, on MIDI ch8 (BREAKS_CHANNEL):
  * CC SYNC_CC on a bar line starts the break there if it isn't running: a
    breaks.py restarted mid-set has missed m00Dr's Start, and the roller sends
    it on every chord change (a bar line) so the break comes back in on the next bar.
  * a program change 64..127 picks one of the roller's own cuts from the
    sample library instead: live slot N-64, LIVE/NN.wav described in
    LIVE/index.json, read when the program change arrives.
  * a program change 0..63 picks the break: the roller sends each landed
    Roll's hexagram, so every Roll brings a new break, from the next bar line.
  * CC CHOP_LINES_CC / CHOP_CHANGING_CC carry six I Ching lines (yang bits,
    changing bits, bottom line first) that re-chop the bar; the roller casts
    a fresh six on every chord change. A static line leaves its pair of
    16ths alone. A changing line edits the pair at CHOP_STEPS[line]: changing
    yin stutters it (the pair plays its first slice twice); changing yang in
    the lower trigram swaps it with the pair half a bar on, and in the upper
    trigram repeats the pair a beat earlier, an echo. (Swaps for both
    trigrams would pair up and undo each other.)
  * CC SEQ_CC: the producer's chop, read from SEQ_FILE at the next bar line:
    {"bars": ["0123456789ABCDEF", ...], "dice": true}, 1-4 bars that loop. Each
    bar is 16 symbols, one per 16th: 0-F plays that slice of the break's
    current bar, "." is silence, "-" lets the slice before ring on. A slice
    can carry marks after it: g ghost (quieter), r reversed, * one more hit
    in the 16th (a ratchet, up to 4: "4***"), ^ / v pitch up / down
    PITCH_STEP semitones each (to an octave). "0123 4567 89AB C*D**E^F^^" is
    16 steps. That's the base order; with "dice" true the six lines above
    still edit it, with false it plays as written. No file: straight 0-F,
    dice on (as before).

    uv run breaks.py                    # run (the m00dr-breaks user service does this)
    uv run breaks.py --demo x.wav [N] [SEQ]   # render 4 bars of break N, re-chopped, for listening
                                              # (SEQ: a chop, bars split by |, played as written)
"""
import fcntl, json, random, subprocess, sys, threading
from pathlib import Path
from typing import NamedTuple
import numpy as np, soundfile as sf

SR, BLOCK = 48000, 256
BREAKS_CHANNEL = 7                        # 0-based: MIDI ch8
HERE = Path(__file__).resolve().parent
INDEX = HERE / "breaks.json"
LIVE, LIVE_FIRST = Path.home() / ".local/state/m00drc/live-breaks", 64   # the roller's cuts (see program)
CHOP_LINES_CC, CHOP_CHANGING_CC = 20, 21
SYNC_CC = 24                              # "a bar starts now": starts a stopped break
SEQ_CC = 25                               # "read SEQ_FILE at the next bar line"
SEQ_FILE = Path.home() / ".local/state/m00drc/break-seq.json"
SYMBOLS = "0123456789ABCDEF"
GHOST, PITCH_STEP, MAX_HITS, MAX_SEMIS = 0.35, 3, 4, 12   # a ghost's gain; pitch marks in semitones


class Step(NamedTuple):
    """One 16th of a chop: the slice (or REST/RING) and its marks."""
    slice: int
    ghost: bool = False
    rev: bool = False
    hits: int = 1          # a ratchet: the slice retriggered this many times in the 16th
    semis: int = 0

    def text(self) -> str:
        if self.slice < 0:
            return ".-"[self.slice == RING.slice]
        return (SYMBOLS[self.slice] + "g" * self.ghost + "r" * self.rev + "*" * (self.hits - 1)
                + ("^" * (self.semis // PITCH_STEP) if self.semis > 0 else "v" * (-self.semis // PITCH_STEP)))


REST, RING = Step(-1), Step(-2)
STRAIGHT = [Step(i) for i in range(16)]
CHOP_STEPS = (2, 4, 6, 10, 12, 14)        # the 16th each line's pair starts on, bottom line first
CLOCKS_PER_16TH = 6                       # MIDI Beat Clock: 24 per beat
RATE_LIMITS = (0.75, 1.33)                # how far a slice is sped up/slowed to fit the 16th
FADE = 96                                 # samples (2 ms) faded at each slice's ends: no clicks


def parse_bar(text: str) -> list[Step]:
    """16 steps (spaces ignored): a slice 0-F with marks (g r * ^ v), "." silence, "-" ring on."""
    steps: list[Step] = []
    for c in "".join(str(text).split()):
        if c.upper() in SYMBOLS:
            steps.append(Step(SYMBOLS.index(c.upper())))
        elif c in ".-":
            steps.append(REST if c == "." else RING)
        elif c.lower() in "gr*^v" and steps and steps[-1].slice >= 0:
            s, m = steps[-1], c.lower()
            steps[-1] = (s._replace(ghost=True) if m == "g" else s._replace(rev=True) if m == "r" else
                         s._replace(hits=min(s.hits + 1, MAX_HITS)) if m == "*" else
                         s._replace(semis=max(-MAX_SEMIS, min(MAX_SEMIS, s.semis + (PITCH_STEP if m == "^" else -PITCH_STEP)))))
        else:
            raise ValueError(f"{text!r}: {c!r} isn't a step (0-F . -) or a mark after a slice (g r * ^ v)")
    if len(steps) != 16:
        raise ValueError(f"{text!r}: {len(steps)} steps, a bar is 16")
    return steps


def read_seq(path: Path = SEQ_FILE) -> tuple[list[list[Step]], bool]:
    """The producer's base bars and whether the dice still edit them; straight and on without it."""
    try:
        data = json.loads(path.read_text())
        bars = [parse_bar(b) for b in data.get("bars", [])][:4]
        return bars or [STRAIGHT], bool(data.get("dice", True))
    except (OSError, ValueError, TypeError, AttributeError):
        return [STRAIGHT], True


def chop(lines: int, changing: int, base: list[Step] = STRAIGHT) -> list[Step]:
    """The order the bar's 16 slices play in: the base edited by six lines (bit i = line i)."""
    order = list(base)
    for line, t in enumerate(CHOP_STEPS):
        if not changing >> line & 1:
            continue
        if lines >> line & 1 and line < 3:   # changing yang, lower: swap half a bar on
            u = t + 8
            order[t:t + 2], order[u:u + 2] = order[u:u + 2], order[t:t + 2]
        elif lines >> line & 1:              # changing yang, upper: echo the beat before
            order[t:t + 2] = order[t - 4:t - 2]
        else:                                # changing yin: stutter
            order[t + 1] = order[t]
    return order


class Breaks:
    def __init__(self):
        index = json.loads(INDEX.read_text())["breaks"]
        self.breaks = []
        for entry in index:
            audio, rate = sf.read(INDEX.parent / "samples" / entry["file"], dtype="float32", always_2d=True)
            assert rate == SR, f"{entry['file']} is {rate} Hz"
            self.breaks.append((audio, entry["bars"], entry["name"]))
        self.fixed = len(self.breaks)
        self.breaks += [None] * (128 - LIVE_FIRST)   # live slots, filled as they're picked
        self.lock = threading.Lock()
        self.current = self.pending = 0
        self.lines = self.changing = 0
        self.bases, self.dice = read_seq()   # the producer's chop (SEQ_FILE), kept across restarts
        self.pending_seq = None
        self.orders = self._orders()
        self.count = None                 # clock pulses since Start; None while stopped
        self.pulse_times: list[float] = []
        self.sixteenth = SR * 0.125       # output samples per 16th, from the clock (120 bpm until known)
        self.voices = []                  # [audio, position, rate, end, fade-out countdown or None, gain, delay]
        self.now = 0                      # output samples rendered
        self.buf = np.zeros((BLOCK, 2), dtype="<f4")

    # MIDI thread ------------------------------------------------------------
    def start(self):
        with self.lock:
            self.count = 0
            self.pulse_times.clear()

    def stop(self):
        with self.lock:
            self.count = None
            for voice in self.voices:
                voice[4] = voice[4] if voice[4] is not None else FADE

    def clock(self):
        with self.lock:
            if self.count is None:
                return
            self.pulse_times = (self.pulse_times + [self.now])[-25:]
            if len(self.pulse_times) == 25 and self.pulse_times[-1] > self.pulse_times[0]:
                self.sixteenth = (self.pulse_times[-1] - self.pulse_times[0]) / 4
            if self.count % CLOCKS_PER_16TH == 0:
                self._trigger(self.count // CLOCKS_PER_16TH)
            self.count += 1

    def program(self, number):
        if number >= LIVE_FIRST:
            live = self._load_live(number - LIVE_FIRST)   # outside the lock: reading a WAV takes a moment
            if live is None:
                return                                   # keep playing what's there
        with self.lock:
            if number >= LIVE_FIRST:
                self.breaks[number - LIVE_FIRST + self.fixed] = live
                self.pending = number - LIVE_FIRST + self.fixed
            else:
                self.pending = number % self.fixed

    def _load_live(self, slot):
        try:
            entry = json.loads((LIVE / "index.json").read_text())[str(slot)]
            audio, rate = sf.read(LIVE / f"{slot:02d}.wav", dtype="float32", always_2d=True)
        except (OSError, ValueError, KeyError, RuntimeError) as e:
            print(f"live break {slot}: {e}", flush=True)
            return None
        if rate != SR:
            print(f"live break {slot} is {rate} Hz", flush=True)
            return None
        return audio, entry["bars"], f"{entry['name']} (live {slot})"

    def control(self, cc, value):
        with self.lock:
            if cc == CHOP_LINES_CC: self.lines = value & 63
            elif cc == CHOP_CHANGING_CC: self.changing = value & 63
            elif cc == SEQ_CC:
                self.pending_seq = read_seq()   # a few hundred bytes: fine under the lock
                return
            elif cc == SYNC_CC:
                if self.count is None:
                    # The bar's first pulse has just gone by: play its first 16th now and
                    # count on from there, or every 16th would land a pulse late.
                    self.pulse_times = []
                    self._trigger(0)
                    self.count = 1
                    print("synced: started on a bar line without m00Dr's Start", flush=True)
                return
            else: return
            self.orders = self._orders()

    def _orders(self):
        return [chop(self.lines, self.changing, b) if self.dice else list(b) for b in self.bases]

    # Called under the lock --------------------------------------------------
    def _trigger(self, step):
        if step % 16 == 0 and self.pending != self.current:
            self.current = self.pending    # a new break waits for the bar line
            print(f"break {self.current}: {self.breaks[self.current][2]}", flush=True)
        if step % 16 == 0 and self.pending_seq is not None:
            (self.bases, self.dice), self.pending_seq = self.pending_seq, None
            self.orders = self._orders()
            print(f"chop: {' | '.join(''.join(s.text() for s in b) for b in self.bases)}"
                  f", dice {'on' if self.dice else 'off'}", flush=True)
        audio, bars, _ = self.breaks[self.current]
        length = len(audio) / (bars * 16)  # source samples per slice
        bar = step // 16 % bars
        s = self.orders[step // 16 % len(self.orders)][step % 16]
        if s.slice == RING.slice:          # the slice before plays on through this 16th
            live = [v for v in self.voices if v[4] is None]
            if live and live[-1][0] is audio:
                live[-1][3] = min(live[-1][3] + length, len(audio) - 1)
            return
        for voice in self.voices:          # the last slice fades out (under this one, or into silence)
            voice[4] = voice[4] if voice[4] is not None else FADE
        if s.slice == REST.slice:
            return
        start = (bar * 16 + s.slice) * length
        src = audio
        if s.rev:                          # a reversed copy of the slice, played forward
            src = audio[int(start):int(start + length)][::-1].copy()
            start = 0
        rate = min(max(length / self.sixteenth, RATE_LIMITS[0]), RATE_LIMITS[1]) * 2 ** (s.semis / 12)
        gain = GHOST if s.ghost else 1.0
        # A ratchet: the slice's opening, hits times, evenly through the 16th.
        part = length / s.hits
        for k in range(s.hits):
            self.voices.append([src, start, rate, min(start + part, len(src) - 1), None, gain,
                                int(k * self.sixteenth / s.hits)])

    def render(self):
        with self.lock:
            out = np.zeros((BLOCK, 2), dtype=np.float32)
            keep = []
            for voice in self.voices:
                audio, pos, rate, end, fading, level, delay = voice
                if delay >= BLOCK:             # a ratchet hit still to come
                    voice[6] = delay - BLOCK
                    keep.append(voice)
                    continue
                voice[6] = 0
                room = BLOCK - delay
                n = room if fading is None else min(room, fading)
                idx = pos + np.arange(n) * rate
                n = int(np.searchsorted(idx, end))            # stop at the slice's end
                if n > 0:
                    i0 = idx[:n].astype(int)
                    frac = (idx[:n] - i0)[:, None]
                    i1 = np.minimum(i0 + 1, len(audio) - 1)
                    chunk = audio[i0] * (1 - frac) + audio[i1] * frac
                    left = (end - idx[:n]) / rate                # output samples to the slice's end
                    gain = np.clip(left / FADE, 0, 1)
                    if fading is not None:
                        gain = np.minimum(gain, (fading - np.arange(n)) / FADE)
                    out[delay:delay + n] += chunk * (gain * level)[:, None]
                voice[1] = pos + n * rate
                if fading is not None:
                    voice[4] = fading - n
                if n == room and (fading is None or voice[4] > 0):
                    keep.append(voice)
            self.voices = keep
            self.now += BLOCK
            self.buf[:] = out
        return self.buf


def open_midi():
    from alsa_midi import SequencerClient, WRITE_PORT, PortType
    client = SequencerClient("m00Dr-Breaks")
    # Keep a reference: alsa-midi deletes the port when its object is garbage-collected.
    client.breaks_in = client.create_port("breaks in", caps=WRITE_PORT, type=PortType.MIDI_GENERIC | PortType.APPLICATION)
    print(f"MIDI in: ALSA client {client.client_id} 'm00Dr-Breaks', port 0 'breaks in'", flush=True)
    return client


def midi_loop(client, breaks):
    from alsa_midi import (ClockEvent, ContinueEvent, ControlChangeEvent, ProgramChangeEvent,
                           StartEvent, StopEvent)
    while True:
        ev = client.event_input()
        if isinstance(ev, ClockEvent): breaks.clock(); continue
        if isinstance(ev, StartEvent): breaks.start(); continue
        if isinstance(ev, ContinueEvent): breaks.start(); continue
        if isinstance(ev, StopEvent): breaks.stop(); continue
        if getattr(ev, "channel", None) != BREAKS_CHANNEL: continue
        if isinstance(ev, ProgramChangeEvent): breaks.program(ev.value)
        elif isinstance(ev, ControlChangeEvent): breaks.control(ev.param, ev.value)


def demo(path, number=0, seq=None):
    """Four bars at 120 bpm: straight (or seq: bars split by |, dice off), then three random chops."""
    b = Breaks(); b.program(number); b.start()
    b.bases, b.dice = ([parse_bar(x) for x in seq.split("|")], False) if seq else ([STRAIGHT], True)
    b.orders = b._orders()
    rng, blocks, pulse = random.Random(3), [], SR * 0.5 / 24
    next_pulse = 0.0
    for bar in range(4):
        if bar:
            b.control(CHOP_LINES_CC, rng.getrandbits(6)); b.control(CHOP_CHANGING_CC, rng.getrandbits(6))
            print(f"bar {bar + 1}: {' | '.join(''.join(x.text() for x in o) for o in b.orders)}")
        for _ in range(int(2 * SR / BLOCK)):      # a bar at 120 bpm is 2 s
            while next_pulse < b.now + BLOCK:
                b.clock(); next_pulse += pulse
            blocks.append(b.render().copy())
    y = np.concatenate(blocks)
    sf.write(path, y, SR, subtype="PCM_16")
    print(f"peak {np.abs(y).max():.2f}")


def main():
    breaks = Breaks()
    threading.Thread(target=midi_loop, args=(open_midi(), breaks), daemon=True).start()
    # --target 0: left unlinked; mix/links.sh wires it into the mixer's breaks strip.
    p = subprocess.Popen(["pw-cat", "--playback", "--raw", "--format=f32", f"--rate={SR}", "--channels=2",
                          "--target=0", f"--latency={BLOCK}",
                          "-P", "{ node.name=m00Dr-Breaks media.name=\"breaks\" }", "-"], stdin=subprocess.PIPE)
    fcntl.fcntl(p.stdin.fileno(), fcntl.F_SETPIPE_SZ, 4096)   # keep the pipe from adding ~170 ms of latency
    while True:
        p.stdin.write(breaks.render().tobytes())              # blocks at real-time pace


if __name__ == "__main__":
    if sys.argv[1:2] == ["--demo"]:
        demo(sys.argv[2], int(sys.argv[3]) if len(sys.argv) > 3 else 0, sys.argv[4] if len(sys.argv) > 4 else None)
    else:
        main()
