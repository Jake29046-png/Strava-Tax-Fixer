// Strava Tax Fixer - web build
// Runs entirely client-side: Pyodide (Python compiled to WebAssembly) executes
// the exact same fit_engine.py / xml_engine.py logic used in the desktop app,
// via web_bridge.py as the JS<->Python glue. Nothing is ever uploaded anywhere.

let pyodide = null;
let webBridge = null;
let currentHandle = null;
let currentFilename = null;
let currentSummary = null;
let currentFile = null;
let activityType = null;  // what was picked on the launch screen
let legs = [];            // multisport only: [{sport, summary, values, initial}]
let currentLeg = 0;
let pendingWorkingHandle = null; // set by preview/save after a successful apply_edits

const $ = (id) => document.getElementById(id);

const ADVANCED_IDS = ['f_elevation', 'f_hr', 'f_cadence', 'f_power', 'f_calories'];
// Every field a leg has its own value for. The start time (f_start) is kept
// apart, because it belongs to the whole activity.
const FIELD_IDS = ['f_distance', 'f_pool', 'f_duration', ...ADVANCED_IDS];
const initialValues = {}; // field id -> text the form was filled with

// Fields that don't apply to a sport. They're hidden and never saved.
const HIDDEN_FIELDS = {
  swim: ['f_elevation', 'f_power'],
  transition: ['f_pool', 'f_cadence', 'f_power'],
};
const hiddenFields = (sport) => HIDDEN_FIELDS[sport] || ['f_pool'];

// Saved copies start a minute earlier unless another start time is typed, so
// Strava doesn't reject the re-upload as a duplicate of the original.
const START_SHIFT_S = -60;
let originalStart = null; // 'YYYY-MM-DD HH:MM:SS', or null if the file has none

const currentSport = () => (legs.length ? legs[currentLeg].sport : activityType);

// Swims are measured in metres, everything else in km.
const distanceText = (km, sport) => (sport === 'swim' ? String(Math.round(km * 1000)) : km.toFixed(2));
const distanceLabel = (km, sport) => distanceText(km, sport) + (sport === 'swim' ? ' m' : ' km');
const distanceToKm = (text, sport) => Number(text) / (sport === 'swim' ? 1000 : 1);

// FIT stores pool length in metres, with a flag for pools measured in yards.
const poolUnit = (s) => (s.pool_in_yards ? { name: 'yd', metres: 0.9144 } : { name: 'm', metres: 1 });
const poolText = (s) => (s.pool_length_m ? String(Number((s.pool_length_m / poolUnit(s).metres).toFixed(2))) : '');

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

// ----------------------------------------------------------- activity type

const TYPE_NAMES = { run: 'Run', ride: 'Ride', swim: 'Swim', multisport: 'Multisport', other: 'Other' };
const LEG_NAMES = { run: 'Run', ride: 'Ride', swim: 'Swim', transition: 'Transition', walk: 'Walk', hike: 'Hike', other: 'Other' };

function showType(type) {
  activityType = type;
  $('typeName').textContent = TYPE_NAMES[type];
  document.querySelectorAll('.type-btn').forEach(b => b.setAttribute('aria-pressed', b.dataset.type === type));
}

document.querySelectorAll('.type-btn').forEach(btn => btn.addEventListener('click', () => {
  const wasMulti = activityType === 'multisport';
  const oldSport = currentSport();
  showType(btn.dataset.type);
  $('typeScreen').hidden = true;
  // Switching to or from multisport changes how an open file is split up.
  if (currentFile && wasMulti !== (activityType === 'multisport')) handleFile(currentFile);
  else changeSport(oldSport);
}));
$('changeTypeBtn').addEventListener('click', () => { $('typeScreen').hidden = false; });

// Shows the fields, labels and units that suit a sport.
function applySportToForm(s, sport) {
  const swim = sport === 'swim';
  const hidden = hiddenFields(sport);
  FIELD_IDS.forEach(id => { $(id).closest('.field-row').hidden = hidden.includes(id); });
  $('elevationHint').hidden = hidden.includes('f_elevation');
  const label = (id, text) => { $(id).closest('.field-row').querySelector('label').textContent = text; };
  label('f_distance', `New total distance (${swim ? 'm' : 'km'})`);
  label('f_cadence', swim ? 'Target avg stroke rate' : 'Target avg cadence');

  const hasPool = !!(s && s.pool_length_m);
  label('f_pool', `Pool length (${s ? poolUnit(s).name : 'm'})`);
  $('f_pool').disabled = !!s && !hasPool;
  $('f_pool').placeholder = s && !hasPool ? 'Not in file' : '';
  $('poolHint').hidden = !swim;
  $('poolHint').textContent = s && !hasPool
    ? "This file doesn't record a pool length, so edit the distance instead."
    : 'Changing the pool length updates the distance to match the lengths you swam.';
}

