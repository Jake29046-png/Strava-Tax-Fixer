"""
web_bridge.py - the JS <-> Python interface for the browser build.

Runs inside Pyodide (Python compiled to WebAssembly, executing in-browser).
Every function here takes and returns plain strings (JSON, base64, or plain
text) so the JS side never needs to know anything about Python objects -
just call these functions and parse/build simple values.

Reuses fit_engine.py and xml_engine.py completely unchanged (aside from the
parse_string() addition to xml_engine.py, which the desktop app also uses
via parse_file() - same code path, just entered differently). No engine
logic is duplicated here - this is purely plumbing: base64/JSON in, base64/
JSON out, and a handle registry so multi-step JS calls (load, then edit,
then save) can refer back to the same in-memory activity.
"""

import base64
import json
import os
import uuid

import fit_engine as fe
import xml_engine as xe

# ---------------------------------------------------------------- registry
# Loaded/working activities live here, keyed by an opaque handle string.
# Nothing here is written to disk - it's browser tab memory only.
_registry = {}


def _new_handle(fmt, ctx):
    h = uuid.uuid4().hex[:12]
    _registry[h] = (fmt, ctx)
    return h


def _get(handle):
    if handle not in _registry:
        raise KeyError(f"Unknown or expired handle: {handle}")
    return _registry[handle]


# ------------------------------------------------------------- duration fmt

def _format_duration(seconds):
    if seconds is None:
        return ""
    seconds = max(0, int(round(seconds)))
    h, rem = divmod(seconds, 3600)
    m, s = divmod(rem, 60)
    return f"{h:02d}:{m:02d}:{s:02d}"


def _parse_duration(text):
    parts = text.strip().split(':')
    if len(parts) == 3:
        h, m, s = parts
        return int(h) * 3600 + int(m) * 60 + float(s)
    elif len(parts) == 2:
        m, s = parts
        return int(m) * 60 + float(s)
    elif len(parts) == 1:
        return float(parts[0])
    raise ValueError(f"Can't parse duration: {text!r}")


# --------------------------------------------------------- summary/profile

def _build_summary_dict(fmt, ctx, engine):
    summary = engine.get_summary(ctx)
    profile = engine.extract_profile(ctx)

    alts = [a for a in profile['altitude_m'] if a is not None]
    hrs = [h for h in profile['heart_rate'] if h is not None]
    cads = [c for c in profile['cadence'] if c is not None]
    pwrs = [p for p in profile['power'] if p is not None]
    elev_gain = sum(max(0, b - a) for a, b in zip(alts, alts[1:])) if len(alts) > 1 else None

    start_dt = None
    if summary['start_raw'] is not None:
        start_dt = _engine_for(fmt).raw_to_local_dt(summary['start_raw'], summary['tz_offset_s'])

    return {
        'format': fmt,
        'distance_km': round((summary['total_distance_m'] or 0) / 1000.0, 3),
        'start_time': start_dt.strftime('%Y-%m-%d %H:%M:%S') if start_dt else None,
        'duration': _format_duration(summary['duration_s']),
        'elevation_gain_m': round(elev_gain, 1) if elev_gain is not None else None,
        'avg_heart_rate': round(sum(hrs) / len(hrs), 1) if hrs else None,
        'avg_cadence': round(sum(cads) / len(cads), 1) if cads else None,
        'avg_power': round(sum(pwrs) / len(pwrs), 1) if pwrs else None,
        'calories': summary['calories'],
        'pool_length_m': summary.get('pool_length_m'),  # FIT pool swims only
        'pool_in_yards': summary.get('pool_in_yards', False),
        'num_laps': summary['num_laps'],
        'num_records': summary['num_records'],
    }


def _downsample(items, max_points=800):
    n = len(items)
    if n <= max_points:
        return items
    step = n / max_points
    return [items[int(i * step)] for i in range(max_points)]


_PROFILE_KEYS = ('distance_m', 'altitude_m', 'heart_rate', 'lat_deg', 'lon_deg')


