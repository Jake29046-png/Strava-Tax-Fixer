"""
fit_engine.py
Minimal, dependency-free .FIT file reader/editor.

Supports:
  - Parsing definition/data messages (incl. compressed-timestamp headers)
  - Reading distance fields (record.distance, lap.total_distance, session.total_distance)
  - Proportionally rescaling ALL distance fields to hit a new total distance
  - Shifting ALL timestamp fields (record/lap/session/activity/file_id) by N seconds
  - Recomputing the FIT file CRC-16 so the result is not "corrupted"

This does NOT change the size of the file - only field values are overwritten
in place, so message layout/offsets never move.
"""

import bisect
import struct
import math
import datetime

FIT_EPOCH = datetime.datetime(1989, 12, 31, tzinfo=datetime.timezone.utc)

BASE_TYPES = {
    0x00: ('enum', 1, 'B'),
    0x01: ('sint8', 1, 'b'),
    0x02: ('uint8', 1, 'B'),
    0x83: ('sint16', 2, 'h'),
    0x84: ('uint16', 2, 'H'),
    0x85: ('sint32', 4, 'i'),
    0x86: ('uint32', 4, 'I'),
    0x07: ('string', 1, None),
    0x88: ('float32', 4, 'f'),
    0x89: ('float64', 8, 'd'),
    0x0A: ('uint8z', 1, 'B'),
    0x8B: ('uint16z', 2, 'H'),
    0x8C: ('uint32z', 4, 'I'),
    0x0D: ('byte', 1, None),
    0x8E: ('sint64', 8, 'q'),
    0x8F: ('uint64', 8, 'Q'),
    0x90: ('uint64z', 8, 'Q'),
}

GLOBAL_MSG_NAMES = {0: 'file_id', 18: 'session', 19: 'lap', 20: 'record', 21: 'event', 34: 'activity'}

CRC_TABLE = [
    0x0000, 0xCC01, 0xD801, 0x1400, 0xF001, 0x3C00, 0x2800, 0xE401,
    0xA001, 0x6C00, 0x7800, 0xB401, 0x5000, 0x9C01, 0x8801, 0x4400,
]


class FitParseError(Exception):
    pass


def fit_crc(data):
    crc = 0
    for b in data:
        tmp = CRC_TABLE[crc & 0xF]
        crc = (crc >> 4) & 0x0FFF
        crc = crc ^ tmp ^ CRC_TABLE[b & 0xF]
        tmp = CRC_TABLE[crc & 0xF]
        crc = (crc >> 4) & 0x0FFF
        crc = crc ^ tmp ^ CRC_TABLE[(b >> 4) & 0xF]
    return crc & 0xFFFF


def parse(data):
    """data: bytes-like. Returns (records, header_size, data_size)."""
    if len(data) < 14 or data[8:12] != b'.FIT':
        raise FitParseError("Not a valid .FIT file (missing '.FIT' signature).")

    header_size = data[0]
    data_size = struct.unpack_from('<I', data, 4)[0]

    if header_size + data_size + 2 > len(data):
        raise FitParseError("File appears truncated or has an inconsistent header.")

    pos = header_size
    end_of_data = header_size + data_size
    local_defs = {}
    records = []

    while pos < end_of_data:
        header_byte = data[pos]
        rec_start = pos
        pos += 1

        compressed_ts = bool(header_byte & 0x80)
        if compressed_ts:
            local_type = (header_byte >> 5) & 0x03
            is_def = False
        else:
            is_def = bool(header_byte & 0x40)
            dev_flag = bool(header_byte & 0x20)
            local_type = header_byte & 0x0F

        if is_def:
            pos += 1  # reserved
            arch = data[pos]; pos += 1
            endian = '<' if arch == 0 else '>'
            global_num = struct.unpack_from(endian + 'H', data, pos)[0]; pos += 2
            num_fields = data[pos]; pos += 1
            fields = []
            for _ in range(num_fields):
                fnum, fsize, ftype = data[pos], data[pos + 1], data[pos + 2]
                pos += 3
                fields.append((fnum, fsize, ftype))
            dev_fields = []
            if dev_flag:
                num_dev = data[pos]; pos += 1
                for _ in range(num_dev):
                    fnum, fsize, dindex = data[pos], data[pos + 1], data[pos + 2]
                    pos += 3
                    dev_fields.append((fnum, fsize, dindex))
            local_defs[local_type] = {
                'global_num': global_num, 'fields': fields,
                'dev_fields': dev_fields, 'endian': endian,
            }
        else:
            d = local_defs.get(local_type)
            if d is None:
                raise FitParseError(f"Corrupt file: no definition for local type {local_type} at offset {rec_start}.")
            field_offsets = []
            for (fnum, fsize, ftype) in d['fields']:
                field_offsets.append((fnum, pos, fsize, ftype))
                pos += fsize
            for (fnum, fsize, dindex) in d['dev_fields']:
                pos += fsize  # skip developer fields, not needed here
            records.append({
                'offset': rec_start, 'global_num': d['global_num'],
                'field_offsets': field_offsets, 'endian': d['endian'],
            })

    return records, header_size, data_size