// Switches the open file to another single sport, keeping what's been typed.
function changeSport(oldSport) {
  const s = currentSummary;
  const sport = currentSport();
  applySportToForm(s, sport);
  if (!s) return;
  const typed = editedValue('f_distance');
  const km = distanceToKm(typed, oldSport);
  initialValues.f_distance = distanceText(s.distance_km, sport);
  $('f_distance').value = typed && Number.isFinite(km) ? distanceText(km, sport) : initialValues.f_distance;
  showStats(s);
  updatePaceReadout();
}

function showNotice(text) {
  $('typeNotice').textContent = text;
  $('typeNotice').hidden = !text;
}

// -------------------------------------------------------- multisport legs

function readFields() {
  return Object.fromEntries(FIELD_IDS.map(id => [id, $(id).value]));
}

// Remembers what's typed for the leg on screen before showing another one.
function stashLeg() {
  if (legs.length) legs[currentLeg].values = readFields();
}

function legEdited(leg) {
  return FIELD_IDS.some(id => leg.values && leg.values[id].trim() !== leg.initial[id]);
}

function markEditedLegs() {
  stashLeg();
  [...$('legButtons').children].forEach((btn, i) => btn.classList.toggle('edited', legEdited(legs[i])));
}

function selectLeg(i) {
  stashLeg();
  currentLeg = i;
  currentSummary = legs[i].summary;
  showStats(currentSummary);
  applySportToForm(currentSummary, legs[i].sport);
  Object.assign(initialValues, legs[i].initial);
  FIELD_IDS.forEach(id => { $(id).value = legs[i].values[id]; });
  const name = `leg ${i + 1} (${LEG_NAMES[legs[i].sport]})`;
  $('statsLabel').textContent = 'Current ' + name;
  $('editLabel').textContent = 'Edit ' + name;
  [...$('legButtons').children].forEach((btn, n) => btn.setAttribute('aria-pressed', n === i));
  updatePaceReadout();
}

function setUpLegs(newLegs) {
  legs = [];
  currentLeg = 0;
  $('legPicker').hidden = !newLegs.length;
  $('multiStartHint').hidden = !newLegs.length;
  $('statsLabel').textContent = 'Current activity';
  $('editLabel').textContent = 'Edit';
  $('legButtons').replaceChildren();
  if (!newLegs.length) return;

  const prepared = newLegs.map(leg => {
    populateFormFromSummary(leg.summary, leg.sport);
    return { ...leg, values: readFields(), initial: { ...initialValues } };
  });
  prepared.forEach((leg, i) => {
    const btn = document.createElement('button');
    btn.className = 'leg-btn';
    btn.textContent = `${i + 1}. ${LEG_NAMES[leg.sport]}`;
    const sub = document.createElement('span');
    sub.className = 'sub';
    sub.textContent = `${distanceLabel(leg.summary.distance_km, leg.sport)} · ${leg.summary.duration || '—'}`;
    btn.appendChild(sub);
    btn.addEventListener('click', () => selectLeg(i));
    $('legButtons').appendChild(btn);
  });
  // selectLeg() stashes the form into the current leg, so fill it with leg 1's.
  FIELD_IDS.forEach(id => { $(id).value = prepared[0].values[id]; });
  legs = prepared;
  selectLeg(0);
}