def _build_profile_json(engine, ctx):
    profile = engine.extract_profile(ctx)
    out = {}
    for key in _PROFILE_KEYS:
        out[key] = _downsample(profile[key])
    return out


# ---------------------------------------------------------------- load/save

def load(filename, content, multisport=False):
    """content: for .fit, a base64 string of the raw bytes.
    For .tcx/.gpx, the plain XML text.
    multisport: whether the user said this is a multisport file. FIT and TCX
    files with several legs are always treated as multisport, because editing
    them as one activity would mix the legs up. GPX files are only split when
    asked, since several tracks can also just be one recording with breaks.
    Returns JSON: {ok, handle, summary, profile, legs} or {ok:false, error}.
    legs is [{sport, summary}], or [] when the file is a single activity."""
    try:
        ext = os.path.splitext(filename)[1].lower()
        if ext == '.fit':
            data = bytearray(base64.b64decode(content))
            records, hsize, dsize = fe.parse(data)
            ctx = _FitCtx(data, records, hsize, dsize)
            fmt = 'fit'
            engine = _FitEngineShim
        elif ext in ('.tcx', '.gpx'):
            ctx = xe.parse_string(content)
            fmt = ctx.fmt
            engine = xe
        else:
            return json.dumps({'ok': False, 'error': f"Unsupported file type '{ext}'. Use .fit, .tcx, or .gpx."})

        legs = _find_legs(fmt, ctx) if multisport or fmt != 'gpx' else []
        handle = _new_handle(fmt, ctx)
        summary = _build_summary_dict(fmt, ctx, engine)
        return json.dumps({
            'ok': True, 'handle': handle, 'summary': summary,
            'profile': _build_multisport_profile_json(legs) if legs else _build_profile_json(engine, ctx),
            'legs': [{'sport': leg.sport, 'summary': _build_summary_dict(fmt, leg, _LegEngine)} for leg in legs],
        })
    except Exception as e:
        return json.dumps({'ok': False, 'error': str(e)})


class _FitCtx:
    def __init__(self, data, records, hsize, dsize):
        self.data = data
        self.records = records
        self.hsize = hsize
        self.dsize = dsize


class _FitEngineShim:
    """Adapts fit_engine's (data, records) function signatures to the same
    ctx-based calling convention xml_engine uses, so the rest of this module
    can treat both formats identically."""

    @staticmethod
    def get_summary(ctx):
        return fe.get_summary(ctx.data, ctx.records)

    @staticmethod
    def extract_profile(ctx):
        return fe.extract_route_and_profile(ctx.data, ctx.records)

    @staticmethod
    def raw_to_local_dt(raw, tz_offset_s):
        return fe.raw_to_local_dt(raw, tz_offset_s)

    @staticmethod
    def local_dt_to_raw(dt, tz_offset_s):
        return fe.local_dt_to_raw(dt, tz_offset_s)

    @staticmethod
    def clone_context(ctx):
        return _FitCtx(bytearray(ctx.data), ctx.records, ctx.hsize, ctx.dsize)

    @staticmethod
    def apply_distance_scale(ctx, ratio):
        return fe.apply_distance_scale(ctx.data, ctx.records, ratio)

    @staticmethod
    def apply_pool_length(ctx, new_length_m):
        return fe.apply_pool_length(ctx.data, ctx.records, new_length_m)

    @staticmethod
    def apply_time_shift(ctx, shift_seconds):
        return fe.apply_time_shift(ctx.data, ctx.records, shift_seconds)

    @staticmethod
    def apply_altitude_shift(ctx, delta_m):
        return fe.apply_altitude_shift(ctx.data, ctx.records, delta_m)

    @staticmethod
    def apply_heart_rate_scale(ctx, ratio):
        return fe.apply_heart_rate_scale(ctx.data, ctx.records, ratio)

    @staticmethod
    def apply_cadence_scale(ctx, ratio):
        return fe.apply_cadence_scale(ctx.data, ctx.records, ratio)

    @staticmethod
    def apply_power_scale(ctx, ratio):
        return fe.apply_power_scale(ctx.data, ctx.records, ratio)

    @staticmethod
    def apply_calories_scale(ctx, ratio):
        return fe.apply_calories_scale(ctx.data, ctx.records, ratio)

    @staticmethod
    def apply_duration_scale(ctx, ratio, start_raw):
        return fe.apply_duration_scale(ctx.data, ctx.records, ratio, start_raw)

    @staticmethod
    def validate(ctx):
        fe.parse(ctx.data)
        return True

    @staticmethod
    def serialize(ctx):
        fe.rewrite_crc(ctx.data, ctx.hsize, ctx.dsize)
        return bytes(ctx.data)