def decode_field(data, offset, size, base_type, endian):
    info = BASE_TYPES.get(base_type)
    if info and info[2] and info[1] == size:
        return struct.unpack_from(endian + info[2], data, offset)[0]
    return None


def get_summary(data, records):
    """Returns a dict describing the activity: distance, start time, tz offset, counts."""
    summary = {
        'total_distance_m': None, 'start_raw': None, 'tz_offset_s': 0,
        'num_records': 0, 'num_laps': 0, 'sport': None, 'duration_s': None, 'calories': None,
        'pool_length_m': None, 'pool_in_yards': False,
    }
    sessions = [r for r in records if r['global_num'] == 18]
    laps = [r for r in records if r['global_num'] == 19]
    recs = [r for r in records if r['global_num'] == 20]
    acts = [r for r in records if r['global_num'] == 34]

    summary['num_laps'] = len(laps)
    summary['num_records'] = len(recs)

    if sessions:
        s = sessions[0]
        for (fnum, foff, fsize, ftype) in s['field_offsets']:
            if fnum == 9:
                summary['total_distance_m'] = decode_field(data, foff, fsize, ftype, s['endian']) / 100.0
            if fnum == 2:
                summary['start_raw'] = decode_field(data, foff, fsize, ftype, s['endian'])
            if fnum == 7:
                summary['duration_s'] = decode_field(data, foff, fsize, ftype, s['endian']) / 1000.0
            if fnum == 11 and fsize == 2:
                summary['calories'] = decode_field(data, foff, fsize, ftype, s['endian'])
            if fnum == 44 and ftype == 0x84 and fsize == 2:
                pool = decode_field(data, foff, fsize, ftype, s['endian'])
                if pool not in (0, 0xFFFF):
                    summary['pool_length_m'] = pool / 100.0  # always metres...
            if fnum == 46 and fsize == 1:
                summary['pool_in_yards'] = data[foff] == 1  # ...but may be shown in yards

    if acts:
        a = acts[0]
        ts_val, local_val = None, None
        for (fnum, foff, fsize, ftype) in a['field_offsets']:
            if fnum == 253:
                ts_val = decode_field(data, foff, fsize, ftype, a['endian'])
            if fnum == 5:
                local_val = decode_field(data, foff, fsize, ftype, a['endian'])
        if ts_val is not None and local_val is not None:
            summary['tz_offset_s'] = local_val - ts_val

    if summary['start_raw'] is None and recs:
        r0 = recs[0]
        for (fnum, foff, fsize, ftype) in r0['field_offsets']:
            if fnum == 253:
                summary['start_raw'] = decode_field(data, foff, fsize, ftype, r0['endian'])

    return summary


def raw_to_local_dt(raw, tz_offset_s):
    return FIT_EPOCH + datetime.timedelta(seconds=raw + tz_offset_s)


def local_dt_to_raw(dt_naive_local, tz_offset_s):
    """dt_naive_local: a naive datetime representing the wall-clock time to set."""
    dt_utc_form = dt_naive_local.replace(tzinfo=datetime.timezone.utc)
    total_local_epoch = (dt_utc_form - FIT_EPOCH).total_seconds()
    return int(round(total_local_epoch - tz_offset_s))


# Which fields hold what, as {message number: field numbers}. Messages: 0 file_id,
# 18 session, 19 lap, 20 record, 34 activity, 101 length (one pool length),
# 162 timestamp_correlation, 312 split and 313 split_summary (Garmin's run splits).
DISTANCE_FIELDS = {18: (9,), 19: (9,), 20: (5,), 312: (3,), 313: (5, 60)}
TIMER_FIELDS = {18: (7, 8, 59, 78), 19: (7, 8, 52, 70), 101: (3, 4),
                312: (1, 2, 78, 110), 313: (4, 65, 77, 101)}
