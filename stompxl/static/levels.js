// Even out levels across a set list, so every song plays at one mixer gain.
//
// Two ways in, and one fix:
// - Estimate (no playing): the server reads each song's settings and says
//   how hot or soft it should come out, and why (a boost left on, an EQ that
//   cuts with nothing added back, a gate choking sustain).
// - Measure: this browser records the pedal's own USB audio (USB 1/2, what
//   the main outputs play, after the Output block) while you play each song,
//   and works out its loudness like a broadcast meter (BS.1770: K-weighted,
//   400 ms blocks, gated). Two or more measured songs replace the estimates.
// The fix is one Output block change per song, saved as a new version that
// the song then opens on. "Send set to pedal" puts them on the pedal.
//
// Shares app.js's globals ($, api, esc, toast, state, setList, loadState,
// renderSets, pushSet, slotLabel).

let levels = null; // { setId, plan, measured: {song_id: lufs}, meter }

const LV_STORE = "levels-measured"; // {version_id: {lufs, at}}: per browser, a convenience
const LV_SECONDS = 12;

function lvSaved() {
  try { return JSON.parse(localStorage.getItem(LV_STORE) || "{}"); } catch (_) { return {}; }
}
function lvSave(versionId, lufs) {
  try {
    const all = lvSaved();
    all[versionId] = { lufs, at: Date.now() };
    localStorage.setItem(LV_STORE, JSON.stringify(all));
  } catch (_) { /* private window: keep it for this visit only */ }
}
function lvForget(versionIds) {
  try {
    const all = lvSaved();
    for (const id of versionIds) delete all[id];
    localStorage.setItem(LV_STORE, JSON.stringify(all));
  } catch (_) { /* nothing saved */ }
}

const lvDb = (x) => `${x > 0 ? "+" : x < 0 ? "−" : "±"}${Math.abs(x).toFixed(1)} dB`;

async function openLevels(setId) {
  const f = state.folders.find((x) => x.id === setId);
  levels = { setId, plan: null, measured: {}, meter: null };
  $("#levels-title").textContent = `Even out levels: ${f.name}`;
  $("#levels-meter").hidden = true;
  const songs = setList(setId);
  $("#levels-ref").innerHTML = `<option value="">The middle of the set (smallest changes)</option>`
    + songs.map((x) => `<option value="${x.id}">${esc(x.title)}</option>`).join("");
  $("#levels-ref").onchange = () => lvPlan();
  $("#levels-close").onclick = () => { lvStop(); $("#levels-dialog").close(); };
  $("#levels-dialog").oncancel = () => lvStop();
  $("#levels-apply").onclick = () => lvApply();
  $("#levels-list").onclick = (e) => {
    const b = e.target.closest("[data-lv-measure]");
    if (b) lvMeasure(Number(b.dataset.lvMeasure));
    const c = e.target.closest("[data-lv-clear]");
    if (c) { const row = lvRow(Number(c.dataset.lvClear)); lvForget([row.version_id]); delete levels.measured[row.song_id]; lvPlan(); }
  };
  $("#levels-list").innerHTML = `<li class="hint">Reading the set...</li>`;
  $("#levels-dialog").showModal();
  await lvPlan(true);
}

const lvRow = (songId) => levels.plan.rows.find((r) => r.song_id === songId);

async function lvPlan(first = false) {
  try {
    if (first) {
      // Meter readings this browser kept, for the versions the set still plays.
      const saved = lvSaved();
      const probe = await api(`/api/sets/${levels.setId}/levels`, { method: "POST", body: {} });
      for (const r of probe.rows) if (saved[r.version_id]) levels.measured[r.song_id] = saved[r.version_id].lufs;
    }
    const ref = $("#levels-ref").value;
    levels.plan = await api(`/api/sets/${levels.setId}/levels`, { method: "POST",
      body: { reference: ref ? Number(ref) : null, measured: levels.measured } });
    lvRender();
  } catch (err) {
    $("#levels-list").innerHTML = `<li class="hint">${esc(err.message)}</li>`;
  }
}