def _engine_for(fmt):
    return _FitEngineShim if fmt == 'fit' else xe


# -------------------------------------------------------------- multisport

class _Leg:
    """One leg of a multisport activity. `ctx` is a context holding just this
    leg, `parent` the whole file, `parts` all the legs in engine form."""

    def __init__(self, fmt, parent, parts, index):
        self.fmt = fmt
        self.parent = parent
        self.parts = parts
        self.index = index
        if fmt == 'fit':
            self.ctx = _FitCtx(parent.data, parts[index], parent.hsize, parent.dsize)
            self.sport = fe.leg_sport(parent.data, parts[index])
        else:
            self.ctx = parts[index]
            self.sport = xe.leg_sport(parts[index])


def _find_legs(fmt, ctx):
    parts = fe.find_legs(ctx.data, ctx.records) if fmt == 'fit' else xe.find_legs(ctx)
    return [_Leg(fmt, ctx, parts, i) for i in range(len(parts))]


class _LegEngine:
    """The same interface as the other engines, for a single _Leg."""

    @staticmethod
    def get_summary(leg):
        if leg.fmt == 'fit':
            return fe.get_leg_summary(leg.parent.data, leg.parent.records, leg.parts, leg.index)
        return xe.get_summary(leg.ctx)

    @staticmethod
    def extract_profile(leg):
        if leg.fmt == 'fit':
            return fe.extract_leg_profile(leg.parent.data, leg.parts, leg.index)
        return xe.extract_profile(leg.ctx)

    @staticmethod
    def apply_distance_scale(leg, ratio):
        if leg.fmt == 'fit':
            return fe.apply_leg_distance_scale(leg.parent.data, leg.parts, leg.index, ratio)
        return xe.apply_distance_scale(leg.ctx, ratio)

    @staticmethod
    def apply_duration_scale(leg, ratio, start_raw):
        # start_raw is ignored: an earlier leg's edit may have moved this one.
        if leg.fmt == 'fit':
            return fe.apply_leg_duration_scale(leg.parent.data, leg.parent.records, leg.parts, leg.index, ratio)
        return xe.apply_leg_duration_scale(leg.parts, leg.index, ratio)

    @staticmethod
    def apply_pool_length(leg, new_length_m):
        return _engine_for(leg.fmt).apply_pool_length(leg.ctx, new_length_m)

    @staticmethod
    def apply_altitude_shift(leg, delta_m):
        return _engine_for(leg.fmt).apply_altitude_shift(leg.ctx, delta_m)

    @staticmethod
    def apply_heart_rate_scale(leg, ratio):
        return _engine_for(leg.fmt).apply_heart_rate_scale(leg.ctx, ratio)

    @staticmethod
    def apply_cadence_scale(leg, ratio):
        return _engine_for(leg.fmt).apply_cadence_scale(leg.ctx, ratio)

    @staticmethod
    def apply_power_scale(leg, ratio):
        return _engine_for(leg.fmt).apply_power_scale(leg.ctx, ratio)

    @staticmethod
    def apply_calories_scale(leg, ratio):
        return _engine_for(leg.fmt).apply_calories_scale(leg.ctx, ratio)


def _build_multisport_profile_json(legs):
    """The legs' profiles joined end to end, with one running distance."""
    out = {key: [] for key in _PROFILE_KEYS}
    offset = 0.0
    for leg in legs:
        profile = _LegEngine.extract_profile(leg)
        out['distance_m'] += [offset + d for d in profile['distance_m']]
        for key in _PROFILE_KEYS[1:]:
            out[key] += profile[key]
        offset += max(profile['distance_m'], default=0.0)
    return {key: _downsample(values) for key, values in out.items()}