SPEED_FIELDS = {18: (14, 15, 124, 125, 211), 19: (13, 14, 110, 111, 161), 20: (6, 73),
                101: (6,), 312: (4, 25, 93), 313: (6, 7, 71)}
# UTC times, besides the timestamp (253) that any message can have.
TIME_FIELDS = {0: (4,), 18: (2,), 19: (2,), 101: (2,), 312: (9, 27), 313: (79,)}
# Times on another clock, such as local time, kept at the same offset from UTC.
OFFSET_TIME_FIELDS = {34: (5,), 162: (1, 3)}


def _get_u32(data, r, fnum):
    """Value of a uint32 field, or None if it's missing or marked invalid."""
    for (num, foff, fsize, ftype) in r['field_offsets']:
        if num == fnum and ftype == 0x86 and fsize == 4:
            v = struct.unpack_from(r['endian'] + 'I', data, foff)[0]
            return None if v == 0xFFFFFFFF else v
    return None


def _set_u32(data, r, fnum, value):
    for (num, foff, fsize, ftype) in r['field_offsets']:
        if num == fnum and ftype == 0x86 and fsize == 4:
            struct.pack_into(r['endian'] + 'I', data, foff, max(0, min(int(round(value)), 0xFFFFFFFE)))
            return 1
    return 0


def _scale_fields(data, records, fields, ratio):
    """Multiplies every uint16/uint32 field listed in `fields` by `ratio`, in
    place, leaving zero and invalid values alone. Returns count changed."""
    changed = 0
    for r in records:
        fnums = fields.get(r['global_num'], ())
        for (fnum, foff, fsize, ftype) in r['field_offsets']:
            if fnum not in fnums:
                continue
            if ftype == 0x84 and fsize == 2:
                fmt, invalid = r['endian'] + 'H', 0xFFFF
            elif ftype == 0x86 and fsize == 4:
                fmt, invalid = r['endian'] + 'I', 0xFFFFFFFF
            else:
                continue
            current = struct.unpack_from(fmt, data, foff)[0]
            if current in (0, invalid):
                continue
            struct.pack_into(fmt, data, foff, max(0, min(int(round(current * ratio)), invalid - 1)))
            changed += 1
    return changed


def _map_times(data, records, fn):
    """Replaces every UTC time t in the file with fn(t). Returns count changed."""
    changed = 0
    for r in records:
        gnum = r['global_num']
        utc = _get_u32(data, r, 253)
        if utc is not None:
            for fnum in OFFSET_TIME_FIELDS.get(gnum, ()):
                other = _get_u32(data, r, fnum)
                if other:
                    changed += _set_u32(data, r, fnum, fn(utc) + (other - utc))
        for fnum in (253,) + TIME_FIELDS.get(gnum, ()):
            t = _get_u32(data, r, fnum)
            if t:
                changed += _set_u32(data, r, fnum, fn(t))
    return changed


def apply_distance_scale(data, records, ratio):
    """Multiply every distance field (points, laps, session, splits) by `ratio`,
    in place, and every speed too, since the time taken doesn't change.
    Returns number of fields changed."""
    return (_scale_fields(data, records, DISTANCE_FIELDS, ratio)
            + _scale_fields(data, records, SPEED_FIELDS, ratio))


def has_compressed_timestamps(data, records):
    """Some devices store a record's time as just the low 5 bits of its
    timestamp. Such files can only be shifted by a multiple of 32 seconds."""
    return any(data[r['offset']] & 0x80 for r in records)


def apply_time_shift(data, records, shift_seconds):
    """Shift every time in the file by shift_seconds, in place. Returns count changed."""
    return _map_times(data, records, lambda t: t + shift_seconds)


def apply_altitude_shift(data, records, delta_m):
    """Shift every altitude/enhanced_altitude record value by delta_m metres, in place.
    A constant shift never changes total ascent/descent (those come from differences
    between consecutive points), so no other fields need touching. Returns count changed."""
    changed = 0
    raw_delta = int(round(delta_m * 5))  # scale = 5 for both altitude(2) and enhanced_altitude(78)
    for r in records:
        if r['global_num'] != 20:
            continue
        endian = r['endian']
        for (fnum, foff, fsize, ftype) in r['field_offsets']:
            if fnum not in (2, 78):
                continue
            if fnum == 2 and (ftype != 0x84 or fsize != 2):
                continue
            if fnum == 78 and (ftype != 0x86 or fsize != 4):
                continue
            fmt = endian + ('H' if fnum == 2 else 'I')
            current = struct.unpack_from(fmt, data, foff)[0]
            invalid = 0xFFFF if fnum == 2 else 0xFFFFFFFF
            if current == invalid:
                continue
            new_val = current + raw_delta
            maxval = 0xFFFE if fnum == 2 else 0xFFFFFFFE
            new_val = max(0, min(new_val, maxval))
            struct.pack_into(fmt, data, foff, new_val)
            changed += 1
    return changed


