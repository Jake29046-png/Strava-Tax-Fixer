// Strava Tax Fixer - web build
// Runs entirely client-side: Pyodide (Python compiled to WebAssembly) executes
// the exact same fit_engine.py / xml_engine.py logic used in the desktop app,
// via web_bridge.py as the JS<->Python glue. Nothing is ever uploaded anywhere.

let pyodide = null;
let webBridge = null;
let currentHandle = null;
let currentFilename = null;
let currentSummary = null;
let pendingWorkingHandle = null; // set by preview/save after a successful apply_edits

const $ = (id) => document.getElementById(id);

function log(msg) {
  const el = $('log');
  el.textContent += '\n' + msg;
  el.scrollTop = el.scrollHeight;
}

window.addEventListener('error', (e) => {
  log('JS ERROR: ' + e.message + ' (' + e.filename + ':' + e.lineno + ')');
});
window.addEventListener('unhandledrejection', (e) => {
  log('PROMISE REJECTION: ' + (e.reason && e.reason.message ? e.reason.message : e.reason));
});

function setLoading(text) {
  $('loadingOverlay').style.display = 'flex';
  $('loadingText').textContent = text;
}
function hideLoading() {
  $('loadingOverlay').style.display = 'none';
}

async function boot() {
  try {
    setLoading('Loading Python runtime…');
    pyodide = await loadPyodide();

    setLoading('Loading activity engine…');
    const files = ['fit_engine.py', 'xml_engine.py', 'web_bridge.py'];
    for (const f of files) {
      const resp = await fetch(f);
      if (!resp.ok) throw new Error(`Failed to fetch ${f}: ${resp.status}`);
      const text = await resp.text();
      pyodide.FS.writeFile(f, text);
    }
    await pyodide.runPythonAsync(`
import sys
sys.path.insert(0, '.')
import web_bridge
`);
    webBridge = pyodide.pyimport('web_bridge');
    hideLoading();
    log('Ready. Everything runs on this device - no uploads.');
  } catch (err) {
    setLoading('Failed to start: ' + err.message + ' — try reloading.');
    console.error(err);
  }
}

// ------------------------------------------------------------ file loading

function bytesToBase64(bytes) {
  let binary = '';
  const chunk = 0x8000;
  for (let i = 0; i < bytes.length; i += chunk) {
    binary += String.fromCharCode.apply(null, bytes.subarray(i, i + chunk));
  }
  return btoa(binary);
}

function base64ToBytes(b64) {
  const binary = atob(b64);
  const bytes = new Uint8Array(binary.length);
  for (let i = 0; i < binary.length; i++) bytes[i] = binary.charCodeAt(i);
  return bytes;
}

async function handleFile(file) {
  log('handleFile() started for ' + file.name);
  if (!webBridge) {
    log('ERROR: webBridge not ready yet (Pyodide still loading?)');
    alert('Still starting up - please wait a few seconds and try again.');
    return;
  }
  const name = file.name;
  const ext = name.toLowerCase().slice(name.lastIndexOf('.'));
  if (!['.fit', '.tcx', '.gpx'].includes(ext)) {
    alert('Please choose a .fit, .tcx, or .gpx file.');
    return;
  }

  $('dropzoneText').textContent = 'Loading ' + name + '…';

  let content;
  if (ext === '.fit') {
    const buf = new Uint8Array(await file.arrayBuffer());
    content = bytesToBase64(buf);
  } else {
    content = await file.text();
  }

  const resultJson = webBridge.load(name, content);
  const result = JSON.parse(resultJson);

  if (!result.ok) {
    $('dropzoneText').textContent = 'Drag & drop a .FIT, .TCX, or .GPX file here<br>or tap to browse';
    alert('Could not read this file: ' + result.error);
    log('ERROR loading ' + name + ': ' + result.error);
    return;
  }

  currentHandle = result.handle;
  currentFilename = name;
  currentSummary = result.summary;

  $('dropzoneText').textContent = 'Loaded: ' + name;

  const s = result.summary;
  $('statDistance').textContent = s.distance_km.toFixed(2) + ' km';
  $('statStart').textContent = s.start_time ? s.start_time.slice(11, 16) : '—';
  $('statGain').textContent = s.elevation_gain_m != null ? Math.round(s.elevation_gain_m) + ' m' : '—';
  $('statHr').textContent = s.avg_heart_rate != null ? Math.round(s.avg_heart_rate) : '—';

  $('statusLine').textContent = `${name} (${s.format.toUpperCase()}) · ${s.num_laps} laps · ${s.num_records} records · start ${s.start_time || 'unknown'}`;

  populateFormFromSummary(s);

  $('saveBtn').disabled = false;
  $('previewBtn').disabled = false;
  $('resetBtn').disabled = false;

  log(`Loaded ${name}: ${s.distance_km.toFixed(2)} km, ${s.num_laps} laps, ${s.num_records} records.`);
}