def _apply_multisport_edits(fmt, ctx, working, edits):
    """Applies each leg's edits to `working`. Returns the list of changes."""
    legs = _find_legs(fmt, ctx)
    working_legs = _find_legs(fmt, working)
    if len(edits['legs']) != len(legs):
        raise ValueError("The edits don't match this file's legs.")
    changes = []
    for leg, working_leg, leg_edits in zip(legs, working_legs, edits['legs']):
        name = f"leg {leg.index + 1} ({leg.sport})"
        changes += [f"{name} {c}" for c in _apply_field_edits(fmt, _LegEngine, leg, working_leg, leg_edits)]
    return changes


def _apply_field_edits(fmt, engine, ctx, working, edits):
    """Applies one activity's (or one leg's) edits to `working`. Returns the
    list of changes made."""
    summary = engine.get_summary(ctx)
    changes = []

    distance_km = edits.get('distance_km', '').strip()
    if distance_km:
        new_km = float(distance_km)
        old_m = summary['total_distance_m']
        if old_m and old_m > 0 and abs(new_km * 1000 - old_m) > 0.001:
            ratio = (new_km * 1000.0) / old_m
            n = engine.apply_distance_scale(working, ratio)
            note = " (rescaled GPS track)" if fmt == 'gpx' else ""
            changes.append(f"distance: {old_m/1000:.2f} km -> {new_km:.2f} km ({n} fields){note}")

    pool_length_m = edits.get('pool_length_m', '').strip()
    if pool_length_m:
        new_pool = float(pool_length_m)
        old_pool = summary.get('pool_length_m')
        if old_pool and abs(new_pool - old_pool) >= 0.005:
            n = engine.apply_pool_length(working, new_pool)
            changes.append(f"pool length: {old_pool:g} m -> {new_pool:g} m ({n} fields)")

    elevation_m = edits.get('elevation_m', '').strip()
    if elevation_m:
        delta_m = float(elevation_m)
        if abs(delta_m) > 0.001:
            n = engine.apply_altitude_shift(working, delta_m)
            changes.append(f"elevation: shifted {delta_m:+.1f} m ({n} fields)")

    heart_rate = edits.get('heart_rate', '').strip()
    if heart_rate:
        target_hr = float(heart_rate)
        profile = engine.extract_profile(ctx)
        hrs = [h for h in profile['heart_rate'] if h is not None]
        current_avg = sum(hrs) / len(hrs) if hrs else None
        if current_avg and abs(target_hr - current_avg) > 0.5:
            ratio = target_hr / current_avg
            n = engine.apply_heart_rate_scale(working, ratio)
            changes.append(f"heart rate: avg {current_avg:.0f} -> {target_hr:.0f} bpm ({n} fields)")

    duration = edits.get('duration', '').strip()
    if duration:
        target_dur = _parse_duration(duration)
        old_dur = summary['duration_s']
        if old_dur and old_dur > 0 and abs(target_dur - old_dur) > 0.5:
            ratio = target_dur / old_dur
            n = engine.apply_duration_scale(working, ratio, summary['start_raw'])
            changes.append(
                f"duration: {_format_duration(old_dur)} -> {_format_duration(target_dur)} ({n} fields)"
            )

    cadence = edits.get('cadence', '').strip()
    if cadence:
        target_cad = float(cadence)
        profile = engine.extract_profile(ctx)
        cads = [c for c in profile['cadence'] if c is not None]
        current_avg = sum(cads) / len(cads) if cads else None
        if current_avg and abs(target_cad - current_avg) > 0.5:
            ratio = target_cad / current_avg
            n = engine.apply_cadence_scale(working, ratio)
            changes.append(f"cadence: avg {current_avg:.0f} -> {target_cad:.0f} ({n} fields)")

    power = edits.get('power', '').strip()
    if power:
        target_pwr = float(power)
        profile = engine.extract_profile(ctx)
        pwrs = [p for p in profile['power'] if p is not None]
        current_avg = sum(pwrs) / len(pwrs) if pwrs else None
        if current_avg and abs(target_pwr - current_avg) > 0.5:
            ratio = target_pwr / current_avg
            n = engine.apply_power_scale(working, ratio)
            changes.append(f"power: avg {current_avg:.0f} -> {target_pwr:.0f} W ({n} fields)")

    calories = edits.get('calories', '').strip()
    if calories:
        target_cal = float(calories)
        current_cal = summary['calories']
        if current_cal and current_cal > 0 and abs(target_cal - current_cal) > 0.5:
            ratio = target_cal / current_cal
            n = engine.apply_calories_scale(working, ratio)
            changes.append(f"calories: {current_cal:.0f} -> {target_cal:.0f} kcal ({n} fields)")
    return changes