def apply_heart_rate_scale(data, records, ratio):
    """Scale every record's heart_rate field by `ratio`, then recompute avg/max
    heart_rate on the session and on every lap from the actual scaled record
    values (grouped by each lap's timestamp window). Returns count of record
    fields changed."""
    changed = 0
    for r in records:
        if r['global_num'] != 20:
            continue
        endian = r['endian']
        for (fnum, foff, fsize, ftype) in r['field_offsets']:
            if fnum != 3 or ftype != 0x02 or fsize != 1:
                continue
            current = struct.unpack_from('B', data, foff)[0]
            if current in (0, 0xFF):
                continue
            new_val = int(round(current * ratio))
            new_val = max(1, min(new_val, 254))
            struct.pack_into('B', data, foff, new_val)
            changed += 1

    _recompute_hr_aggregates(data, records)
    return changed


def _record_hr_and_ts(data, r):
    endian = r['endian']
    hr, ts = None, None
    for (fnum, foff, fsize, ftype) in r['field_offsets']:
        if fnum == 3 and ftype == 0x02 and fsize == 1:
            v = struct.unpack_from('B', data, foff)[0]
            if v != 0xFF:
                hr = v
        if fnum == 253 and ftype == 0x86 and fsize == 4:
            ts = struct.unpack_from(endian + 'I', data, foff)[0]
    return hr, ts


def _recompute_hr_aggregates(data, records):
    recs = [r for r in records if r['global_num'] == 20]
    laps = [r for r in records if r['global_num'] == 19]

    rec_hr_ts = [_record_hr_and_ts(data, r) for r in recs]
    rec_hr_ts = [(hr, ts) for (hr, ts) in rec_hr_ts if hr is not None and ts is not None]

    if not rec_hr_ts:
        return

    def write_avg_max(r, avg_fnum, max_fnum, hrs):
        if not hrs:
            return
        avg_v = int(round(sum(hrs) / len(hrs)))
        max_v = max(hrs)
        for (fnum, foff, fsize, ftype) in r['field_offsets']:
            if ftype != 0x02 or fsize != 1:
                continue
            if fnum == avg_fnum:
                struct.pack_into('B', data, foff, min(254, max(1, avg_v)))
            elif fnum == max_fnum:
                struct.pack_into('B', data, foff, min(254, max(1, max_v)))

    # session: avg_heart_rate=16, max_heart_rate=17
    sessions = [r for r in records if r['global_num'] == 18]
    if sessions:
        all_hrs = [hr for (hr, ts) in rec_hr_ts]
        write_avg_max(sessions[0], 16, 17, all_hrs)

    # laps: avg_heart_rate=15, max_heart_rate=16, grouped by [start_time, start_time+elapsed]
    for lap in laps:
        endian = lap['endian']
        start_time, elapsed = None, None
        for (fnum, foff, fsize, ftype) in lap['field_offsets']:
            if fnum == 2 and ftype == 0x86 and fsize == 4:
                start_time = struct.unpack_from(endian + 'I', data, foff)[0]
            if fnum == 7 and ftype == 0x86 and fsize == 4:
                elapsed = struct.unpack_from(endian + 'I', data, foff)[0] / 1000.0
        if start_time is None or elapsed is None:
            continue
        end_time = start_time + elapsed + 1
        lap_hrs = [hr for (hr, ts) in rec_hr_ts if start_time <= ts <= end_time]
        write_avg_max(lap, 15, 16, lap_hrs)


def apply_pool_length(data, records, new_length_m):
    """Sets a pool swim's pool length. The distance, and the speeds with it, is
    a separate edit (apply_distance_scale). Returns count changed."""
    raw = int(round(new_length_m * 100))
    if not 0 < raw < 0xFFFF:
        raise ValueError("Pool length must be between 0 and 655 m.")
    changed = 0
    for r in records:
        if r['global_num'] != 18:
            continue
        for (fnum, foff, fsize, ftype) in r['field_offsets']:
            if fnum != 44 or ftype != 0x84 or fsize != 2:
                continue
            old = struct.unpack_from(r['endian'] + 'H', data, foff)[0]
            if old in (0, 0xFFFF):
                continue
            struct.pack_into(r['endian'] + 'H', data, foff, raw)
            changed += 1
    return changed