function lvRender() {
  const { rows, source } = levels.plan;
  const measuredCount = Object.keys(levels.measured).length;
  $("#levels-intro").innerHTML = source === "measured"
    ? `Using what you played: ${measuredCount} song${measuredCount === 1 ? "" : "s"} measured. Songs not measured yet are left as they are.`
    : measuredCount === 1
      ? `Estimated from each preset's settings for now. Measure one more song and your measurements take over.`
      : `Estimated from each preset's settings, no playing needed. For exact numbers, tap <b>Measure</b> on each song with the pedal plugged into this device: two or more measured songs replace the estimates.`;
  $("#levels-list").innerHTML = rows.map((r) => {
    const e = r.estimate;
    const off = r.offset;
    const cls = off == null ? "" : off >= 1 ? "hot" : off <= -1 ? "soft" : "ok";
    const word = off == null ? "Not measured" : off >= 1 ? `${lvDb(off)} hot` : off <= -1 ? `${lvDb(off)} soft` : "Level";
    const change = r.change
      ? `<span class="lv-change">Output ${lvDb(e.output_db)} → ${lvDb(r.output_to)}</span>`
      : `<span class="lv-change none">No change</span>`;
    const metered = levels.measured[r.song_id];
    const sub = [r.slot != null ? `Slot ${slotLabel(r.slot)}` : "Not on the pedal yet",
      metered != null ? `measured ${metered.toFixed(1)} LUFS` : `estimate ${lvDb(e.db)}`].join(" · ");
    const notes = [...e.notes, ...(r.short ? [r.short] : [])];
    const parts = e.snapshots.map((s) => `<tr><td>${esc(s.name)}${s.solo ? " (solo)" : ""}</td><td>${lvDb(s.db)}</td>
        <td>${s.parts.slice(0, 4).map((p) => `${esc(p.what)} ${lvDb(p.db)}`).join(", ") || "Nothing adds or takes level"}</td></tr>`).join("");
    return `<li>
      <div class="lv-head"><span class="lv-title">${esc(r.title)}<span class="sub">${esc(sub)}</span></span>
        <span class="lv-level ${cls}">${word}</span>${change}
        ${r.nam_usb ? "" : `<button type="button" class="ghost small" data-lv-measure="${r.song_id}">${metered != null ? "Measure again" : "Measure"}</button>`}
        ${metered != null ? `<button type="button" class="ghost small" data-lv-clear="${r.song_id}" aria-label="Forget this measurement">✕</button>` : ""}</div>
      ${notes.length ? `<ul class="lv-notes">${notes.map((n) => `<li>${esc(n)}</li>`).join("")}</ul>` : ""}
      <details><summary>Why, snapshot by snapshot</summary><table>${parts}</table></details>
    </li>`;
  }).join("") || `<li class="hint">No songs with a version to level.</li>`;
  const todo = rows.filter((r) => r.change);
  $("#levels-apply").disabled = !todo.length;
  $("#levels-apply").textContent = todo.length ? `Apply to ${todo.length} song${todo.length === 1 ? "" : "s"}` : "Already level";
  $("#levels-summary").textContent = todo.length
    ? "Each change is saved as a new \"Levelled\" version that the song opens on; the old one stays in its history. Then send the set to the pedal."
    : "Every song is within 1 dB of the others.";
}

