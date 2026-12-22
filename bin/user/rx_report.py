#!/usr/bin/env python3
# rx_report.py - Reception Monitor page for the weewx-rtldavis reception probe.
#
# Distributed under the terms of the GNU General Public License (GPLv3).
#
# Reads the probe's log (rxprobe.jsonl) and writes ONE self-contained web page:
# status tiles, every frequency against a baseline, a trend, a time/frequency
# map and the recent missed packets with their cause. Python standard library
# only. It only reads the log; it never talks to WeeWX or the receiver.
#
#   rx_report.py                          page for the last 24 hours on standard output
#   rx_report.py --hours 6 --out page.html
#   rx_report.py --set-baseline 12        remember the last 12 hours as "normal"
#   rx_report.py --set-baseline "2026-12-19 17:00" "2026-12-20 08:00"
#
# Options: --file LOG   --baseline FILE   --hours N   --out FILE   --links   --title TEXT
# (--hours 168 is a week, 720 a month; the log must reach back that far)

import base64
import html
import json
import os
import struct
import sys
import time
import zlib

VERSION = "1.6"
DEFAULT_FILE = "/var/lib/weewx/rxprobe.jsonl"
WINDOWS = (1, 6, 24, 72, 168, 720)
WEAK = 18.0          # a frequency averaging below this is weak
VERY_WEAK = 12.0     # ... and below this is close to failing
COLLISION = 12.0     # a missed slot with a burst this strong was another device
COLUMNS = 96         # time steps drawn in the trend and the map

# sequential blue, light -> dark (weak -> strong)
RAMP = ("cce3fd", "b6d5f8", "9dc8f7", "84b9f3", "6aabf1", "519ced", "338ced",
        "257de0", "2370cd", "1b64be", "1757ac", "0f4a96", "0e3d7e")


# ------------------------------------------------------------------ reading
class Acc(object):
    """Running per-frequency sums of a set of log records."""
    __slots__ = ("s", "n", "ns", "nn", "hit", "miss", "records")

    def __init__(self, nchan):
        self.s = [0.0] * nchan
        self.n = [0] * nchan
        self.ns = [0.0] * nchan
        self.nn = [0] * nchan
        self.hit = [0] * nchan
        self.miss = [0] * nchan
        self.records = 0

    def add(self, r):
        self.records += 1
        hit, miss, snr, noise, noise_n = r["hit"], r["miss"], r["snr"], r["noise"], r["noise_n"]
        snr_n = r.get("snr_n")
        low = None if snr_n is not None else r.get("snr_min")
        for c in range(len(self.s)):
            h = hit[c]
            if snr_n is not None:
                a, b = snr[c], snr_n[c]
            elif not h:
                a, b = 0.0, 0
            else:
                a, b = snr[c], h
                if low is not None and low[c] < -5.0:    # probe 1.x: one packet it could not measure
                    a, b = a - low[c], b - 1
            self.s[c] += a
            self.n[c] += b
            self.ns[c] += noise[c]
            self.nn[c] += noise_n[c]
            self.hit[c] += h
            self.miss[c] += miss[c]

    def snr(self):
        return [self.s[c] / self.n[c] if self.n[c] else None for c in range(len(self.s))]

    def noise(self):
        return [self.ns[c] / self.nn[c] if self.nn[c] else None for c in range(len(self.s))]


def _time_of(line):
    try:
        t = json.loads(line).get("t")
        return t if isinstance(t, (int, float)) else None
    except ValueError:
        return None


def _seek_time(f, size, t):
    """Byte offset from which every record at or after time t follows (the log is in time order)."""
    lo, hi = 0, size
    while hi - lo > 65536:
        mid = (lo + hi) // 2
        f.seek(mid)
        f.readline()
        got = None
        while got is None:
            line = f.readline()
            if not line:
                break
            got = _time_of(line)
        if got is None or got >= t:
            hi = mid
        else:
            lo = mid
    return lo


def _records(path, t0):
    """The records of one log file from a little before t0 on, one at a time."""
    try:
        size = os.path.getsize(path)
        f = open(path, "rb")
    except OSError:
        return
    with f:
        start = _seek_time(f, size, t0 - 900)
        f.seek(start)
        if start:
            f.readline()
        for line in f:
            if line.startswith(b'{"type":"spec"') or line.startswith(b'{"type":"learned"'):
                continue                    # big, and not shown on the page
            try:
                yield json.loads(line)
            except ValueError:
                continue


def _first_time(path):
    try:
        with open(path, "rb") as f:
            for _ in range(50):
                line = f.readline()
                if not line:
                    return None
                t = _time_of(line)
                if t is not None:
                    return t
    except OSError:
        pass
    return None


def _last_start(path):
    for p in (path, path + ".1"):
        try:
            with open(p, "rb") as f:
                blob = f.read()
        except OSError:
            continue
        i = blob.rfind(b'{"type":"start"')
        if i >= 0:
            try:
                return json.loads(blob[i:blob.index(b"\n", i)])
            except ValueError:
                return None
    return None


def load(path, t0, t1, ncols=COLUMNS):
    """Read the log once and add everything up: totals, and ncols time steps."""
    data = {"records": 0, "nchan": 51, "total": None, "cols": [None] * ncols, "sys": [],
            "miss": [], "last_start": None, "newest": None, "first": None, "last": None,
            "cells": 0, "busy": 0, "busy_top": 0.0, "ferr2": 0.0,
            "pc_cols": [None] * ncols, "pc_n": 0}
    width = (t1 - t0) / float(ncols)
    first = _first_time(path)
    files = [path] if first is not None and first <= t0 else [path + ".1", path]
    for p in files:
        for r in _records(p, t0):
            t = r.get("t")
            kind = r.get("type")
            if not isinstance(t, (int, float)):
                continue
            if data["newest"] is None or t > data["newest"]:
                data["newest"] = t
            if kind == "start":
                data["last_start"] = r
            if not t0 <= t <= t1:
                continue
            if kind == "agg":
                if data["total"] is None:
                    data["nchan"] = len(r["hit"])
                    data["total"] = Acc(data["nchan"])
                elif len(r["hit"]) != data["nchan"]:
                    continue
                data["records"] += 1
                data["total"].add(r)
                k = min(ncols - 1, max(0, int((t - 1 - t0) / width)))
                if data["cols"][k] is None:
                    data["cols"][k] = Acc(data["nchan"])
                data["cols"][k].add(r)
                if data["first"] is None:
                    data["first"] = t
                data["last"] = t
                scan, spike, hit = r.get("scan"), r["spike"], r["hit"]
                for c in range(data["nchan"]):
                    if (scan[c] if scan else hit[c]):
                        data["cells"] += 1
                        if spike[c] > data["busy_top"]:
                            data["busy_top"] = spike[c]
                        if spike[c] >= 30.0:
                            data["busy"] += 1
                data["ferr2"] += sum(r["ferr2"])
            elif kind == "sys":
                data["sys"].append(r)
                k = min(ncols - 1, max(0, int((t - 1 - t0) / width)))
                col = data["pc_cols"][k]
                if col is None:
                    col = data["pc_cols"][k] = {"cpu": 0.0, "cpu_n": 0, "mem": 0.0, "mem_n": 0,
                                                "lag": 0.0}
                col["lag"] = max(col["lag"], r.get("lag_ms", 0.0))
                pc = r.get("pc")
                if isinstance(pc, dict):
                    data["pc_n"] += 1
                    if "cpu" in pc:
                        col["cpu"] += pc["cpu"]
                        col["cpu_n"] += 1
                    if pc.get("mem_total"):
                        col["mem"] += 100.0 * (1.0 - pc["mem_avail"] / float(pc["mem_total"]))
                        col["mem_n"] += 1
            elif kind == "miss":
                data["miss"].append(r)
    data["miss"].sort(key=lambda r: r["t"])
    if data["last_start"] is None:
        data["last_start"] = _last_start(path)
    if data["newest"] is None:               # nothing in the window: when was the last record?
        for p in (path, path + ".1"):
            try:
                with open(p, "rb") as f:
                    f.seek(max(0, os.path.getsize(p) - 65536))
                    for line in f.read().splitlines()[::-1]:
                        t = _time_of(line)
                        if t is not None:
                            data["newest"] = t
                            break
            except OSError:
                continue
            if data["newest"] is not None:
                break
    return data