FIELD_IDS.forEach(id => $(id).addEventListener('input', () => { if (legs.length) markEditedLegs(); }));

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

  const resultJson = webBridge.load(name, content, activityType === 'multisport');
  const result = JSON.parse(resultJson);

  if (!result.ok) {
    $('dropzoneText').textContent = 'Drag & drop a .FIT, .TCX, or .GPX file here<br>or tap to browse';
    alert('Could not read this file: ' + result.error);
    log('ERROR loading ' + name + ': ' + result.error);
    return;
  }

  currentHandle = result.handle;
  currentFile = file;
  currentFilename = name;
  currentSummary = result.summary;

  $('dropzoneText').textContent = 'Loaded: ' + name;

  const s = result.summary;
  const multi = result.legs.length > 0;
  legs = []; // forget the previous file's legs

  $('statusLine').textContent = `${name} (${s.format.toUpperCase()}) · ${multi ? result.legs.length + ' legs · ' : ''}${s.num_laps} laps · ${s.num_records} records · start ${s.start_time || 'unknown'}`;

  if (multi && activityType !== 'multisport') {
    showNotice(`This is a multisport file, so I've switched from ${TYPE_NAMES[activityType]} to Multisport.`);
    showType('multisport');
  } else if (!multi && activityType === 'multisport') {
    showNotice('Only one activity was found in this file, so it will be edited as a whole.');
  } else {
    showNotice('');
  }

  originalStart = multi ? result.legs[0].summary.start_time : s.start_time;
  resetStart();

  showStats(s);
  applySportToForm(s, activityType);
  populateFormFromSummary(s, activityType);
  setUpLegs(result.legs);

  $('saveBtn').disabled = false;
  $('previewBtn').disabled = false;
  $('resetBtn').disabled = false;

  const km = multi ? result.legs.reduce((sum, leg) => sum + leg.summary.distance_km, 0) : s.distance_km;
  log(`Loaded ${name}: ${km.toFixed(2)} km, ${multi ? result.legs.length + ' legs, ' : ''}${s.num_laps} laps, ${s.num_records} records.`);
}

function showStats(s) {
  const swim = currentSport() === 'swim';
  $('statDistance').textContent = distanceLabel(s.distance_km, currentSport());
  $('statStart').textContent = s.start_time ? s.start_time.slice(11, 16) : '—';
  $('statGain').previousElementSibling.textContent = swim ? 'pool' : 'gain';
  if (swim) $('statGain').textContent = s.pool_length_m ? `${poolText(s)} ${poolUnit(s).name}` : '—';
  else $('statGain').textContent = s.elevation_gain_m != null ? Math.round(s.elevation_gain_m) + ' m' : '—';
  $('statDuration').textContent = s.duration || '—';
}

function populateFormFromSummary(s, sport) {
  $('f_distance').value = distanceText(s.distance_km, sport);
  $('f_pool').value = poolText(s);
  $('f_duration').value = s.duration || '';
  $('f_elevation').value = '0';
  $('f_hr').value = s.avg_heart_rate != null ? Math.round(s.avg_heart_rate) : '';
  $('f_cadence').value = s.avg_cadence != null ? Math.round(s.avg_cadence) : '';
  $('f_power').value = s.avg_power != null ? Math.round(s.avg_power) : '';
  $('f_calories').value = s.calories != null ? Math.round(s.calories) : '';
  FIELD_IDS.forEach(id => { initialValues[id] = $(id).value; });
  updatePaceReadout();
}

// The form shows rounded values, so sending an untouched field back would
// count as an edit (10.004 km -> 10.00 km). Untouched fields are sent blank,
// which web_bridge.apply_edits treats as "no change".
function editedValue(id, values = readFields(), initial = initialValues) {
  const value = values[id].trim();
  return value === initial[id] ? '' : value;
}

// ------------------------------------------------------ start time, advanced

// Both work on the file's local time, so no time zone conversion is wanted.
const startToMs = (text) => {
  const iso = text.trim().replace(' ', 'T') + '.000Z';
  const ms = Date.parse(iso);
  return Number.isFinite(ms) && new Date(ms).toISOString() === iso ? ms : NaN;
};
const msToStart = (ms) => new Date(ms).toISOString().slice(0, 19).replace('T', ' ');
const defaultStart = () => (originalStart ? msToStart(startToMs(originalStart) + START_SHIFT_S * 1000) : '');

function resetStart() {
  $('f_start').value = defaultStart();
  $('f_start').disabled = !originalStart;
  $('f_start').placeholder = originalStart ? 'YYYY-MM-DD HH:MM:SS' : 'Not in file';
}

// Seconds to move the activity by. NaN if the typed start time isn't valid.
function startShift() {
  const typed = $('f_start').value.trim();
  if (!originalStart || !typed) return START_SHIFT_S;
  return (startToMs(typed) - startToMs(originalStart)) / 1000;
}

// Flags edits that would otherwise be out of sight while Advanced is closed.
function updateAdvancedMark() {
  const hidden = hiddenFields(currentSport());
  const start = $('f_start').value.trim();
  $('advancedMark').hidden = !((start && start !== defaultStart())
    || ADVANCED_IDS.some(id => !hidden.includes(id) && editedValue(id)));
}

[...ADVANCED_IDS, 'f_start'].forEach(id => $(id).addEventListener('input', updateAdvancedMark));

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