def lonlat_to_webmercator(lon, lat):
    """Converts WGS84 lon/lat (degrees) to Web Mercator x/y (metres, EPSG:3857) -
    the projection OpenStreetMap/most web map tiles use. Pure math, no dependencies."""
    x = lon * 20037508.34 / 180.0
    y = math.log(math.tan((90.0 + lat) * math.pi / 360.0)) / (math.pi / 180.0)
    y = y * 20037508.34 / 180.0
    return x, y


def extract_route_and_profile(data, records):
    """Returns dict of parallel lists for plotting: distance_m, altitude_m, heart_rate,
    cadence, power, lat_deg, lon_deg - one entry per GPS-valid record (skips records
    missing a distance field)."""
    out = {'distance_m': [], 'altitude_m': [], 'heart_rate': [], 'lat_deg': [], 'lon_deg': [],
           'cadence': [], 'power': []}
    recs = [r for r in records if r['global_num'] == 20]
    for r in recs:
        endian = r['endian']
        vals = {}
        for (fnum, foff, fsize, ftype) in r['field_offsets']:
            if fnum == 5 and ftype == 0x86 and fsize == 4:
                vals['distance_m'] = struct.unpack_from(endian + 'I', data, foff)[0] / 100.0
            elif fnum == 78 and ftype == 0x86 and fsize == 4:
                v = struct.unpack_from(endian + 'I', data, foff)[0]
                if v != 0xFFFFFFFF:
                    vals['altitude_m'] = v / 5.0 - 500.0
            elif fnum == 2 and ftype == 0x84 and fsize == 2 and 'altitude_m' not in vals:
                v = struct.unpack_from(endian + 'H', data, foff)[0]
                if v != 0xFFFF:
                    vals['altitude_m'] = v / 5.0 - 500.0
            elif fnum == 3 and ftype == 0x02 and fsize == 1:
                v = struct.unpack_from('B', data, foff)[0]
                if v != 0xFF:
                    vals['heart_rate'] = v
            elif fnum == 4 and ftype == 0x02 and fsize == 1:
                v = struct.unpack_from('B', data, foff)[0]
                if v != 0xFF:
                    vals['cadence'] = v
            elif fnum == 7 and ftype == 0x84 and fsize == 2:
                v = struct.unpack_from(endian + 'H', data, foff)[0]
                if v != 0xFFFF:
                    vals['power'] = v
            elif fnum == 0 and ftype == 0x85 and fsize == 4:
                v = struct.unpack_from(endian + 'i', data, foff)[0]
                if v != 0x7FFFFFFF:
                    vals['lat_deg'] = v * (180.0 / 2**31)
            elif fnum == 1 and ftype == 0x85 and fsize == 4:
                v = struct.unpack_from(endian + 'i', data, foff)[0]
                if v != 0x7FFFFFFF:
                    vals['lon_deg'] = v * (180.0 / 2**31)
        if 'distance_m' in vals:
            for key in out:
                out[key].append(vals.get(key))
    return out


def apply_cadence_scale(data, records, ratio):
    """Scale every record's cadence field by `ratio`, then recompute avg/max
    cadence on the session and on every lap from the actual scaled record
    values (grouped by each lap's timestamp window), same approach as
    apply_heart_rate_scale. Returns count of record fields changed."""
    changed = 0
    for r in records:
        if r['global_num'] != 20:
            continue
        endian = r['endian']
        for (fnum, foff, fsize, ftype) in r['field_offsets']:
            if fnum != 4 or ftype != 0x02 or fsize != 1:
                continue
            current = struct.unpack_from('B', data, foff)[0]
            if current in (0, 0xFF):
                continue
            new_val = int(round(current * ratio))
            new_val = max(1, min(new_val, 254))
            struct.pack_into('B', data, foff, new_val)
            changed += 1

    _recompute_uint8_aggregates(data, records, record_fnum=4,
                                 session_avg=18, session_max=19, lap_avg=17, lap_max=18)
    return changed