async function lvApply() {
  const todo = levels.plan.rows.filter((r) => r.change);
  if (!todo.length) return;
  $("#levels-apply").disabled = true;
  try {
    const res = await api(`/api/sets/${levels.setId}/levels/apply`, { method: "POST",
      body: { changes: todo.map((r) => ({ version_id: r.version_id, change_db: r.change })) } });
    // A measurement belongs to the version it was made on: carry it over,
    // moved by the change, so the list shows the levelled set.
    for (const v of res.versions) {
      const lufs = levels.measured[v.song_id];
      if (lufs != null) { levels.measured[v.song_id] = lufs + (v.to - v.from); lvSave(v.version_id, levels.measured[v.song_id]); }
    }
    await loadState();
    renderSets();
    await lvPlan();
    toast(`Levelled ${res.versions.length} song${res.versions.length === 1 ? "" : "s"} ("${res.label}"). Send the set to the pedal to hear it.`);
    $("#levels-summary").innerHTML = `Saved. <button type="button" class="primary small" id="levels-send">Send set to pedal</button>`;
    $("#levels-send").onclick = async () => { lvStop(); $("#levels-dialog").close(); await pushSet(levels.setId); };
  } catch (err) {
    toast(err.message, true);
    $("#levels-apply").disabled = false;
  }
}

// --- The meter ---------------------------------------------------------------

const lvLufs = (meanSquare) => -0.691 + 10 * Math.log10(Math.max(meanSquare, 1e-12));

// Integrated loudness of 400 ms blocks (mean squares), gated as BS.1770 does.
function lvIntegrated(blocks) {
  const loud = blocks.filter((ms) => lvLufs(ms) > -70);
  if (!loud.length) return null;
  const rel = lvLufs(loud.reduce((a, b) => a + b, 0) / loud.length) - 10;
  const kept = loud.filter((ms) => lvLufs(ms) > rel);
  return { lufs: lvLufs(kept.reduce((a, b) => a + b, 0) / kept.length), blocks: kept.length };
}

async function lvInputs() {
  // Labels only show once the page may use an input, so ask first.
  const first = await navigator.mediaDevices.getUserMedia({ audio: true });
  first.getTracks().forEach((t) => t.stop());
  return (await navigator.mediaDevices.enumerateDevices()).filter((d) => d.kind === "audioinput");
}

async function lvMeasure(songId) {
  const row = lvRow(songId);
  const box = $("#levels-meter");
  lvStop();
  box.hidden = false;
  box.scrollIntoView({ block: "nearest" });
  if (!navigator.mediaDevices?.getUserMedia) {
    box.innerHTML = `<p>This browser can't record. Open the app in Chrome on the computer or phone the pedal is plugged into.</p>`;
    return;
  }
  let inputs;
  try { inputs = await lvInputs(); } catch (err) {
    box.innerHTML = `<p>Couldn't use an audio input: ${esc(err.message)}. Allow the microphone for this site, then try again. Only the pedal's own USB audio is used.</p>`;
    return;
  }
  const pedalIn = inputs.find((d) => /hx stomp|helix|line ?6/i.test(d.label));
  const chosen = localStorage.getItem("levels-input");
  const pick = inputs.find((d) => d.deviceId === chosen) || pedalIn;
  box.innerHTML = `
    <p><b>${esc(row.title)}</b>: switch the pedal to ${row.slot != null ? `slot <b>${slotLabel(row.slot)}</b>` : "this song"}, then tap Start and play the part you play most (usually the chorus) the way you would at a gig, for ${LV_SECONDS} seconds.</p>
    ${pedalIn ? "" : `<p class="hint">The pedal's USB audio isn't showing on this device. Plug the pedal into this computer or phone with its USB cable, or pick another input (a mic in front of the PA works too, if the room is quiet).</p>`}
    <label>Record from <select id="lv-input">${inputs.map((d) => `<option value="${esc(d.deviceId)}" ${pick && d.deviceId === pick.deviceId ? "selected" : ""}>${esc(d.label || "Audio input")}</option>`).join("")}</select></label>
    <div class="bar"><i id="lv-bar"></i></div>
    <div class="row"><span class="big" id="lv-now">–</span><span class="grow"></span>
      <button type="button" class="primary small" id="lv-go">Start</button>
      <button type="button" class="ghost small" id="lv-cancel">Cancel</button></div>
    <p class="hint" id="lv-status">Only the loudness is kept; nothing is recorded or sent anywhere.</p>`;
  $("#lv-cancel").onclick = () => { lvStop(); box.hidden = true; };
  $("#lv-go").onclick = () => lvRecord(row, $("#lv-input").value);
}

