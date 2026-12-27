import asyncio
import json
import subprocess
import sys
import time
import urllib.request
from pathlib import Path

import pytest
from websockets.asyncio.client import connect

from moodr.clock import START, STOP, TIMING_CLOCK
from moodr.headless import CircuitOutput, Composer, Server
from moodr.playback import ARP_CHANNEL, CHORD_CHANNEL, DRUM_CHANNEL


@pytest.fixture
def rig():
    sent = []
    composer = Composer(sent.append)
    yield composer, sent
    composer.stop()


def clocks(composer, n):
    for _ in range(n):
        composer.circuit_in([TIMING_CLOCK])


def hanging(sent):
    on = set()
    for status, note, _ in sent:
        (on.add if status & 0xF0 == 0x90 else on.discard)((status & 0x0F, note))
    return on


def test_runs_without_qt_or_rtmidi():
    code = ("import sys; sys.modules['rtmidi'] = sys.modules['PySide6'] = None; "
            "import moodr.headless as h; h.Composer(lambda m: None).roll()")
    subprocess.run([sys.executable, "-c", code], check=True, cwd=Path(__file__).parents[1])


def test_output_sends_only_notes_on_the_circuits_channels():
    sent = []
    out = CircuitOutput(sent.append)
    for message in ([TIMING_CLOCK], [START], [0xC0, 3], [0xB0, 0, 1], [0x90 | 9, 60, 100]):
        out.send(message)
    assert sent == []
    out.send([0x90 | DRUM_CHANNEL, 36, 120])
    assert sent == [[0x99, 60, 120]]


def test_a_note_two_parts_share_ends_with_the_last_of_them():
    sent = []
    out = CircuitOutput(sent.append)
    out.send([0x90 | CHORD_CHANNEL, 64, 90])
    out.send([0x90 | ARP_CHANNEL, 64, 80])
    assert sent == [[0x90, 64, 90], [0x80, 64, 0], [0x90, 64, 80]]
    out.send([0x80 | ARP_CHANNEL, 64, 0])
    assert len(sent) == 3
    out.all_notes_off(CHORD_CHANNEL)
    assert sent[-1] == [0x80, 64, 0]


def test_circuit_start_plays_on_the_first_clock_after_it(rig):
    composer, sent = rig
    clocks(composer, 30)   # the Circuit's clock runs while stopped
    assert composer.controls["sync"].value and not sent
    composer.circuit_in([START])
    assert not sent
    clocks(composer, 1)
    assert composer.engine.is_playing and sent
    assert composer._sounding_slot == 0
    clocks(composer, 95)
    assert composer._sounding_slot == 0
    clocks(composer, 1)    # 96 clocks after the downbeat: bar two
    assert composer._sounding_slot == 1


def test_circuit_stop_leaves_nothing_sounding(rig):
    composer, sent = rig
    for name in ("arp", "acid"):
        composer.controls[name].set(True)
    composer.circuit_in([START])
    clocks(composer, 700)
    composer.circuit_in([STOP])
    assert not composer.engine.is_playing
    assert hanging(sent) == set()


def test_unticking_sync_sticks_until_the_circuit_reconnects(rig):
    composer, _ = rig
    clocks(composer, 1)
    composer.controls["sync"].set(False)
    clocks(composer, 5)
    assert not composer.controls["sync"].value
    composer.circuit_gone()
    clocks(composer, 1)
    assert composer.controls["sync"].value


def test_losing_the_circuit_while_it_drives_stops(rig):
    composer, sent = rig
    composer.circuit_in([START])
    clocks(composer, 10)
    composer.circuit_gone()
    assert not composer.engine.is_playing and hanging(sent) == set()
    assert composer.controls["bpm"].enabled


def test_roll_waits_for_the_loop_while_playing(rig):
    composer, _ = rig
    composer.controls["loop"].set("1")
    composer.circuit_in([START])
    clocks(composer, 1)
    composer.roll()
    assert composer.snapshot()["cast"] is None
    clocks(composer, 96)
    assert len(composer.snapshot()["cast"]) == 6


def test_pad_release_matches_its_press(rig):
    composer, sent = rig
    composer.press(2)
    composer.controls["octave"].set(1)
    composer.controls["bass"].set(False)
    composer.release(2)
    assert sent and hanging(sent) == set()


def test_refuses_bad_values(rig):
    composer, _ = rig
    for name, bad in (("bpm", 5), ("bpm", "x"), ("bpm", "nan"), ("key", "H"), ("slot0", 99), ("octave", "2")):
        before = composer.controls[name].value
        composer.controls[name].set(bad)
        assert composer.controls[name].value == before


def test_server_plays_for_a_circuit_over_the_socket():
    async def scenario():
        server, ready, stop = Server(0), asyncio.Event(), asyncio.Event()
        task = asyncio.create_task(server.run("127.0.0.1", ready, stop))
        await ready.wait()
        base = f"127.0.0.1:{server.port}"
        page = await asyncio.to_thread(lambda: urllib.request.urlopen(f"http://{base}/").read().decode())
        assert "circuit.js" in page and "__WS_PORT__" not in page
        async with connect(f"ws://{base}/circuit") as circuit, connect(f"ws://{base}") as remote:
            assert json.loads(await remote.recv())["playing"] is False
            for byte in (START, TIMING_CLOCK):
                await circuit.send(json.dumps([byte]))
            notes = json.loads(await asyncio.wait_for(circuit.recv(), 2))["midi"]
            assert {n[0] for n in notes} >= {0x90, 0x91, 0x99}
            async with asyncio.timeout(2):
                while not json.loads(await remote.recv())["playing"]:
                    pass
        async with connect(f"ws://{base}/circuit") as circuit, connect(f"ws://{base}") as remote:
            # The internal clock, on its own thread.
            await remote.send(json.dumps({"op": "set", "id": "bpm", "value": 240}))
            await remote.send(json.dumps({"op": "click", "id": "play"}))
            sent, end = [], time.monotonic() + 0.6
            while time.monotonic() < end:
                sent += json.loads(await asyncio.wait_for(circuit.recv(), 2))["midi"]
            await remote.send(json.dumps({"op": "click", "id": "stop"}))
            try:
                while True:
                    sent += json.loads(await asyncio.wait_for(circuit.recv(), 0.3))["midi"]
            except TimeoutError:
                pass
            assert len(sent) > 10 and hanging(sent) == set()
        stop.set()
        await asyncio.wait_for(task, 3)

    asyncio.run(scenario())