def apply_power_scale(data, records, ratio):
    """Scale every record's power field by `ratio`, then recompute avg/max
    power on the session and on every lap the same way as heart rate/cadence.
    Power is uint16 (watts), unlike HR/cadence which are uint8."""
    changed = 0
    for r in records:
        if r['global_num'] != 20:
            continue
        endian = r['endian']
        for (fnum, foff, fsize, ftype) in r['field_offsets']:
            if fnum != 7 or ftype != 0x84 or fsize != 2:
                continue
            current = struct.unpack_from(endian + 'H', data, foff)[0]
            if current == 0xFFFF:
                continue
            new_val = int(round(current * ratio))
            new_val = max(0, min(new_val, 0xFFFE))
            struct.pack_into(endian + 'H', data, foff, new_val)
            changed += 1

    _recompute_uint16_aggregates(data, records, record_fnum=7,
                                  session_avg=20, session_max=21, lap_avg=19, lap_max=20)
    return changed


def _record_field_and_ts(data, r, record_fnum, base_type, size):
    endian = r['endian']
    val, ts = None, None
    fmt = 'B' if base_type == 0x02 else (endian + 'H')
    for (fnum, foff, fsize, ftype) in r['field_offsets']:
        if fnum == record_fnum and ftype == base_type and fsize == size:
            v = struct.unpack_from(fmt, data, foff)[0]
            invalid = 0xFF if base_type == 0x02 else 0xFFFF
            if v != invalid:
                val = v
        if fnum == 253 and ftype == 0x86 and fsize == 4:
            ts = struct.unpack_from(endian + 'I', data, foff)[0]
    return val, ts


def _write_avg_max(data, r, avg_fnum, max_fnum, base_type, values):
    if not values:
        return
    avg_v = int(round(sum(values) / len(values)))
    max_v = max(values)
    lo, hi = (1, 254) if base_type == 0x02 else (0, 0xFFFE)
    endian = r['endian']
    for (fnum, foff, fsize, ftype) in r['field_offsets']:
        if ftype != base_type:
            continue
        this_fmt = 'B' if base_type == 0x02 else (endian + 'H')
        if fnum == avg_fnum:
            struct.pack_into(this_fmt, data, foff, min(hi, max(lo, avg_v)))
        elif fnum == max_fnum:
            struct.pack_into(this_fmt, data, foff, min(hi, max(lo, max_v)))


def _recompute_aggregates(data, records, record_fnum, base_type, size,
                           session_avg, session_max, lap_avg, lap_max):
    recs = [r for r in records if r['global_num'] == 20]
    laps = [r for r in records if r['global_num'] == 19]

    rec_val_ts = [_record_field_and_ts(data, r, record_fnum, base_type, size) for r in recs]
    rec_val_ts = [(v, ts) for (v, ts) in rec_val_ts if v is not None and ts is not None]
    if not rec_val_ts:
        return

    sessions = [r for r in records if r['global_num'] == 18]
    if sessions:
        all_vals = [v for (v, ts) in rec_val_ts]
        _write_avg_max(data, sessions[0], session_avg, session_max, base_type, all_vals)

    for lap in laps:
        endian = lap['endian']
        start_time, elapsed = None, None
        for (fnum, foff, fsize, ftype) in lap['field_offsets']:
            if fnum == 2 and ftype == 0x86 and fsize == 4:
                start_time = struct.unpack_from(endian + 'I', data, foff)[0]
            if fnum == 7 and ftype == 0x86 and fsize == 4:
                elapsed = struct.unpack_from(endian + 'I', data, foff)[0] / 1000.0
        if start_time is None or elapsed is None:
            continue
        end_time = start_time + elapsed + 1
        lap_vals = [v for (v, ts) in rec_val_ts if start_time <= ts <= end_time]
        _write_avg_max(data, lap, lap_avg, lap_max, base_type, lap_vals)


def _recompute_uint8_aggregates(data, records, record_fnum, session_avg, session_max, lap_avg, lap_max):
    _recompute_aggregates(data, records, record_fnum, 0x02, 1, session_avg, session_max, lap_avg, lap_max)


def _recompute_uint16_aggregates(data, records, record_fnum, session_avg, session_max, lap_avg, lap_max):
    _recompute_aggregates(data, records, record_fnum, 0x84, 2, session_avg, session_max, lap_avg, lap_max)