const FIELD_IDS = ['f_distance', 'f_start', 'f_elevation', 'f_hr', 'f_duration', 'f_cadence', 'f_power', 'f_calories'];
const initialValues = {}; // field id -> text the form was filled with

function populateFormFromSummary(s) {
  $('f_distance').value = s.distance_km.toFixed(2);
  $('f_start').value = s.start_time || '';
  $('f_elevation').value = '0';
  $('f_hr').value = s.avg_heart_rate != null ? Math.round(s.avg_heart_rate) : '';
  $('f_duration').value = s.duration || '';
  $('f_cadence').value = s.avg_cadence != null ? Math.round(s.avg_cadence) : '';
  $('f_power').value = s.avg_power != null ? Math.round(s.avg_power) : '';
  $('f_calories').value = s.calories != null ? Math.round(s.calories) : '';
  FIELD_IDS.forEach(id => { initialValues[id] = $(id).value; });
  updatePaceReadout();
}

// The form shows rounded values, so sending an untouched field back would
// count as an edit (10.004 km -> 10.00 km). Untouched fields are sent blank,
// which web_bridge.apply_edits treats as "no change".
function editedValue(id) {
  const value = $(id).value.trim();
  return value === initialValues[id] ? '' : value;
}

// -------------------------------------------------------- live pace/speed

// Accepts the same formats as web_bridge._parse_duration: HH:MM:SS, MM:SS,
// or plain seconds. Returns seconds, or null if it isn't a valid duration.
function parseDuration(text) {
  const parts = text.trim().split(':').map(p => p.trim());
  if (parts.length > 3) return null;
  const secs = parts.pop();
  if (!/^(\d+\.?\d*|\.\d+)$/.test(secs) || !parts.every(p => /^\d+$/.test(p))) return null;
  return parts.reduce((total, p) => total * 60 + Number(p), 0) * 60 + Number(secs);
}

function formatPace(km, seconds) {
  const total = Math.round(seconds / km);
  const h = Math.floor(total / 3600);
  const m = Math.floor((total % 3600) / 60);
  const ss = String(total % 60).padStart(2, '0');
  return (h ? `${h}:${String(m).padStart(2, '0')}` : m) + `:${ss} /km`;
}

function formatSpeed(km, seconds) {
  return (km / (seconds / 3600)).toFixed(1) + ' km/h';
}

function updatePaceReadout() {
  const s = currentSummary;
  if (!s) return;
  $('paceReadout').hidden = false;

  // A blank or untouched field means "no change", so use the file's own value.
  const distText = editedValue('f_distance');
  const durText = editedValue('f_duration');
  const oldKm = s.distance_km;
  const oldSecs = s.duration ? parseDuration(s.duration) : null;
  const km = distText ? Number(distText) : oldKm;
  const secs = durText ? parseDuration(durText) : oldSecs;

  const usable = (d, t) => Number.isFinite(d) && d > 0 && Number.isFinite(t) && t > 0;
  // The engine can only rescale a distance/duration the file already has.
  const hasOld = usable(oldKm, oldSecs);
  const hasNew = hasOld && usable(km, secs);

  for (const [id, format] of [['paceValue', formatPace], ['speedValue', formatSpeed]]) {
    const before = hasOld ? format(oldKm, oldSecs) : null;
    const after = hasNew ? format(km, secs) : '—';
    const changed = hasNew && after !== before;
    $(id).textContent = changed ? `${before} → ${after}` : after;
    $(id).classList.toggle('changed', changed);
  }
}

['f_distance', 'f_duration'].forEach(id => $(id).addEventListener('input', updatePaceReadout));

function collectEdits() {
  return {
    distance_km: editedValue('f_distance'),
    start_time: editedValue('f_start'),
    elevation_m: editedValue('f_elevation'),
    heart_rate: editedValue('f_hr'),
    duration: editedValue('f_duration'),
    cadence: editedValue('f_cadence'),
    power: editedValue('f_power'),
    calories: editedValue('f_calories'),
  };
}

function applyEdits() {
  if (!currentHandle) return null;
  const edits = collectEdits();
  const resultJson = webBridge.apply_edits(currentHandle, JSON.stringify(edits));
  return JSON.parse(resultJson);
}

// ---------------------------------------------------------------- actions

$('dropzone').addEventListener('click', () => {
  log('dropzone tapped, opening picker…');
  $('fileInput').click();
});
$('fileInput').addEventListener('change', (e) => {
  log('picker closed, files selected: ' + e.target.files.length);
  if (e.target.files.length) {
    log('selected file: ' + e.target.files[0].name + ' (' + e.target.files[0].size + ' bytes)');
    handleFile(e.target.files[0]);
  }
});
['dragover', 'dragenter'].forEach(evt =>
  $('dropzone').addEventListener(evt, (e) => { e.preventDefault(); $('dropzone').classList.add('dragover'); })
);
['dragleave', 'drop'].forEach(evt =>
  $('dropzone').addEventListener(evt, (e) => { e.preventDefault(); $('dropzone').classList.remove('dragover'); })
);
$('dropzone').addEventListener('drop', (e) => {
  if (e.dataTransfer.files.length) handleFile(e.dataTransfer.files[0]);
});

