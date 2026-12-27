// Added to remote.html by headless.py: joins a Circuit Tracks plugged into this device to
// the server. Its clock and Start/Stop go in, m00Dr's notes come out. Its own socket, so
// the page's snapshots never hold a note up.
(() => {
  const bar = document.createElement('button');
  bar.style.cssText = 'flex:none;min-height:32px;font-size:14px';
  document.querySelector('main').prepend(bar);
  const say = t => { bar.textContent = `CIRCUIT ${t}`; };
  if (!navigator.requestMIDIAccess) return say('○ needs Chrome on http://localhost');

  let midi = null, input = null, output = null, link = null;
  const held = new Map();   // "status note" -> note-off, to silence the Circuit if the link drops

  function play(message) {
    if (!output) return;
    const [status, note] = message, id = `${status & 0x0F} ${note}`;
    if ((status & 0xF0) === 0x90) held.set(id, [0x80 | (status & 0x0F), note, 0]); else held.delete(id);
    try { output.send(message); } catch { /* unplugged: onstatechange follows */ }
  }
  function silence() { for (const off of [...held.values()]) play(off); }

  function connect() {
    if (link || !input) return;
    const ws = link = new WebSocket(`ws://${location.host}/circuit`);
    ws.onopen = () => say('● connected: Play, tempo, notes, MIDI 1 key, Knob 8 drums');
    ws.onmessage = e => JSON.parse(e.data).midi.forEach(play);
    ws.onclose = () => {
      silence();
      if (link === ws) link = null;
      if (input) { say('○ server not answering, retrying'); setTimeout(connect, 1000); }
    };
  }
  function wire() {
    const find = ports => [...ports.values()].find(p => /circuit/i.test(p.name) && p.state !== 'disconnected') || null;
    if (input) input.onmidimessage = null;
    input = find(midi.inputs); output = find(midi.outputs);
    if (!input) { held.clear(); say('○ not plugged in'); link?.close(); return; }
    // Clock and transport (0xF8..0xFC), drum morph CCs (CC 19 or Circuit Mixer Knob 8 ch10 CC 53),
    // and key/root selection from Circuit's silent MIDI 1 track pads (ch3 note-on).
    input.onmidimessage = e => {
      if (link?.readyState !== 1) return;
      const d = e.data, s = d[0];
      const pass = (s >= 0xF8 && s <= 0xFC)
        || ((s & 0xF0) === 0xB0 && (d[1] === 19 || (s === 0xB9 && d[1] === 53)))
        || (s === 0x92 && d[2] > 0);
      if (pass) link.send(JSON.stringify([...d]));
    };
    connect();
  }
  async function start() {
    if (midi) return wire();
    try { midi = await navigator.requestMIDIAccess(); midi.onstatechange = wire; wire(); }
    catch { say('○ MIDI not allowed for this page'); }
  }
  bar.onclick = start;
  addEventListener('pagehide', silence);
  say('○ tap to connect');
  navigator.permissions?.query({ name: 'midi' }).then(p => { if (p.state === 'granted') start(); }).catch(() => {});
})();