# ------------------------------------------------------------------ numbers
def median(values):
    v = sorted(x for x in values if x is not None)
    if not v:
        return None
    m = len(v) // 2
    return v[m] if len(v) % 2 else (v[m - 1] + v[m]) / 2.0


def cause(m):
    """(short cause, detail) of a missed packet."""
    peak = m.get("peak_db")
    if peak is None:
        return "Not analysed", "the probe was busy or had no samples"
    if peak >= COLLISION and m.get("burst"):
        off = m.get("burst_off")
        where = "" if off is None else ", %+.0f kHz from the packet frequency" % (off / 1000.0)
        return "Collision", "another device: a %.0f dB burst%s" % (peak, where)
    if m.get("burst"):
        return "Weak signal", "a burst was there but only %.1f dB over the noise" % peak
    return "No signal", "nothing above the noise in the packet's slot"


def mhz(freqs, c):
    return freqs[c] if freqs else 902.419338 + c * 0.50177


def summarize(data):
    nchan = data["nchan"]
    tot = data["total"] or Acc(nchan)
    snr, noise, hit, miss = tot.snr(), tot.noise(), tot.hit, tot.miss
    have = [x for x in snr if x is not None]
    out = {"snr": snr, "noise": noise, "hit": hit, "miss": miss,
           "packets": sum(hit), "missed": sum(miss)}
    out["pct"] = 100.0 * out["packets"] / (out["packets"] + out["missed"]) \
        if out["packets"] + out["missed"] else None
    out["typical"] = median(have)
    out["weakest"] = min(have) if have else None
    out["weakest_c"] = snr.index(out["weakest"]) if have else None
    out["weak_n"] = sum(1 for x in have if x < WEAK)
    nz = [x for x in noise if x is not None]
    out["noise_floor"] = sum(nz) / len(nz) if nz else None
    kinds = {}
    for m in data["miss"]:
        k = cause(m)[0]
        kinds[k] = kinds.get(k, 0) + 1
    out["kinds"] = kinds
    sy = data["sys"]
    out["lag"] = max((r.get("lag_ms", 0.0) for r in sy), default=None)
    out["jitter"] = max((r.get("jitter_ms", 0.0) for r in sy), default=None)
    out["clip"] = max((r.get("clip_ppm", 0.0) for r in sy), default=None)
    out["errors"] = max((r.get("errors", 0) for r in sy), default=0)
    out["resync"] = sum(r.get("resync", 0) for r in sy)
    cost = [r["cost_pct"] for r in sy if "cost_pct" in r]
    out["cost"] = sum(cost) / len(cost) if cost else None
    out["skipped"] = sum(r.get("skipped", 0) for r in sy)
    out["mode"] = sy[-1].get("mode") if sy else None
    out["disabled"] = bool(sy[-1].get("disabled")) if sy else False
    out["last_error"] = sy[-1].get("last_error", "") if sy else ""
    out["busy"] = 100.0 * data["busy"] / data["cells"] if data["cells"] else None
    out["busy_top"] = data["busy_top"]
    out["ferr_rms"] = (data["ferr2"] / out["packets"]) ** 0.5 if out["packets"] else None
    return out


# ------------------------------------------------------------------ this pc
def _read(path):
    try:
        with open(path) as f:
            return f.read()
    except OSError:
        return None


def _cpu_times():
    line = (_read("/proc/stat") or "").split("\n")[0].split()
    if len(line) < 9 or line[0] != "cpu":
        return None
    v = [float(x) for x in line[1:9]]
    return sum(v), v[3] + v[4]


def pc_now(pid=None, folder="/"):
    """What this computer is doing right now (Linux). Missing readings are left out."""
    out = {}
    a = _cpu_times()
    if a:
        time.sleep(0.25)
        b = _cpu_times()
        if b and b[0] > a[0]:
            out["cpu"] = 100.0 * (1.0 - (b[1] - a[1]) / (b[0] - a[0]))
    try:
        out["load"] = os.getloadavg()
        out["cores"] = os.cpu_count() or 1
    except (OSError, AttributeError):
        pass
    mem = {}
    for line in (_read("/proc/meminfo") or "").splitlines():
        k, _, rest = line.partition(":")
        if k in ("MemTotal", "MemAvailable"):
            mem[k] = float(rest.split()[0]) / 1024.0
    if len(mem) == 2:
        out["mem_total"], out["mem_avail"] = mem["MemTotal"], mem["MemAvailable"]
    try:
        import shutil
        d = shutil.disk_usage(folder)
        out["disk_used"], out["disk_free_gb"] = 100.0 * d.used / d.total, d.free / 1e9
    except OSError:
        pass
    import glob
    temps = []
    for pattern in ("/sys/class/thermal/thermal_zone*/temp", "/sys/class/hwmon/hwmon*/temp*_input"):
        for path in glob.glob(pattern):
            try:
                t = float(_read(path).strip()) / 1000.0
                if 0.0 < t < 150.0:
                    temps.append(t)
            except (AttributeError, ValueError):
                pass
    if temps:
        out["temp"] = max(temps)
    up = (_read("/proc/uptime") or "").split()
    if up:
        out["uptime"] = float(up[0])
    # WeeWX itself, from the process the probe said it runs in
    if pid and "weewx" in (_read("/proc/%d/cmdline" % pid) or ""):
        for line in (_read("/proc/%d/status" % pid) or "").splitlines():
            if line.startswith("VmRSS:"):
                out["wx_rss"] = float(line.split()[1]) / 1024.0
        stat = (_read("/proc/%d/stat" % pid) or "").rpartition(")")[2].split()
        try:
            tick = float(os.sysconf("SC_CLK_TCK"))
            used = (float(stat[11]) + float(stat[12])) / tick
            alive = out["uptime"] - float(stat[19]) / tick
            if alive > 1:
                out["wx_cpu"], out["wx_alive"] = 100.0 * used / alive, alive
        except (IndexError, ValueError, KeyError, OSError):
            pass
    return out