def apply_calories_scale(data, records, ratio):
    """Scales every lap's total_calories, then sets the session total to the
    exact sum of the (rounded) scaled lap values - matching the real
    relationship in device-written files (session total == sum of laps)
    more precisely than independently scaling the session field too."""
    changed = 0
    lap_total = 0
    laps = [r for r in records if r['global_num'] == 19]
    for lap in laps:
        endian = lap['endian']
        for (fnum, foff, fsize, ftype) in lap['field_offsets']:
            if fnum == 11 and ftype == 0x84 and fsize == 2:
                current = struct.unpack_from(endian + 'H', data, foff)[0]
                if current == 0xFFFF:
                    continue
                new_val = max(0, min(0xFFFE, int(round(current * ratio))))
                struct.pack_into(endian + 'H', data, foff, new_val)
                lap_total += new_val
                changed += 1

    sessions = [r for r in records if r['global_num'] == 18]
    if sessions and changed:
        s = sessions[0]
        endian = s['endian']
        for (fnum, foff, fsize, ftype) in s['field_offsets']:
            if fnum == 11 and ftype == 0x84 and fsize == 2:
                struct.pack_into(endian + 'H', data, foff, min(0xFFFE, lap_total))
                changed += 1
    return changed


def _scale_timers(data, records, part, ratio):
    """Scales the elapsed/timer totals and speeds of `part` (all of `records`,
    or one leg of them) for a duration change, and updates the activity's
    overall timer to match. Returns count changed."""
    timers = [_get_u32(data, r, 8) or 0 for r in part if r['global_num'] == 18]
    changed = _scale_fields(data, part, TIMER_FIELDS, ratio)
    for r in records:
        total = _get_u32(data, r, 0) if r['global_num'] == 34 else None
        if total:  # activity.total_timer_time
            changed += _set_u32(data, r, 0, total + sum(timers) * (ratio - 1))
    if ratio > 0:
        changed += _scale_fields(data, part, SPEED_FIELDS, 1.0 / ratio)
    return changed


def apply_duration_scale(data, records, ratio, start_raw):
    """Stretches or compresses the whole activity's timing by `ratio`,
    anchored at `start_raw` (the activity's own start instant never moves).
    Every time's distance from the start is scaled by the same ratio, so laps,
    splits and the GPS timeline stay consistent, and speeds are scaled by
    1/ratio, since distance is unchanged but time isn't. Returns count of
    fields changed."""
    changed = _map_times(data, records, lambda t: start_raw + int(round((t - start_raw) * ratio)))
    return changed + _scale_timers(data, records, records, ratio)


# ------------------------------------------------------------- multisport
# A multisport file (e.g. a triathlon) has one session message per leg,
# transitions included. A "leg" here is the list of that leg's own session,
# lap, record, length and split messages, so the apply_* functions above can be
# pointed at a single leg by passing it as `records`. Distance and duration
# need the versions below, because changing one leg affects the later ones.

SPORT_NAMES = {0: 'other', 1: 'run', 2: 'ride', 3: 'transition', 5: 'swim', 11: 'walk', 17: 'hike'}
_MULTISPORT = 18


def _sport_num(data, session):
    for (num, foff, fsize, ftype) in session['field_offsets']:
        if num == 5 and fsize == 1:
            return data[foff]
    return None


def _leg_session(leg):
    return next(r for r in leg if r['global_num'] == 18)


def leg_sport(data, leg):
    return SPORT_NAMES.get(_sport_num(data, _leg_session(leg)), 'other')


def find_legs(data, records):
    """Splits the file into legs, in time order. Returns [] unless the file
    has more than one session."""
    sessions = [r for r in records if r['global_num'] == 18]
    if len(sessions) < 2:
        return []
    starts = [_get_u32(data, s, 2) for s in sessions]
    if (None in starts or len(set(starts)) != len(starts)
            or any(_sport_num(data, s) == _MULTISPORT for s in sessions)):
        raise FitParseError("This multisport file's legs overlap or have no start time, which isn't supported.")

    sessions = [s for _, s in sorted(zip(starts, sessions), key=lambda p: p[0])]
    starts.sort()
    legs = [[s] for s in sessions]

    def leg_at(t):
        return max(0, bisect.bisect_right(starts, t) - 1)

    for r in records:
        if r['global_num'] in (19, 101, 312, 313):  # everything else that belongs to a leg
            t = _get_u32(data, r, TIME_FIELDS[r['global_num']][0])
            if t is not None:
                legs[leg_at(t)].append(r)

    recs = [r for r in records if r['global_num'] == 20]
    t = starts[0]
    for n, r in enumerate(recs):
        ts = _get_u32(data, r, 253)
        t = t if ts is None else ts
        i = leg_at(t)
        if i > 0 and t == starts[i] and n + 1 < len(recs):
            # Legs can share their boundary second. If distance drops right
            # after this record, it's the last one of the previous leg.
            here, following = _get_u32(data, r, 5), _get_u32(data, recs[n + 1], 5)
            if here is not None and following is not None and following < here:
                i -= 1
        legs[i].append(r)
    return legs