// Swims are paced per 100 m, everything else per km.
function formatPace(km, seconds, sport) {
  const swim = sport === 'swim';
  const total = Math.round(seconds / km / (swim ? 10 : 1));
  const h = Math.floor(total / 3600);
  const m = Math.floor((total % 3600) / 60);
  const ss = String(total % 60).padStart(2, '0');
  return (h ? `${h}:${String(m).padStart(2, '0')}` : m) + `:${ss} ${swim ? '/100m' : '/km'}`;
}

function formatSpeed(km, seconds) {
  return (km / (seconds / 3600)).toFixed(1) + ' km/h';
}

function updatePaceReadout() {
  const s = currentSummary;
  if (!s) return;
  updateAdvancedMark();
  $('paceReadout').hidden = false;
  const sport = currentSport();
  $('paceRow').hidden = sport === 'ride'; // rides go by speed alone

  // A blank or untouched field means "no change", so use the file's own value.
  const distText = editedValue('f_distance');
  const durText = editedValue('f_duration');
  const oldKm = s.distance_km;
  const oldSecs = s.duration ? parseDuration(s.duration) : null;
  const km = distText ? distanceToKm(distText, sport) : oldKm;
  const secs = durText ? parseDuration(durText) : oldSecs;

  const usable = (d, t) => Number.isFinite(d) && d > 0 && Number.isFinite(t) && t > 0;
  // The engine can only rescale a distance/duration the file already has.
  const hasOld = usable(oldKm, oldSecs);
  const hasNew = hasOld && usable(km, secs);

  for (const [id, format] of [['paceValue', formatPace], ['speedValue', formatSpeed]]) {
    const before = hasOld ? format(oldKm, oldSecs, sport) : null;
    const after = hasNew ? format(km, secs, sport) : '—';
    const changed = hasNew && after !== before;
    $(id).textContent = changed ? `${before} → ${after}` : after;
    $(id).classList.toggle('changed', changed);
  }
}

// The lengths swum stay the same, so distance follows the pool length. It can
// still be changed by hand afterwards.
function updateDistanceFromPool() {
  const s = currentSummary;
  if (!s || !s.pool_length_m) return;
  const typed = editedValue('f_pool');
  const ratio = typed ? Number(typed) * poolUnit(s).metres / s.pool_length_m : 1;
  if (!Number.isFinite(ratio) || ratio <= 0) return;
  $('f_distance').value = typed ? distanceText(s.distance_km * ratio, 'swim') : initialValues.f_distance;
}

$('f_pool').addEventListener('input', updateDistanceFromPool);
['f_distance', 'f_duration', 'f_pool'].forEach(id => $(id).addEventListener('input', updatePaceReadout));

function editsFrom(values, initial, sport, summary) {
  values = { ...values };
  hiddenFields(sport).forEach(id => { values[id] = ''; });
  // Text that isn't a number is passed on as it is, for the engine to reject.
  const convert = (id, toEngineUnit) => {
    const text = editedValue(id, values, initial);
    const n = toEngineUnit(text);
    return text && Number.isFinite(n) ? String(n) : text;
  };
  return {
    distance_km: convert('f_distance', t => distanceToKm(t, sport)),
    pool_length_m: convert('f_pool', t => Number(t) * poolUnit(summary).metres),
    duration: editedValue('f_duration', values, initial),
    elevation_m: editedValue('f_elevation', values, initial),
    heart_rate: editedValue('f_hr', values, initial),
    cadence: editedValue('f_cadence', values, initial),
    power: editedValue('f_power', values, initial),
    calories: editedValue('f_calories', values, initial),
  };
}

function collectEdits() {
  if (!legs.length) {
    return { ...editsFrom(readFields(), initialValues, activityType, currentSummary), start_shift_s: startShift() };
  }
  stashLeg();
  return {
    start_shift_s: startShift(),
    legs: legs.map(leg => editsFrom(leg.values, leg.initial, leg.sport, leg.summary)),
  };
}

function applyEdits() {
  if (!currentHandle) return null;
  const edits = collectEdits();
  if (Number.isNaN(edits.start_shift_s)) {
    return { ok: false, error: 'the start time must look like 2026-01-31 09:30:00.' };
  }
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
  if (!currentSummary) return;
  // Multisport: resets the leg on screen, plus the shared start time.
  resetStart();
  FIELD_IDS.forEach(id => { $(id).value = initialValues[id]; });
  updatePaceReadout();
  if (legs.length) markEditedLegs();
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