def pc_history(data):
    """Averages and peaks of the PC readings the probe logged in the period."""
    cpu, mem, temp, wx = [], [], [], []
    for r in data["sys"]:
        pc = r.get("pc")
        if not isinstance(pc, dict):
            continue
        if "cpu" in pc:
            cpu.append(pc["cpu"])
        if pc.get("mem_total"):
            mem.append(100.0 * (1.0 - pc["mem_avail"] / float(pc["mem_total"])))
        if "temp" in pc:
            temp.append(pc["temp"])
        if "wx_cpu" in pc:
            wx.append(pc["wx_cpu"])
    avg = lambda v: sum(v) / len(v) if v else None
    return {"cpu": avg(cpu), "cpu_max": max(cpu) if cpu else None, "mem": avg(mem),
            "mem_max": max(mem) if mem else None, "temp_max": max(temp) if temp else None,
            "wx_cpu": avg(wx)}


def ago(seconds):
    d, h = int(seconds // 86400), int(seconds % 86400 // 3600)
    if d:
        return "%d d %d h" % (d, h)
    return "%d h %d min" % (h, int(seconds % 3600 // 60))


# ------------------------------------------------------------------ drawing
def esc(x):
    return html.escape(str(x), quote=True)


def fmt(x, digits=1, unit=""):
    return "--" if x is None else ("%.*f%s" % (digits, x, unit))


def clock(t, long=0):
    """A time for an axis or a label: 0 = 14:05, 1 = Sat 14:05, 2 = Dec 19, 3 = Dec 19 14:05."""
    return time.strftime(("%H:%M", "%a %H:%M", "%b %d", "%b %d %H:%M")[int(long)],
                         time.localtime(t))


def png(rows, palette, missing):
    """A tiny true-colour PNG from rows of values 0..1 (None = no data)."""
    def rgb(v):
        if v is None:
            return missing
        h = palette[min(len(palette) - 1, max(0, int(v * len(palette))))]
        return bytes((int(h[0:2], 16), int(h[2:4], 16), int(h[4:6], 16)))
    raw = b"".join(b"\x00" + b"".join(rgb(v) for v in row) for row in rows)

    def chunk(tag, body):
        return struct.pack(">I", len(body)) + tag + body + struct.pack(
            ">I", zlib.crc32(tag + body) & 0xFFFFFFFF)
    head = struct.pack(">IIBBBBB", len(rows[0]), len(rows), 8, 2, 0, 0, 0)
    data = b"\x89PNG\r\n\x1a\n" + chunk(b"IHDR", head) + chunk(
        b"IDAT", zlib.compress(raw, 9)) + chunk(b"IEND", b"")
    return "data:image/png;base64," + base64.b64encode(data).decode()


def buckets(data, t0, t1):
    """The time steps of the trend and the map, from the sums made while reading."""
    nchan = data["nchan"]
    n = len(data["cols"])
    width = (t1 - t0) / float(n)
    out = []
    for k, acc in enumerate(data["cols"]):
        snr = acc.snr() if acc else [None] * nchan
        have = [x for x in snr if x is not None]
        out.append({"t": t0 + (k + 1) * width, "snr": snr, "typical": median(have),
                    "weakest": min(have) if have else None,
                    "missed": sum(acc.miss) if acc else 0,
                    "packets": sum(acc.hit) if acc else 0})
    return out


def status(level):
    icon = {"good": "&#10003;", "warn": "!", "bad": "&#10005;", "none": "&ndash;"}[level]
    return '<span class="st %s" aria-hidden="true">%s</span>' % (level, icon)


def tile(label, value, level, note, word):
    return ('<div class="tile"><div class="lab">%s</div><div class="val">%s</div>'
            '<div class="sub">%s<b>%s</b> %s</div></div>'
            % (esc(label), value, status(level), esc(word), note))


def delta(now, base, unit="dB", good_up=True):
    if now is None or base is None:
        return ""
    d = now - base
    if abs(d) < 0.05:
        return "same as baseline"
    return "%+.1f %s vs baseline" % (d, unit)


def bars_svg(s, base, freqs):
    """Every frequency: mean signal as a bar, the baseline as a tick."""
    nchan = len(s["snr"])
    W, H, L, R, T, B = 1000, 250, 40, 150, 16, 30
    top = 45.0
    vals = [x for x in s["snr"] if x is not None]
    if vals and max(vals) > top:
        top = 5.0 * int(max(vals) / 5.0 + 1)
    slot = (W - L - R) / float(nchan)
    bw = min(12.0, slot - 4)
    y = lambda v: T + (H - T - B) * (1 - max(0.0, min(top, v)) / top)
    o = ['<svg viewBox="0 0 %d %d" role="img" aria-label="Signal strength of every frequency">'
         % (W, H)]
    for g in range(0, int(top) + 1, 10):
        o.append('<line class="grid" x1="%d" x2="%d" y1="%.1f" y2="%.1f"/>'
                 '<text class="tick" x="%d" y="%.1f" text-anchor="end">%d</text>'
                 % (L, W - R, y(g), y(g), L - 6, y(g) + 4, g))
    for c in range(nchan):
        x = L + c * slot + (slot - bw) / 2
        v = s["snr"][c]
        f = mhz(freqs, c)
        tip = "%.1f MHz: " % f
        if v is None:
            tip += "no packets"
        else:
            tip += "%.1f dB" % v
            if base and base["snr"][c] is not None:
                tip += " (baseline %.1f)" % base["snr"][c]
            tip += ", %d received, %d missed" % (s["hit"][c], s["miss"][c])
        o.append('<g><title>%s</title><rect class="hitbox" x="%.1f" y="%d" width="%.1f" height="%d"/>'
                 % (esc(tip), L + c * slot, T, slot, H - T - B))
        if v is not None:
            cls = "bad" if v < VERY_WEAK else "warn" if v < WEAK else "ok"
            h = max(1.0, y(0) - y(v))
            r = min(4.0, bw / 2, h)
            o.append('<path class="bar %s" d="M%.1f %.1f v%.1f a%.1f %.1f 0 0 1 %.1f %.1f h%.1f '
                     'a%.1f %.1f 0 0 1 %.1f %.1f v%.1f z"/>'
                     % (cls, x, y(0), -(h - r), r, r, r, -r, bw - 2 * r, r, r, r, r, h - r))
            if cls != "ok":
                o.append('<text class="flag" x="%.1f" y="%.1f" text-anchor="middle">%s</text>'
                         % (x + bw / 2, y(v) - 4, "!" if cls == "warn" else "&#10005;"))
        if base and base["snr"][c] is not None:
            o.append('<line class="base" x1="%.1f" x2="%.1f" y1="%.1f" y2="%.1f"/>'
                     % (x - 2, x + bw + 2, y(base["snr"][c]), y(base["snr"][c])))
        if s["miss"][c]:
            o.append('<circle class="missdot" cx="%.1f" cy="%d" r="4"/>' % (x + bw / 2, H - B + 9))
        o.append('</g>')
    for lim, name in ((WEAK, "weak below %d dB" % WEAK), (VERY_WEAK, "near failing below %d" % VERY_WEAK)):
        o.append('<line class="ref" x1="%d" x2="%d" y1="%.1f" y2="%.1f"/>'
                 '<text class="tick" x="%d" y="%.1f">%s</text>'
                 % (L, W - R, y(lim), y(lim), W - R + 8, y(lim) + 4, name))
    for c in range(0, nchan, 10):
        o.append('<text class="tick" x="%.1f" y="%d" text-anchor="middle">%.1f</text>'
                 % (L + c * slot + slot / 2, H - 4, mhz(freqs, c)))
    o.append('<text class="tick" x="%d" y="11">dB</text>' % 4)
    o.append('<line class="axis" x1="%d" x2="%d" y1="%.1f" y2="%.1f"/></svg>' % (L, W - R, y(0), y(0)))
    return "".join(o)


def trend_svg(cols, t0, t1, long, base):
    W, H, L, R, T, B = 1000, 230, 40, 150, 14, 26
    top = 45.0
    vals = [c["typical"] for c in cols if c["typical"] is not None]
    if vals and max(vals) > top:
        top = 5.0 * int(max(vals) / 5.0 + 1)
    x = lambda t: L + (W - L - R) * (t - t0) / float(t1 - t0)
    y = lambda v: T + (H - T - B) * (1 - max(0.0, min(top, v)) / top)
    o = ['<svg viewBox="0 0 %d %d" role="img" aria-label="Signal strength over time">' % (W, H)]
    for g in range(0, int(top) + 1, 10):
        o.append('<line class="grid" x1="%d" x2="%d" y1="%.1f" y2="%.1f"/>'
                 '<text class="tick" x="%d" y="%.1f" text-anchor="end">%d</text>'
                 % (L, W - R, y(g), y(g), L - 6, y(g) + 4, g))
    for k in range(5):
        t = t0 + (t1 - t0) * k / 4.0
        o.append('<text class="tick" x="%.1f" y="%d" text-anchor="%s">%s</text>'
                 % (x(t), H - 6, "start" if k == 0 else "end" if k == 4 else "middle",
                    clock(t, long)))
    if base and base.get("typical") is not None:
        o.append('<line class="ref" x1="%d" x2="%d" y1="%.1f" y2="%.1f"/>'
                 '<text class="tick" x="%d" y="%.1f">baseline typical %.1f</text>'
                 % (L, W - R, y(base["typical"]), y(base["typical"]), L + 6,
                    y(base["typical"]) - 6, base["typical"]))
    ends = []
    for key, cls, name in (("typical", "s1", "Typical"), ("weakest", "s2", "Weakest")):
        seg, d = [], []
        for c in cols:
            if c[key] is None:
                if seg:
                    d.append(seg)
                seg = []
            else:
                seg.append((x(c["t"]), y(c[key])))
        if seg:
            d.append(seg)
        for seg in d:
            if len(seg) == 1:
                o.append('<circle class="dot %s" cx="%.1f" cy="%.1f" r="3"/>' % ((cls,) + seg[0]))
            else:
                o.append('<path class="line %s" d="M%s"/>'
                         % (cls, " L".join("%.1f %.1f" % p for p in seg)))
        last = next((c for c in reversed(cols) if c[key] is not None), None)
        if last:
            ends.append([y(last[key]), x(last["t"]), cls, "%s %.1f" % (name, last[key])])
    ends.sort()
    if len(ends) == 2 and ends[1][0] - ends[0][0] < 16:
        mid = (ends[0][0] + ends[1][0]) / 2.0
        ends[0][0], ends[1][0] = mid - 8, mid + 8
    for yy, xx, cls, text in ends:
        o.append('<circle class="dot %s" cx="%.1f" cy="%.1f" r="4"/>' % (cls, xx, yy))
        o.append('<text class="lbl" x="%.1f" y="%.1f">%s</text>' % (W - R + 10, yy + 4, esc(text)))
    for c in cols:
        if c["missed"]:
            o.append('<g><title>%s: %d missed</title><rect class="hitbox" x="%.1f" y="%d" width="9" '
                     'height="%d"/><circle class="missdot" cx="%.1f" cy="%.1f" r="4"/></g>'
                     % (clock(c["t"], 3 if long == 2 else long), c["missed"], x(c["t"]) - 4.5, T, H - T - B,
                        x(c["t"]), y(0) - 6))
    o.append('<text class="tick" x="4" y="11">dB</text>')
    o.append('<line class="axis" x1="%d" x2="%d" y1="%.1f" y2="%.1f"/></svg>' % (L, W - R, y(0), y(0)))
    return "".join(o)


def lines_svg(series, cols, t0, t1, long, top, unit, label, h=170):
    """A small line chart: series = [(key, css class, name)], cols = time steps with those keys."""
    W, H, L, R, T, B = 1000, h, 40, 150, 24, 26
    n = len(cols)
    x = lambda k: L + (W - L - R) * (k + 1) / float(n)
    y = lambda v: T + (H - T - B) * (1 - max(0.0, min(top, v)) / top)
    o = ['<svg viewBox="0 0 %d %d" role="img" aria-label="%s">' % (W, H, esc(label))]
    for g in range(5):
        v = top * g / 4.0
        o.append('<line class="grid" x1="%d" x2="%d" y1="%.1f" y2="%.1f"/>'
                 '<text class="tick" x="%d" y="%.1f" text-anchor="end">%.0f</text>'
                 % (L, W - R, y(v), y(v), L - 6, y(v) + 4, v))
    for k in range(5):
        t = t0 + (t1 - t0) * k / 4.0
        o.append('<text class="tick" x="%.1f" y="%d" text-anchor="%s">%s</text>'
                 % (L + (W - L - R) * k / 4.0, H - 6,
                    "start" if k == 0 else "end" if k == 4 else "middle", clock(t, long)))
    ends = []
    for key, cls, name in series:
        seg, parts, last = [], [], None
        for k, c in enumerate(cols):
            v = c.get(key) if c else None
            if v is None:
                if seg:
                    parts.append(seg)
                seg = []
            else:
                seg.append((x(k), y(v)))
                last = (k, v)
        if seg:
            parts.append(seg)
        for seg in parts:
            if len(seg) == 1:
                o.append('<circle class="dot %s" cx="%.1f" cy="%.1f" r="3"/>' % ((cls,) + seg[0]))
            else:
                o.append('<path class="line %s" d="M%s"/>'
                         % (cls, " L".join("%.1f %.1f" % p for p in seg)))
        if last:
            ends.append([y(last[1]), x(last[0]), cls, "%s %.0f%s" % (name, last[1], unit)])
    ends.sort()
    for i in range(1, len(ends)):
        if ends[i][0] - ends[i - 1][0] < 16:
            ends[i][0] = ends[i - 1][0] + 16
    for yy, xx, cls, text in ends:
        o.append('<circle class="dot %s" cx="%.1f" cy="%.1f" r="4"/>' % (cls, xx, min(yy, H - B)))
        o.append('<text class="lbl" x="%.1f" y="%.1f">%s</text>' % (W - R + 10, yy + 4, esc(text)))
    o.append('<text class="tick" x="4" y="11">%s</text>' % esc(unit.strip() or label))
    o.append('<line class="axis" x1="%d" x2="%d" y1="%.1f" y2="%.1f"/></svg>' % (L, W - R, y(0), y(0)))
    return "".join(o)


def map_svg(cols, t0, t1, long, freqs, nchan):
    """Time across, frequency up, colour = signal strength."""
    lo, hi = 5.0, 40.0
    rows = []
    for c in range(nchan - 1, -1, -1):
        rows.append([None if col["snr"][c] is None
                     else max(0.0, min(0.999, (col["snr"][c] - lo) / (hi - lo))) for col in cols])
    light = png(rows, RAMP, b"\xef\xef\xef")
    dark = png(rows, RAMP[::-1], b"\x38\x38\x38")
    W, H, L, R, T, B = 1000, 250, 40, 150, 6, 26
    o = ['<svg viewBox="0 0 %d %d" role="img" aria-label="Signal strength by time and frequency">'
         % (W, H)]
    for cls, src in (("lightonly", light), ("darkonly", dark)):
        o.append('<image class="%s" x="%d" y="%d" width="%d" height="%d" preserveAspectRatio="none" '
                 'href="%s" style="image-rendering:pixelated"/>' % (cls, L, T, W - L - R, H - T - B, src))
    for c in (0, nchan // 2, nchan - 1):
        yy = T + (H - T - B) * (1 - (c + 0.5) / nchan)
        o.append('<text class="tick" x="%d" y="%.1f" text-anchor="end">%.0f</text>'
                 % (L - 6, yy + 4, mhz(freqs, c)))
    for k in range(5):
        t = t0 + (t1 - t0) * k / 4.0
        o.append('<text class="tick" x="%.1f" y="%d" text-anchor="%s">%s</text>'
                 % (L + (W - L - R) * k / 4.0, H - 6,
                    "start" if k == 0 else "end" if k == 4 else "middle", clock(t, long)))
    lx = W - R + 14
    for i, h in enumerate(RAMP):
        yy = T + 20 + (len(RAMP) - 1 - i) * 12
        o.append('<rect class="lightonly" x="%d" y="%d" width="14" height="12" fill="#%s"/>' % (lx, yy, h))
        o.append('<rect class="darkonly" x="%d" y="%d" width="14" height="12" fill="#%s"/>'
                 % (lx, yy, RAMP[len(RAMP) - 1 - i]))
    o.append('<text class="tick" x="%d" y="%d">%.0f dB +</text>' % (lx + 20, T + 30, hi))
    o.append('<text class="tick" x="%d" y="%d">%.0f dB</text>' % (lx + 20, T + 20 + len(RAMP) * 12, lo))
    o.append('<text class="tick" x="%d" y="%d">gray = no packets</text></svg>' % (lx, H - B))
    return "".join(o)


# Dark (black background) unless the viewer picks Light; the choice is remembered per device.
THEME_JS = ("(function(){var L=false;try{L=localStorage.getItem('rxtheme')==='light'}catch(e){}"
            "var r=document.documentElement;if(L)r.classList.add('light');"
            "document.addEventListener('DOMContentLoaded',function(){var b=document.getElementById('theme');"
            "if(!b)return;function t(){b.textContent=r.classList.contains('light')?'Dark':'Light'}t();"
            "b.addEventListener('click',function(e){e.preventDefault();r.classList.toggle('light');"
            "try{localStorage.setItem('rxtheme',r.classList.contains('light')?'light':'dark')}catch(x){}t()})})})();")

CSS = """
:root{color-scheme:dark;--page:#000;--surf:#151515;--ink:#efefef;--ink2:#9c9c9c;--grid:#303030;--axis:#474747;
--ring:rgba(255,255,255,.10);--s1:#338ced;--s2:#e76624;--s3:#2fad2f;--good:#0aac23;--warn:#fbb315;
--bad:#dc3c3d;--goodtx:#53c556}
:root.light{color-scheme:light;--page:#f9f9f9;--surf:#fff;--ink:#191919;--ink2:#666;--grid:#e7e7e7;
--axis:#c2c2c2;--ring:rgba(11,11,11,.10);--s1:#257de0;--s2:#f47230;--s3:#008300;--goodtx:#006c10}
.lightonly{display:none}
:root.light .lightonly{display:inline}
:root.light .darkonly{display:none}
#theme{cursor:pointer}
*{box-sizing:border-box}
body{margin:0;background:var(--page);color:var(--ink);font:15px/1.4 system-ui,-apple-system,"Segoe UI",sans-serif}
main{max-width:1100px;margin:0 auto;padding:14px}
h1{font-size:21px;margin:0}
h2{font-size:15px;margin:0 0 2px}
h3{font-size:13px;font-weight:600;color:var(--ink2);margin:2px 0 6px}
.head{display:flex;flex-wrap:wrap;gap:8px 16px;align-items:baseline;justify-content:space-between;margin-bottom:10px}
.meta,.note{color:var(--ink2);font-size:13px}
.note{margin:0 0 8px}
nav a{display:inline-block;padding:5px 12px;margin-left:4px;border-radius:8px;color:var(--ink);
text-decoration:none;box-shadow:0 0 0 1px var(--ring);background:var(--surf);font-size:14px}
nav a.on{background:var(--ink);color:var(--surf);font-weight:600}
.tiles{display:grid;grid-template-columns:repeat(auto-fit,minmax(165px,1fr));gap:10px;margin-bottom:10px}
.tile,.card{background:var(--surf);border-radius:12px;box-shadow:0 0 0 1px var(--ring);padding:10px 12px}
.card{margin-bottom:10px}
.lab{color:var(--ink2);font-size:13px}
.val{font-size:26px;font-weight:600;line-height:1.2}
.val small{font-size:14px;font-weight:400;color:var(--ink2)}
.sub{font-size:13px;color:var(--ink2)}
.sub b{color:var(--ink);font-weight:600}
.st{display:inline-block;width:17px;height:17px;border-radius:50%;text-align:center;font-size:12px;
line-height:17px;font-weight:700;color:#fff;margin-right:5px;vertical-align:1px}
.st.good{background:var(--good)}.st.warn{background:var(--warn);color:#0b0b0b}.st.bad{background:var(--bad)}
.st.none{background:var(--axis)}
svg{display:block;width:100%;height:auto;min-width:640px}
.chart{overflow-x:auto}
.grid{stroke:var(--grid);stroke-width:1}
.axis{stroke:var(--axis);stroke-width:1}
.ref{stroke:var(--ink2);stroke-width:1.5;stroke-dasharray:6 4}
.tick{fill:var(--ink2);font-size:12px;font-variant-numeric:tabular-nums}
.lbl{fill:var(--ink);font-size:13px}
.flag{fill:var(--ink);font-size:11px;font-weight:700}
.bar.ok{fill:var(--s1)}.bar.warn{fill:var(--warn)}.bar.bad{fill:var(--bad)}
.base{stroke:var(--ink);stroke-width:2}
.hitbox{fill:transparent}
g:hover>.hitbox{fill:var(--ring)}
.line{fill:none;stroke-width:2;stroke-linejoin:round;stroke-linecap:round}
.line.s1{stroke:var(--s1)}.line.s2{stroke:var(--s2)}.line.s3{stroke:var(--s3)}
.dot{stroke:var(--surf);stroke-width:2}.dot.s1{fill:var(--s1)}.dot.s2{fill:var(--s2)}.dot.s3{fill:var(--s3)}
.missdot{fill:var(--bad);stroke:var(--surf);stroke-width:2}
.key{display:flex;flex-wrap:wrap;gap:4px 16px;font-size:13px;color:var(--ink2);margin:4px 0 0}
.key i{display:inline-block;width:12px;height:12px;border-radius:3px;margin-right:5px;vertical-align:-1px}
.key i.ln{height:3px;vertical-align:3px;border-radius:2px}
.key i.tk{height:2px;vertical-align:4px;border-radius:0;background:var(--ink)}
.key i.rd{border-radius:50%}
table{border-collapse:collapse;width:100%;font-size:14px}
th,td{text-align:left;padding:5px 10px 5px 0;border-bottom:1px solid var(--grid);vertical-align:top}
th{color:var(--ink2);font-weight:400;font-size:13px}
td.n{font-variant-numeric:tabular-nums;white-space:nowrap}
.scroll{overflow-x:auto}
details summary{cursor:pointer;color:var(--ink2);font-size:13px}
.alert{border-left:4px solid var(--bad);padding-left:10px}
"""


def page(data, s, base, t0, t1, hours, links, title, freqs, path):
    nchan = len(s["snr"])
    long = 2 if hours > 72 else 1 if hours > 24 else 0
    span = 3 if long == 2 else 1
    now = t1
    o = ['<!DOCTYPE html><html lang="en"><head><meta charset="utf-8">'
         '<meta name="viewport" content="width=device-width,initial-scale=1">'
         '<title>%s</title><style>%s</style><script>%s</script></head><body><main>' % (esc(title), CSS, THEME_JS)]
    nav = ""
    if links:
        nav = "<nav>" + "".join('<a href="?h=%d"%s>%s</a>' % (
            h, ' class="on"' if h == hours else "", "%d h" % h if h < 48 else "%d days" % (h // 24))
            for h in WINDOWS) + '<a href="#" id="theme" title="Switch between dark and light">Light</a></nav>'
    o.append('<div class="head"><div><h1>%s</h1><div class="meta">Built %s &middot; last %s &middot; '
             '%s to %s</div></div>%s</div>'
             % (esc(title), time.strftime("%a %b %d, %H:%M:%S", time.localtime(now)),
                "hour" if hours == 1 else "%d hours" % hours if hours < 48 else "%d days" % (hours // 24),
                clock(t0, span), clock(t1, span), nav))

    newest = data["newest"]
    start = data["last_start"]
    if not data["records"]:
        why = "No probe data in this period."
        if newest is None:
            why = "The probe log %s has no data. Is the probe installed and WeeWX running?" % esc(path)
        elif now - newest > 900:
            why += " The newest record is from %s." % time.strftime("%a %b %d %H:%M", time.localtime(newest))
        if start and start.get("attached") is False:
            why += " The probe did not attach: %s" % esc(start.get("why", ""))
        o.append('<div class="card alert"><h2>Nothing to show</h2><p class="note">%s</p></div>'
                 '</main></body></html>' % why)
        return "".join(o)

    # ---- tiles
    pct = s["pct"]
    lvl = "none" if pct is None else "good" if pct >= 99.5 else "warn" if pct >= 98 else "bad"
    tiles = [tile("Reception", fmt(pct, 2, "%"), lvl,
                  "%s of %s packets" % (format(s["packets"], ","), format(s["packets"] + s["missed"], ",")),
                  {"good": "Good", "warn": "Some loss", "bad": "Poor", "none": "No data"}[lvl])]
    k = s["kinds"]
    weak = k.get("Weak signal", 0) + k.get("No signal", 0)
    lvl = "good" if not s["missed"] else "bad" if weak > 2 else "warn"
    parts = []
    if weak:
        parts.append("%d weak or no signal" % weak)
    if k.get("Collision"):
        parts.append("%d collision%s" % (k["Collision"], "" if k["Collision"] == 1 else "s"))
    if k.get("Not analysed"):
        parts.append("%d not analysed" % k["Not analysed"])
    tiles.append(tile("Missed packets", format(s["missed"], ","), lvl, esc(", ".join(parts)),
                      "None" if not s["missed"] else "Signal loss" if weak > 2 else "Few"))
    b = base or {}
    typ = s["typical"]
    lvl = "none" if typ is None else "good" if typ >= 27 else "warn" if typ >= WEAK else "bad"
    tiles.append(tile("Typical signal", fmt(typ, 1, " <small>dB</small>"), lvl,
                      esc(delta(typ, b.get("typical"))),
                      {"good": "Strong", "warn": "Fair", "bad": "Weak", "none": "No data"}[lvl]))
    wk = s["weakest"]
    lvl = "none" if wk is None else "good" if wk >= WEAK else "warn" if wk >= VERY_WEAK else "bad"
    note = "" if wk is None else "%.1f MHz" % mhz(freqs, s["weakest_c"])
    d = delta(wk, b.get("weakest"))
    tiles.append(tile("Weakest frequency", fmt(wk, 1, " <small>dB</small>"), lvl,
                      esc(note) + (", " if note and d else "") + esc(d),
                      {"good": "Has margin", "warn": "Weak", "bad": "Near failing", "none": "No data"}[lvl]))
    nf = s["noise_floor"]
    bn = b.get("noise_floor")
    lvl = "none" if nf is None else "good" if bn is None or nf - bn < 2 else "warn" if nf - bn < 5 else "bad"
    busy = "" if s["busy"] is None else "other devices seen on %.0f%% of slots" % s["busy"]
    tiles.append(tile("Noise floor", fmt(nf, 1, " <small>dBFS</small>"), lvl, esc(busy),
                      {"good": "Quiet" if bn is not None else "Measured", "warn": "Raised",
                       "bad": "Noisy", "none": "No data"}[lvl]))
    lag = s["lag"] or 0.0
    # The driver queues about 3 s of samples, so a short backlog costs nothing.
    lvl = "bad" if s["errors"] or lag > 1500 else "warn" if s["resync"] or lag > 500 or (s["clip"] or 0) > 1000 else "good"
    note = "worst backlog %.0f ms" % lag
    if s["resync"]:
        note += ", %d re-sync" % s["resync"]
    if (s["clip"] or 0) > 1000:
        note += ", overload %.0f ppm" % s["clip"]
    tiles.append(tile("Receiver", "%.0f <small>Hz tuning</small>" % (s["ferr_rms"] or 0), lvl, esc(note),
                      {"good": "Healthy", "warn": "Check", "bad": "Falling behind"}[lvl]))
    stale = now - newest > 660 if newest else True
    attached = not (start and start.get("attached") is False) and not s["disabled"]
    lvl = "bad" if not attached else "warn" if stale else "good"
    ver = (start or {}).get("version") or next(
        (r["version"] for r in reversed(data["sys"]) if "version" in r), "?")
    if not attached:
        note = esc((start or {}).get("why") or s["last_error"] or "switched off")
    elif stale:
        note = "no data for %d min" % ((now - newest) / 60)
    else:
        note = "%s mode" % s["mode"] if s["mode"] else "running"
    val = "--" if s["cost"] is None else "%.2f%% <small>of a core</small>" % s["cost"]
    if s["cost"] is None:
        val = "v%s" % esc(ver) if ver != "?" else "On"
    tiles.append(tile("Probe", val, lvl, note,
                      "Attached" if attached and not stale else "Stale" if attached else "Not attached"))
    o.append('<div class="tiles">%s</div>' % "".join(tiles))

    # ---- this pc
    pc = dict(data.get("pc_now") or {})
    hist = pc_history(data)
    # A web server that is not allowed to look at /proc (systemd ProcSubset=pid, usual on newer
    # Ubuntu) gives no live CPU or memory: use the newest reading the probe logged instead.
    logged = None
    if "cpu" not in pc or "mem_total" not in pc:
        for r in reversed(data["sys"]):
            if isinstance(r.get("pc"), dict) and r["pc"]:
                logged = r
                break
        if logged:
            for k, v in logged["pc"].items():
                if k not in pc and v is not None:
                    pc[k] = v
    at = time.strftime("%H:%M", time.localtime(logged["t"])) if logged else ""
    # Building this page heats the processor for a moment, so a temperature read right now is
    # that peak and not how warm the PC runs. Show the newest one the probe logged instead.
    temp_at = None
    for r in reversed(data["sys"]):
        if isinstance(r.get("pc"), dict) and r["pc"].get("temp") is not None:
            pc["temp"], temp_at = r["pc"]["temp"], r["t"]
            break
    if pc:
        t2 = []
        if "cpu" in pc:
            v = pc["cpu"]
            lvl = "good" if v < 60 else "warn" if v < 90 else "bad"
            note = ""
            if logged:
                note = "5-minute average to %s" % at
                if "load" in pc:
                    note += ", load %.2f" % pc["load"][0]
            elif hist["cpu"] is not None:
                note = "average %.0f%%, busiest 5 min %.0f%%" % (hist["cpu"], hist["cpu_max"])
            elif "load" in pc:
                note = "load %.2f on %d cores" % (pc["load"][0], pc.get("cores", 1))
            t2.append(tile("CPU" if logged else "CPU now", "%.0f%% <small>of %d cores</small>" % (v, pc.get("cores", 1)),
                           lvl, esc(note), {"good": "Idle" if v < 15 else "Fine", "warn": "Busy",
                                            "bad": "Flat out"}[lvl]))
        if "mem_total" in pc:
            used = 100.0 * (1.0 - pc["mem_avail"] / pc["mem_total"])
            lvl = "good" if used < 75 else "warn" if used < 90 else "bad"
            t2.append(tile("Memory", "%.0f%% <small>used</small>" % used, lvl,
                           "%.1f of %.1f GB free%s" % (pc["mem_avail"] / 1024.0, pc["mem_total"] / 1024.0,
                                                       " at " + at if logged else ""),
                           {"good": "Plenty", "warn": "Getting full", "bad": "Nearly full"}[lvl]))
        if "disk_used" in pc:
            v = pc["disk_used"]
            lvl = "good" if v < 80 else "warn" if v < 92 else "bad"
            t2.append(tile("Disk", "%.0f%% <small>used</small>" % v, lvl,
                           "%.0f GB free" % pc["disk_free_gb"],
                           {"good": "Plenty", "warn": "Getting full", "bad": "Nearly full"}[lvl]))
        if "wx_cpu" in pc or "wx_rss" in pc:
            v = hist["wx_cpu"] if hist["wx_cpu"] is not None else pc.get("wx_cpu")
            lvl = "none" if v is None else "good" if v < 50 else "warn" if v < 85 else "bad"
            note = "%.0f MB memory" % pc["wx_rss"] if "wx_rss" in pc else ""
            if "wx_alive" in pc:
                note += (", " if note else "") + "running %s" % ago(pc["wx_alive"])
            t2.append(tile("WeeWX", "--" if v is None else "%.1f%% <small>of one core</small>" % v,
                           lvl, esc(note), {"good": "Light", "warn": "Heavy", "bad": "Very heavy",
                                            "none": "Running"}[lvl]))
        if "temp" in pc:
            v = pc["temp"]
            lvl = "good" if v < 70 else "warn" if v < 85 else "bad"
            note = "" if hist["temp_max"] is None else "highest in period %.0f &deg;C" % hist["temp_max"]
            if temp_at and not logged:
                note = "at %s, %s" % (time.strftime("%H:%M", time.localtime(temp_at)), note)
            t2.append(tile("Temperature", "%.0f <small>&deg;C</small>" % v, lvl, note,
                           {"good": "Cool", "warn": "Warm", "bad": "Hot"}[lvl]))
        if "uptime" in pc:
            t2.append(tile("PC up for", esc(ago(pc["uptime"])), "good",
                           "load %.2f, %.2f, %.2f" % tuple(pc["load"]) if "load" in pc else "",
                           "Running"))
        o.append('<h3>This PC, %s</h3><div class="tiles">%s</div>'
                 % ("as the probe last logged it (%s)" % at if logged else "right now", "".join(t2)))

    # ---- every frequency
    o.append('<div class="card"><h2>Every frequency</h2><p class="note">Average signal of the packets '
             'received on each of the %d frequencies. Packets stop decoding at about 5 dB.</p>' % nchan)
    o.append('<div class="chart">' + bars_svg(s, base, freqs) + '</div>')
    key = ['<span><i style="background:var(--s1)"></i>OK</span>',
           '<span><i style="background:var(--warn)"></i>! weak</span>',
           '<span><i style="background:var(--bad)"></i>&#10005; close to failing</span>',
           '<span><i class="rd" style="background:var(--bad)"></i>packets missed here</span>']
    if base:
        key.insert(3, '<span><i class="tk"></i>baseline (%s)</span>' % esc(base.get("label", "")))
    o.append('<div class="key">%s</div></div>' % "".join(key))

    # ---- trend and map
    cols = buckets(data, t0, t1)
    o.append('<div class="card"><h2>Over time</h2><p class="note">Typical is the middle frequency; '
             'weakest is the worst one at that moment. A weakest line that wanders is a signal that '
             'arrives by reflection.</p>')
    o.append('<div class="chart">' + trend_svg(cols, t0, t1, long, base) + '</div>')
    o.append('<div class="key"><span><i class="ln" style="background:var(--s1)"></i>Typical</span>'
             '<span><i class="ln" style="background:var(--s2)"></i>Weakest frequency</span>'
             '<span><i class="rd" style="background:var(--bad)"></i>missed packets</span></div></div>')
    o.append('<div class="card"><h2>Time and frequency</h2><p class="note">Each row is a frequency, '
             'time runs left to right. An even colour is a clean path; pale streaks that drift are '
             'weak spots moving across the band. Frequency in MHz.</p>')
    o.append('<div class="chart">' + map_svg(cols, t0, t1, long, freqs, nchan) + '</div>')
    o.append('</div>')

    # ---- this pc over time
    pcols = []
    for c in data["pc_cols"]:
        if c is None:
            pcols.append(None)
        else:
            pcols.append({"cpu": c["cpu"] / c["cpu_n"] if c["cpu_n"] else None,
                          "mem": c["mem"] / c["mem_n"] if c["mem_n"] else None, "lag": c["lag"]})
    o.append('<div class="card"><h2>This PC over time</h2>')
    if data["pc_n"]:
        o.append('<p class="note">Average use of all the processor cores, and memory in use, as the '
                 'probe logged them every 5 minutes.</p><div class="chart">'
                 + lines_svg((("cpu", "s1", "CPU"), ("mem", "s2", "Memory")), pcols, t0, t1, long,
                             100.0, "%", "Processor and memory use")
                 + '</div><div class="key"><span><i class="ln" style="background:var(--s1)"></i>'
                 'CPU, all cores</span><span><i class="ln" style="background:var(--s2)"></i>'
                 'Memory in use</span></div>')
    else:
        o.append('<p class="note">CPU and memory history starts once probe 2.1 or later has been '
                 'running; nothing was logged in this period.</p>')
    lagtop = max([c["lag"] for c in pcols if c] + [100.0])
    lagtop = 100.0 * (int(lagtop / 100.0) + (1 if lagtop % 100 else 0))
    o.append('<p class="note" style="margin-top:10px">Receiver backlog: the longest a block of radio '
             'samples waited in each step. Under 500 ms costs nothing.</p><div class="chart">'
             + lines_svg((("lag", "s3", "Backlog"),), pcols, t0, t1, long, lagtop, " ms",
                         "Receiver backlog in milliseconds", 150) + '</div></div>')

    # ---- misses
    o.append('<div class="card"><h2>Missed packets</h2>')
    if not data["miss"]:
        o.append('<p class="note">None in this period.</p>')
    else:
        shown = data["miss"][-30:][::-1]
        o.append('<p class="note">Newest first%s.</p><div class="scroll"><table><tr><th>When</th>'
                 '<th>Frequency</th><th>Cause</th><th>What the receiver saw</th></tr>'
                 % ("" if len(shown) == len(data["miss"]) else ", latest %d of %d" % (len(shown), len(data["miss"]))))
        for m in shown:
            c, why = cause(m)
            lvl = {"Collision": "warn", "Weak signal": "bad", "No signal": "bad"}.get(c, "none")
            o.append('<tr><td class="n">%s</td><td class="n">%.1f MHz</td><td class="n">%s%s</td><td>%s</td></tr>'
                     % (time.strftime("%b %d %H:%M:%S" if long == 2 else "%a %H:%M:%S",
                                      time.localtime(m["t"])), m.get("mhz", 0),
                        status(lvl), esc(c), esc(why)))
        o.append('</table></div>')
    o.append('</div>')

    # ---- table view
    o.append('<div class="card"><details><summary>All frequencies as a table</summary><div class="scroll">'
             '<table><tr><th>MHz</th><th>Signal dB</th><th>Baseline dB</th><th>Change</th>'
             '<th>Noise dBFS</th><th>Received</th><th>Missed</th></tr>')
    for c in range(nchan):
        bv = base["snr"][c] if base else None
        v = s["snr"][c]
        o.append('<tr><td class="n">%.1f</td><td class="n">%s</td><td class="n">%s</td><td class="n">%s</td>'
                 '<td class="n">%s</td><td class="n">%d</td><td class="n">%d</td></tr>'
                 % (mhz(freqs, c), fmt(v), fmt(bv),
                    "--" if v is None or bv is None else "%+.1f" % (v - bv),
                    fmt(s["noise"][c]), s["hit"][c], s["miss"][c]))
    o.append('</table></div></details></div>')
    foot = "Probe %s" % esc((start or {}).get("version", "?"))
    if base:
        foot += " &middot; baseline %s (%s to %s)" % (
            esc(base.get("label", "")), time.strftime("%b %d %H:%M", time.localtime(base["from"])),
            time.strftime("%b %d %H:%M", time.localtime(base["to"])))
    else:
        foot += " &middot; no baseline set (rx_report.py --set-baseline 12)"
    if s["skipped"]:
        foot += " &middot; %d packets not measured (probe busy)" % s["skipped"]
    o.append('<p class="meta">%s &middot; rx_report %s</p></main></body></html>' % (foot, VERSION))
    return "".join(o)


# ------------------------------------------------------------------ commands
def read_baseline(path):
    try:
        with open(path) as f:
            b = json.load(f)
        return b if isinstance(b.get("snr"), list) else None
    except (OSError, ValueError):
        return None


def set_baseline(log, path, args):
    if len(args) >= 2:
        t0 = time.mktime(time.strptime(args[0], "%Y-%m-%d %H:%M"))
        t1 = time.mktime(time.strptime(args[1], "%Y-%m-%d %H:%M"))
    else:
        t1 = time.time()
        t0 = t1 - 3600.0 * float(args[0] if args else 12)
    data = load(log, t0, t1, 1)
    if data["records"] < 6:
        sys.exit("STOPPED: only %d probe records between those times - baseline not changed."
                 % data["records"])
    s = summarize(data)
    hours = (data["last"] - data["first"] + 300) / 3600.0
    base = {"label": time.strftime("%b %d", time.localtime(data["last"])),
            "created": round(time.time()), "from": data["first"] - 300,
            "to": data["last"], "snr": s["snr"], "noise": s["noise"],
            "typical": s["typical"], "weakest": s["weakest"], "noise_floor": s["noise_floor"],
            "pct": s["pct"], "missed_per_hour": s["missed"] / hours}
    if os.path.exists(path):
        os.replace(path, path + ".old")
    with open(path, "w") as f:
        json.dump(base, f)
    os.chmod(path, 0o644)
    print("Baseline saved to %s" % path)
    print("  from %s to %s (%.1f hours, %d packets)"
          % (time.strftime("%Y-%m-%d %H:%M", time.localtime(base["from"])),
             time.strftime("%Y-%m-%d %H:%M", time.localtime(base["to"])), hours, s["packets"]))
    print("  reception %.2f%%, typical %.1f dB, weakest %.1f dB, noise %.1f dBFS"
          % (s["pct"], s["typical"], s["weakest"], s["noise_floor"]))


def main(argv):
    opt = {"file": DEFAULT_FILE, "baseline": None, "hours": "24", "out": "-",
           "title": "Reception Monitor", "now": ""}
    links = False
    setb = None
    i = 0
    while i < len(argv):
        a = argv[i]
        if a == "--links":
            links = True
        elif a == "--set-baseline":
            setb = []
            while i + 1 < len(argv) and not argv[i + 1].startswith("--"):
                i += 1
                setb.append(argv[i])
        elif a.startswith("--") and a[2:] in opt and i + 1 < len(argv):
            i += 1
            opt[a[2:]] = argv[i]
        else:
            sys.exit(__doc__ or "usage: rx_report.py [--hours N] [--out FILE] [--set-baseline HOURS]")
        i += 1
    if opt["file"] == DEFAULT_FILE and not os.path.exists(DEFAULT_FILE):
        for alt in ("~/weewx-data/archive/rxprobe.jsonl", "/home/weewx/archive/rxprobe.jsonl"):
            if os.path.exists(os.path.expanduser(alt)):
                opt["file"] = os.path.expanduser(alt)
                break
    basepath = opt["baseline"] or os.path.join(os.path.dirname(opt["file"]), "rxprobe-baseline.json")
    if setb is not None:
        return set_baseline(opt["file"], basepath, setb)
    try:
        hours = max(1, min(24 * 62, int(float(opt["hours"]))))
    except ValueError:
        hours = 24
    t1 = float(opt["now"]) if opt["now"] else time.time()
    t0 = t1 - 3600.0 * hours
    data = load(opt["file"], t0, t1, max(1, min(COLUMNS, hours * 12)))
    nchan = data["nchan"]
    base = read_baseline(basepath)
    if base and len(base["snr"]) != nchan:
        base = None
    freqs = (data["last_start"] or {}).get("mhz")
    if not freqs or len(freqs) != nchan:
        freqs = None if nchan == 51 else [float(c) for c in range(nchan)]
    if not opt["now"]:
        pid = (data["last_start"] or {}).get("pid")
        try:
            data["pc_now"] = pc_now(pid if isinstance(pid, int) else None,
                                    os.path.dirname(opt["file"]) or "/")
        except Exception:
            data["pc_now"] = {}
    s = summarize(data)
    text = page(data, s, base, t0, t1, hours, links, opt["title"], freqs, opt["file"])
    if opt["out"] == "-":
        sys.stdout.write(text)
    else:
        with open(opt["out"], "w") as f:
            f.write(text)


if __name__ == "__main__":
    main(sys.argv[1:])