def _leg_last_distance(data, leg):
    dists = [_get_u32(data, r, 5) for r in leg if r['global_num'] == 20]
    return max((d for d in dists if d is not None), default=None)


def _leg_distance_base(data, legs, i):
    """Record distance at which leg i begins. Devices either restart distance
    at 0 for each leg or keep one running total across the whole activity."""
    last = _leg_last_distance(data, legs[i])
    earlier = [_leg_last_distance(data, leg) for leg in legs[:i]]
    prev = max((d for d in earlier[-1:] if d is not None), default=None)
    if prev is None:
        prev = max((d for d in earlier if d is not None), default=0)
    if last is None or last < prev:
        return 0
    total = _get_u32(data, _leg_session(legs[i]), 9) or 0
    return prev if abs(last - (prev + total)) < abs(last - total) else 0


def get_leg_summary(data, records, legs, i):
    leg = legs[i]
    summary = get_summary(data, leg + [r for r in records if r['global_num'] == 34])
    session = _leg_session(leg)
    if _get_u32(data, session, 9) is None:
        summary['total_distance_m'] = None
    if _get_u32(data, session, 7) is None:
        summary['duration_s'] = None
    if summary['calories'] == 0xFFFF:
        summary['calories'] = None
    return summary


def extract_leg_profile(data, legs, i):
    """Same as extract_route_and_profile, with distance measured from the
    start of the leg."""
    base = _leg_distance_base(data, legs, i)
    valid = [r for r in legs[i] if r['global_num'] == 20 and _get_u32(data, r, 5) is not None]
    out = extract_route_and_profile(data, valid)
    out['distance_m'] = [d - base / 100.0 for d in out['distance_m']]
    return out


def apply_leg_distance_scale(data, legs, i, ratio):
    bases = [_leg_distance_base(data, legs, j) for j in range(len(legs))]
    base = bases[i]
    delta = ((_leg_last_distance(data, legs[i]) or base) - base) * (ratio - 1)
    changed = 0
    for r in legs[i]:
        if r['global_num'] == 20:
            d = _get_u32(data, r, 5)
            if d is not None and d > base:
                changed += _set_u32(data, r, 5, base + (d - base) * ratio)
    totals = [r for r in legs[i] if r['global_num'] != 20]
    changed += _scale_fields(data, totals, DISTANCE_FIELDS, ratio)
    changed += _scale_fields(data, legs[i], SPEED_FIELDS, ratio)
    # With a running total, every later leg moves along by the same amount.
    for j in range(i + 1, len(legs)):
        if bases[j] == 0:
            continue
        for r in legs[j]:
            d = _get_u32(data, r, 5) if r['global_num'] == 20 else None
            if d is not None:
                changed += _set_u32(data, r, 5, d + delta)
    return changed


def apply_leg_duration_scale(data, records, legs, i, ratio):
    """Stretches or compresses one leg from its own start. Everything after
    the leg moves earlier or later to match, so legs never overlap."""
    if has_compressed_timestamps(data, records):
        raise FitParseError("This file uses compressed timestamps, so a leg's duration can't be changed.")
    session = _leg_session(legs[i])
    start = _get_u32(data, session, 2)
    end = start + (_get_u32(data, session, 7) or 0) / 1000.0
    if i + 1 < len(legs):
        end = min(end, _get_u32(data, _leg_session(legs[i + 1]), 2))
    delta = int(round((end - start) * (ratio - 1)))

    def remap(t):
        if t <= start:
            return t
        if t >= end:
            return t + delta
        return start + int(round((t - start) * ratio))

    changed = _map_times(data, records, remap)

    return changed + _scale_timers(data, records, legs[i], ratio)


def rewrite_crc(data, header_size, data_size):
    """Recompute and write the trailing file CRC. `data` must be a bytearray."""
    body = data[:header_size + data_size]
    new_crc = fit_crc(body)
    struct.pack_into('<H', data, header_size + data_size, new_crc)
    return new_crc


def load_fit_bytes(path):
    with open(path, 'rb') as f:
        return bytearray(f.read())


def save_fit_bytes(path, data):
    with open(path, 'wb') as f:
        f.write(data)