async function lvRecord(row, deviceId) {
  try { localStorage.setItem("levels-input", deviceId); } catch (_) { /* not kept */ }
  const status = $("#lv-status");
  const go = $("#lv-go");
  if (levels.meter) { lvFinish(row); return; } // Start doubles as Stop
  let stream;
  try {
    stream = await navigator.mediaDevices.getUserMedia({ audio: {
      deviceId: { exact: deviceId }, echoCancellation: false, noiseSuppression: false, autoGainControl: false } });
  } catch (err) { status.textContent = `Couldn't open that input: ${err.message}`; return; }
  const ctx = new AudioContext();
  const src = ctx.createMediaStreamSource(stream);
  // K-weighting: the head's high shelf, then the low roll-off.
  const shelf = new BiquadFilterNode(ctx, { type: "highshelf", frequency: 1681.97, gain: 4.0 });
  const hp = new BiquadFilterNode(ctx, { type: "highpass", frequency: 38.13, Q: 0.5 });
  const an = new AnalyserNode(ctx, { fftSize: 2048 });
  src.connect(shelf).connect(hp).connect(an);
  const buf = new Float32Array(an.fftSize);
  const frames = []; // [t, meanSquare]
  const started = performance.now();
  levels.meter = { stream, ctx, frames, timer: null, row };
  go.textContent = "Stop";
  status.textContent = "Listening... play now.";
  levels.meter.timer = setInterval(() => {
    an.getFloatTimeDomainData(buf);
    let sum = 0;
    for (let i = 0; i < buf.length; i++) sum += buf[i] * buf[i];
    const t = performance.now() - started;
    frames.push([t, sum / buf.length]);
    // Momentary loudness: the last 400 ms.
    const recent = frames.filter(([ft]) => ft > t - 400);
    const m = lvLufs(recent.reduce((a, [, ms]) => a + ms, 0) / recent.length);
    $("#lv-now").textContent = m > -70 ? `${m.toFixed(1)} LUFS` : "silence";
    $("#lv-bar").style.width = `${Math.max(0, Math.min(100, (m + 60) / 60 * 100))}%`;
    if (t >= LV_SECONDS * 1000) lvFinish(row);
  }, 50);
}

function lvStop() {
  const m = levels?.meter;
  if (!m) return null;
  clearInterval(m.timer);
  m.stream.getTracks().forEach((t) => t.stop());
  m.ctx.close().catch(() => {});
  levels.meter = null;
  return m.frames;
}

function lvFinish(row) {
  const frames = lvStop() || [];
  const blocks = [];
  // 400 ms blocks, overlapping by 75%, as BS.1770 sets them out.
  const end = frames.length ? frames[frames.length - 1][0] : 0;
  for (let t0 = 0; t0 + 400 <= end; t0 += 100) {
    const inside = frames.filter(([t]) => t >= t0 && t < t0 + 400);
    if (inside.length) blocks.push(inside.reduce((a, [, ms]) => a + ms, 0) / inside.length);
  }
  const result = lvIntegrated(blocks);
  const status = $("#lv-status");
  $("#lv-go").textContent = "Start";
  if (!result || result.blocks < 10 || result.lufs < -55) {
    status.textContent = "That was too quiet to measure. Check the pedal is the input and playing this song, then try again.";
    return;
  }
  levels.measured[row.song_id] = result.lufs;
  lvSave(row.version_id, result.lufs);
  $("#levels-meter").hidden = true;
  toast(`${row.title}: ${result.lufs.toFixed(1)} LUFS`);
  lvPlan();
}