def apply_edits(handle, edits_json):
    """Applies edits to a copy of a loaded activity.

    edits_json: JSON object with any of the keys below (as strings,
    matching form input values - empty/missing means "no change", exactly
    like the desktop app's behavior):
      distance_km, elevation_m,
      heart_rate, duration (HH:MM:SS/MM:SS/seconds), cadence, power, calories,
      pool_length_m (FIT pool swims; doesn't change the distance by itself)
    For a multisport activity: {legs: [...]}, with one object of those keys
    per leg.
    Either can also have start_shift_s, a number of seconds to move the whole
    activity by (negative = earlier).

    Returns JSON: {ok, working_handle, changes: [...], profile},
    {ok, no_changes:true, profile} if nothing was edited, or
    {ok:false, error}."""
    try:
        fmt, ctx = _get(handle)
        engine = _engine_for(fmt)
        edits = json.loads(edits_json)
        multisport = 'legs' in edits
        working = engine.clone_context(ctx)
        if multisport:
            changes = _apply_multisport_edits(fmt, ctx, working, edits)
        else:
            changes = _apply_field_edits(fmt, engine, ctx, working, edits)

        # Last, because the edits above work from the original start time.
        shift = edits.get('start_shift_s', 0)
        if shift and fmt == 'fit' and fe.has_compressed_timestamps(ctx.data, ctx.records):
            shift = round(shift / 32) * 32
        if shift:
            n = engine.apply_time_shift(working, shift)
            if n:
                changes.append(f"start time: {abs(shift)}s {'earlier' if shift < 0 else 'later'} ({n} fields)")
        def profile_of(c):
            return _build_multisport_profile_json(_find_legs(fmt, c)) if multisport else _build_profile_json(engine, c)

        if not changes:
            # Preview still needs a profile to draw the unedited activity.
            return json.dumps({'ok': True, 'no_changes': True, 'profile': profile_of(ctx)})

        engine.validate(working)

        working_handle = _new_handle(fmt, working)
        profile = profile_of(working)
        return json.dumps({'ok': True, 'working_handle': working_handle, 'changes': changes, 'profile': profile})
    except Exception as e:
        return json.dumps({'ok': False, 'error': str(e)})


_MIME = {'fit': 'application/octet-stream', 'tcx': 'application/xml', 'gpx': 'application/gpx+xml'}


def finalize(working_handle, orig_filename):
    """Serializes the working (edited) activity. Returns JSON:
    {ok, filename, content_b64, mime} or {ok:false, error}."""
    try:
        fmt, ctx = _get(working_handle)
        engine = _engine_for(fmt)
        data = engine.serialize(ctx)
        if isinstance(data, str):
            data = data.encode('utf-8')
        b64 = base64.b64encode(data).decode('ascii')

        base, ext = os.path.splitext(orig_filename)
        out_name = f"{base}_edited{ext}"
        return json.dumps({'ok': True, 'filename': out_name, 'content_b64': b64, 'mime': _MIME.get(fmt, 'application/octet-stream')})
    except Exception as e:
        return json.dumps({'ok': False, 'error': str(e)})


def release(handle):
    """Frees a handle's memory. Best-effort, never raises."""
    _registry.pop(handle, None)
    return json.dumps({'ok': True})