$('resetBtn').addEventListener('click', () => {
  if (currentSummary) populateFormFromSummary(currentSummary);
});

$('saveBtn').addEventListener('click', () => {
  if (!currentHandle) return;
  const result = applyEdits();
  if (!result.ok) {
    alert('Could not apply edits: ' + (result.error || 'unknown error'));
    log('ERROR: ' + (result.error || 'unknown error'));
    return;
  }
  if (result.no_changes) {
    alert('No values were changed.');
    return;
  }

  const finalJson = webBridge.finalize(result.working_handle, currentFilename);
  const final = JSON.parse(finalJson);
  if (!final.ok) {
    alert('Could not save: ' + final.error);
    log('ERROR saving: ' + final.error);
    return;
  }

  const bytes = base64ToBytes(final.content_b64);
  const blob = new Blob([bytes], { type: final.mime });
  const url = URL.createObjectURL(blob);
  const a = document.createElement('a');
  a.href = url;
  a.download = final.filename;
  document.body.appendChild(a);
  a.click();
  document.body.removeChild(a);
  setTimeout(() => URL.revokeObjectURL(url), 4000);

  log('Saved ' + final.filename);
  result.changes.forEach(c => log('  - ' + c));
});

let leafletMap = null;
let leafletLine = null;

$('previewBtn').addEventListener('click', () => {
  if (!currentHandle) return;
  const result = applyEdits();
  if (!result.ok) {
    alert('Could not build preview: ' + (result.error || 'unknown error'));
    return;
  }

  const profile = result.profile;
  $('previewChanges').textContent = result.no_changes
    ? 'Showing the current file (no pending edits).'
    : 'Showing your pending edits (not yet saved): ' + (result.changes || []).join('; ');

  $('previewModal').classList.add('open');

  // Route map (Leaflet + real OpenStreetMap tiles)
  const pts = [];
  for (let i = 0; i < profile.lat_deg.length; i++) {
    if (profile.lat_deg[i] != null && profile.lon_deg[i] != null) {
      pts.push([profile.lat_deg[i], profile.lon_deg[i]]);
    }
  }
  setTimeout(() => { // let the modal actually be visible before Leaflet measures it
    if (!leafletMap) {
      leafletMap = L.map('map', { zoomControl: false, attributionControl: true });
      L.tileLayer('https://tile.openstreetmap.org/{z}/{x}/{y}.png', {
        maxZoom: 19, attribution: '© OpenStreetMap'
      }).addTo(leafletMap);
    }
    if (pts.length > 1) {
      if (leafletLine) leafletMap.removeLayer(leafletLine);
      leafletLine = L.polyline(pts, { color: '#F74F00', weight: 3 }).addTo(leafletMap);
      leafletMap.fitBounds(leafletLine.getBounds(), { padding: [16, 16] });
    }
    leafletMap.invalidateSize();
  }, 50);

  drawElevationChart(profile.distance_m, profile.altitude_m);
});

$('closePreviewBtn').addEventListener('click', () => {
  $('previewModal').classList.remove('open');
});

function drawElevationChart(distances, altitudes) {
  const canvas = $('elevCanvas');
  const ctx = canvas.getContext('2d');
  const w = canvas.width, h = canvas.height;
  ctx.clearRect(0, 0, w, h);

  const pts = [];
  for (let i = 0; i < distances.length; i++) {
    if (altitudes[i] != null) pts.push([distances[i], altitudes[i]]);
  }
  if (pts.length < 2) {
    ctx.fillStyle = '#A8A8A3';
    ctx.font = '13px sans-serif';
    ctx.fillText('No altitude data in this file', 16, h / 2);
    return;
  }

  const xs = pts.map(p => p[0]), ys = pts.map(p => p[1]);
  const xMin = Math.min(...xs), xMax = Math.max(...xs);
  const yMin = Math.min(...ys), yMax = Math.max(...ys);
  const pad = 12, yPad = (yMax - yMin) * 0.1 || 1;

  const xTo = (x) => pad + (x - xMin) / (xMax - xMin || 1) * (w - 2 * pad);
  const yTo = (y) => h - pad - (y - (yMin - yPad)) / ((yMax + yPad) - (yMin - yPad) || 1) * (h - 2 * pad);

  ctx.beginPath();
  ctx.moveTo(xTo(pts[0][0]), yTo(pts[0][1]));
  for (const [x, y] of pts) ctx.lineTo(xTo(x), yTo(y));
  ctx.strokeStyle = '#c0392b';
  ctx.lineWidth = 2;
  ctx.stroke();
}

boot();
