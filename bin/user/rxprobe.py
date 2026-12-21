# rxprobe.py - reception diagnostics for the weewx-rtldavis (Python) driver.
#
# Distributed under the terms of the GNU General Public License (GPLv3),
# the same licence as weewx-rtldavis.
#
# What it is for
#   Shows WHY packets are missed. For every packet slot it measures, on the
#   radio samples the receiver has already read:
#     - how strong the packet was on that frequency  (weak signal? a null?)
#     - the noise level on that frequency            (interference?)
#     - whether a burst was there when a packet was missed, how strong it
#       was and how far off frequency                (collision? mistuned?)
#     - a coarse spectrum of the noise               (a steady carrier?)
#   plus timing hiccups, receiver backlog, ADC clipping and the frequency
#   offsets the driver has learned. rx_report.py turns the log into a page.
#
# What it changes
#   Nothing in the driver files. It is a normal WeeWX service:
#
#       [Engine] [[Services]]  data_services = ..., user.rxprobe.RxProbe
#
#       [RxProbe]                      # all optional
#           mode = light               # light | full
#           file = /var/lib/weewx/rxprobe.jsonl   # default: next to the station's database
#           max_mb = 60                # log size at which it is rotated to .1
#           cpu_budget = 5             # percent of one core; above it the probe steps down
#           sample = 10                # light mode: every Nth packet gets the full scan
#
#   At start-up it checks that the driver matches what it expects. If it does
#   not (for example after a driver upgrade), it does NOT attach, says why in
#   the log, and the receiver runs exactly as stock.
#
# How it stays out of the receiver's way
#   - In the radio thread it only keeps references to the sample blocks the
#     driver has read anyway and counts packets. No copying, no arithmetic on
#     samples, no logging.
#   - The measuring is done in a separate thread, once per packet (about every
#     2.5 s), never per sample block.
#   - light mode measures every packet's strength and analyses every missed
#     packet in full, but does the expensive whole-dwell scan (bursts from
#     other devices, clipping, spectrum) only on every Nth packet.
#   - It times its own work. Above cpu_budget for three archive periods in a
#     row, full mode drops to light and light mode switches itself off.
#   - Every hook is inside try/except. After MAX_ERRORS problems the probe
#     unhooks itself and the receiver carries on untouched.
#
# Self-test and cost on this machine (no dongle needed, WeeWX not touched):
#       python3 rxprobe.py --bin /etc/weewx/bin

import inspect
import json
import logging
import math
import os
import queue
import sys
import threading
import time

try:
    import weewx
    from weewx.engine import StdService
except ImportError:                      # self-test outside WeeWX
    weewx = None
    StdService = object

log = logging.getLogger(__name__)

VERSION = "2.1"
DEFAULT_FILE = "/var/lib/weewx/rxprobe.jsonl"
CHUNK = 512                  # IQ samples per power reading (1.9 ms)
SETTLE = 0.35                # seconds ignored after a retune (samples still in the USB queue)
MAX_ERRORS = 25
BURST_RATIO = 1.4            # a chunk this many times the noise = a burst (about +1.5 dB)
SPEC_N = 4096
SPEC_BINS = 64               # coarse noise spectrum: 64 bins of 4.2 kHz
INBAND = 31500.0             # a carrier this close to the packet frequency gets into the decoder
MAX_BLOCKS = 130             # blocks kept per dwell (a normal dwell is about 85 = 1.4 MB)
NOISE_BLOCKS = 6             # light mode: sample blocks used for the noise level of a packet
QUEUE = 4                    # finished dwells waiting to be measured; more are skipped

# What the probe needs from the driver's Receiver class: method -> leading parameters.
REQUIRED = (("feed", ("raw", "end_time")),
            ("_accept", ("candidate", "now")),
            ("_timeout", ("now",)))
OPTIONAL = ("_slot_check",)                  # only some driver versions have it
CONSTANTS = ("SAMPLE_RATE", "RECEIVE_WINDOW", "BASE_PERIOD", "PERIOD_STEP")
ATTRIBUTES = ("frequencies", "pattern", "index", "learned", "offset", "shifts",
              "channel", "frequency")


def _db(x):
    return 10.0 * math.log10(x) if x > 0 else -99.0


def _arg(args, kwargs, i, name):
    """An argument of a hooked call, however the driver passed it."""
    return args[i] if len(args) > i else kwargs[name]


def check_driver(module, cls, instance=None):
    """Return a list of reasons why this driver does not match the probe (empty = ok)."""
    problems = []
    for name, params in REQUIRED:
        fn = getattr(cls, name, None)
        if fn is None:
            problems.append("Receiver.%s is missing" % name)
            continue
        try:
            got = tuple(inspect.signature(fn).parameters)[1:1 + len(params)]
        except (TypeError, ValueError):
            got = None
        if got != params:
            problems.append("Receiver.%s takes %s, expected %s" % (name, got, params))
    for const in CONSTANTS:
        if not isinstance(getattr(module, const, None), (int, float)):
            problems.append("%s.%s is missing" % (module.__name__, const))
    if instance is not None:
        for attr in ATTRIBUTES:
            if not hasattr(instance, attr):
                problems.append("receiver.%s is missing" % attr)
    return problems


class Dwell(object):
    """Everything seen on one frequency between two retunes."""
    __slots__ = ("start", "start_pos", "chan", "freq", "wide", "learned", "raw", "ends",
                 "pos", "rejects", "jitter", "lag", "kind", "scan", "c", "fe", "at",
                 "deadline", "rec", "cp", "clip", "samples")

    def __init__(self, start, start_pos, rx):
        self.start = start              # time of the retune
        self.start_pos = start_pos      # the same as a sample position
        self.chan = rx.channel
        self.freq = rx.frequency
        self.wide = len(rx.shifts) > 1
        key = getattr(rx, "_expected", None)
        self.learned = key in rx.learned if key is not None else False
        self.raw = []           # raw byte blocks (references, no copies)
        self.ends = []          # time of the last sample of each block
        self.pos = []           # sample position of the first sample of each block
        self.rejects = []       # frames decoded but thrown away
        self.jitter = 0.0       # worst block arrival hiccup, seconds
        self.lag = 0.0          # worst processing backlog, seconds
        self.kind = None        # "hit" or "miss" once finished
        self.scan = False       # True: measure the whole dwell
        self.cp = {}            # block number -> chunk powers (filled by the worker)
        self.clip = 0
        self.samples = 0


class RxProbeCore(object):
    """Hooks a Receiver and collects the measurements. No WeeWX needed."""

    def __init__(self, receiver, np_module=None, mode="light", sample=10, threaded=True):
        if np_module is None:
            import numpy as np_module
        self.np = np_module
        self.rx = receiver
        self.module = sys.modules[type(receiver).__module__]
        self.fs = float(self.module.SAMPLE_RATE)
        self.window_s = float(self.module.RECEIVE_WINDOW)
        self.base_period = float(self.module.BASE_PERIOD)
        self.period_step = float(self.module.PERIOD_STEP)
        self.burst_guard = float(getattr(self.module, "BURST_GUARD", 2.0))
        self.invalid_types = tuple(getattr(self.module, "INVALID_TYPES", ()))
        # The decoder shifts by a quarter of the sample rate, so the dongle is
        # tuned that far above the packet (67.2 kHz at 268800 samples/s).
        self.centre = -self.fs / 4.0
        self.mode = "full" if mode == "full" else "light"
        self.sample = max(1, int(sample))
        self.nchan = len(receiver.frequencies)
        self.lock = threading.Lock()
        self.errors = 0
        self.disabled = False
        self.last_error = ""
        self.dwell = None
        self.last_end = None
        self.last_pos = None
        self.slot_res = None
        self.count = 0
        self.window = self.np.hanning(SPEC_N).astype(self.np.float32)
        self._reset_agg()
        self.misses = []
        self.sys = self._new_sys()
        self.threaded = threaded
        self.queue = queue.Queue(maxsize=QUEUE)
        self._stop = threading.Event()
        self.worker = None
        if threaded:
            self.worker = threading.Thread(target=self._work, name="rxprobe", daemon=True)
            self.worker.start()
        self._orig = {}
        hooks = {"feed": self._feed, "_accept": self._accept, "_timeout": self._timeout}
        if hasattr(receiver, "_slot_check"):
            hooks["_slot_check"] = self._slot_check
        for name in hooks:
            self._orig[name] = getattr(receiver, name)          # bound methods
        for name, hook in hooks.items():
            setattr(receiver, name, hook)                       # rxprobe hook

    # ---------------------------------------------------------------- admin
    @staticmethod
    def _new_sys():
        return {"blocks": 0, "jitter": 0.0, "lag": 0.0, "clip": 0, "samples": 0, "rej": {},
                "resync": 0, "cpu": 0.0, "hook": 0.0, "skipped": 0, "since": time.monotonic()}

    def _reset_agg(self):
        n = self.nchan
        z = lambda: [0.0] * n
        i = lambda: [0] * n
        self.agg = {"hit": i(), "miss": i(), "miss_burst": i(), "wide": i(),
                    "ferr": z(), "ferr2": z(), "ferr_max": z(), "snr": z(), "snr_n": i(),
                    "snr_bad": i(), "snr_min": [99.0] * n, "noise": z(), "noise_n": i(),
                    "est_diff": z(), "est_n": i(), "slot": z(), "slot_max": z(),
                    "spike": z(), "scan": i(), "car": z(), "car_n": i(), "car_max": z()}
        self.spec = None
        self.spec_n = [0] * n

    def disable(self, why=""):
        """Take the hooks off; the receiver runs exactly as stock from here."""
        if self.disabled:
            return
        self.disabled = True
        self.last_error = why or self.last_error
        for name in self._orig:
            try:
                delattr(self.rx, name)                          # back to the class method
            except Exception:
                pass
        self._stop.set()

    def stop(self, wait=2.0):
        """Let the worker finish what is queued, then end it."""
        self.drain(wait)
        self._stop.set()
        if self.worker is not None and self.worker.is_alive():
            self.worker.join(wait)

    def drain(self, wait=5.0):
        end = time.monotonic() + wait
        while self.threaded and self.queue.unfinished_tasks and time.monotonic() < end:
            time.sleep(0.01)

    def _fail(self, e):
        self.errors += 1
        self.last_error = "%s: %s" % (type(e).__name__, e)
        if self.errors >= MAX_ERRORS:
            self.disable()

    # ------------------------------------------- hooks (run in the radio thread)
    def _feed(self, *args, **kwargs):
        if not self.disabled:
            t0 = time.perf_counter()
            try:
                self._on_block(_arg(args, kwargs, 0, "raw"), _arg(args, kwargs, 1, "end_time"))
            except Exception as e:
                self._fail(e)
            self.sys["hook"] += time.perf_counter() - t0
        return self._orig["feed"](*args, **kwargs)

    def _slot_check(self, *args, **kwargs):
        res = self._orig["_slot_check"](*args, **kwargs)
        self.slot_res = res
        return res

    def _accept(self, *args, **kwargs):
        pre = None
        t0 = time.perf_counter()
        if not self.disabled:
            try:
                candidate = _arg(args, kwargs, 0, "candidate")
                now = _arg(args, kwargs, 1, "now")
                rx = self.rx
                tx = candidate.payload[0] & 7
                mtype = candidate.payload[0] >> 4
                prev = rx._accepted.get(tx)
                i = rx.index.get(tx)
                off = None
                if i is not None and not rx._syncing and rx._last_visit[i] is not None:
                    period = self.base_period + tx * self.period_step
                    base = rx._last_visit[i]
                    n = max(1, int(round((now - base) / period)))
                    off = now - (base + n * period)
                pre = (candidate, now, tx, mtype, prev, off)
                self.slot_res = "unset"
            except Exception as e:
                self._fail(e)
        t1 = time.perf_counter()
        frame = self._orig["_accept"](*args, **kwargs)
        if pre is not None and not self.disabled:
            t2 = time.perf_counter()
            try:
                candidate, now, tx, mtype, prev, off = pre
                if frame is not None:
                    self._hit(frame, candidate, now, off)
                    self._new_dwell()
                else:
                    if mtype in self.invalid_types:
                        why = "junktype"
                    elif prev is not None and now - prev < self.burst_guard:
                        why = "second"
                    elif self.slot_res is False:
                        why = "offslot"
                    elif tx not in self.rx.index:
                        why = "otherid"
                    else:
                        why = "other"
                    rej = self.sys["rej"]
                    rej[why] = rej.get(why, 0) + 1
                    if self.dwell is not None and len(self.dwell.rejects) < 8:
                        self.dwell.rejects.append(
                            [why, tx + 1, None if off is None else round(off, 3)])
            except Exception as e:
                self._fail(e)
            self.sys["hook"] += (t1 - t0) + (time.perf_counter() - t2)
        return frame

    def _timeout(self, *args, **kwargs):
        if not self.disabled:
            t0 = time.perf_counter()
            try:
                if self.rx._syncing:
                    self.sys["resync"] += 1
                else:
                    self._miss(_arg(args, kwargs, 0, "now"))
            except Exception as e:
                self._fail(e)
            self.sys["hook"] += time.perf_counter() - t0
        res = self._orig["_timeout"](*args, **kwargs)
        if not self.disabled:
            try:
                self._new_dwell()
            except Exception as e:
                self._fail(e)
        return res

    def _new_dwell(self):
        self.dwell = Dwell(self.last_end if self.last_end is not None else 0.0,
                           self.last_pos if self.last_pos is not None else 0, self.rx)

    def _on_block(self, raw, end_time):
        n = len(raw) // 2
        if n < CHUNK:
            return
        # Sample position of this block: the demodulator's own sample counter when
        # it has one (exact, whatever the block's time stamp), else from the time.
        dem = getattr(self.rx, "_demodulator", None)
        pos = getattr(dem, "sample_count", None)
        if pos is None:
            pos = int(round(end_time * self.fs)) - n
        if self.last_pos is not None and pos < self.last_pos - n:
            self.dwell = None                  # the sample stream restarted
            self.last_end = None
        if self.dwell is None:
            self.last_end = end_time
            self.last_pos = pos
            self._new_dwell()
        d = self.dwell
        if d.raw:
            hic = (end_time - self.last_end) - n / self.fs
            if hic > d.jitter:
                d.jitter = hic
        lag = time.monotonic() - end_time
        if lag > d.lag:
            d.lag = lag
        self.last_end = end_time
        self.last_pos = pos + n
        d.raw.append(raw)
        d.ends.append(end_time)
        d.pos.append(pos)
        if len(d.raw) > MAX_BLOCKS:            # long waits (searching for the station): keep the newest
            del d.raw[0]
            del d.ends[0]
            del d.pos[0]
        self.sys["blocks"] += 1

    def _finish(self, d, kind):
        """Hand a finished dwell to the worker. Returns False if it could not be queued."""
        s = self.sys
        if d.jitter > s["jitter"]:
            s["jitter"] = d.jitter
        if d.lag > s["lag"]:
            s["lag"] = d.lag
        d.kind = kind
        self.count += 1
        d.scan = kind == "miss" or self.mode == "full" or self.count % self.sample == 0
        if not self.threaded:
            self._process(d)
            return True
        try:
            self.queue.put_nowait(d)
            return True
        except queue.Full:
            s["skipped"] += 1
            return False

    def _hit(self, frame, candidate, now, off):
        c = frame.channel
        fe = float(frame.frequency_error)
        d = self.dwell
        with self.lock:
            a = self.agg
            a["hit"][c] += 1
            a["ferr"][c] += fe
            a["ferr2"][c] += fe * fe
            if abs(fe) > a["ferr_max"][c]:
                a["ferr_max"][c] = abs(fe)
            if d is not None and d.wide:
                a["wide"][c] += 1
            if off is not None:
                a["slot"][c] += off
                if abs(off) > a["slot_max"][c]:
                    a["slot_max"][c] = abs(off)
        if d is None or not d.raw:
            return
        d.c = c
        d.fe = fe
        at = getattr(candidate, "index", None)     # sample position of the sync word
        if at is None or getattr(getattr(self.rx, "_demodulator", None), "sample_count",
                                 None) is None:
            at = self._pos_of(d, now)
        d.at = at
        self._finish(d, "hit")

    def _miss(self, deadline):
        d = self.dwell
        rx = self.rx
        key = rx._expected
        c = key[1]
        rec = {"type": "miss", "t": round(time.time() - (time.monotonic() - deadline), 2),
               "chan": c, "mhz": round(rx.frequencies[c] / 1e6, 3),
               "tuned_off": int(rx.frequency - rx.frequencies[c]),
               "wide": bool(d.wide) if d is not None else None,
               "learned": bool(d.learned) if d is not None else None}
        with self.lock:
            self.agg["miss"][c] += 1
        if d is not None and d.raw:
            d.c = c
            d.deadline = deadline
            d.rec = rec
            if self._finish(d, "miss"):
                return
            rec["skipped"] = True
        with self.lock:
            if len(self.misses) < 20000:
                self.misses.append(rec)

    # ------------------------------------------------ measuring (worker thread)
    def _work(self):
        while not self._stop.is_set() or not self.queue.empty():
            try:
                d = self.queue.get(timeout=0.5)
            except queue.Empty:
                continue
            try:
                self._process(d)
            finally:
                self.queue.task_done()

    def _process(self, d):
        t0 = time.thread_time()
        try:
            if d.kind == "hit":
                self._measure_hit(d)
            else:
                self._measure_miss(d)
        except Exception as e:
            self._fail(e)
            if d.kind == "miss":
                with self.lock:
                    self.misses.append(d.rec)
        d.raw = d.cp = None
        with self.lock:
            self.sys["cpu"] += time.thread_time() - t0

    def _pos_of(self, d, t):
        """Sample position of a time, from the newest block of the dwell."""
        if not d.raw:
            return 0
        return d.pos[-1] + len(d.raw[-1]) // 2 - (d.ends[-1] - t) * self.fs

    def _block_n(self, d, j):
        return len(d.raw[j]) // 2

    def _power(self, d, j):
        """Chunk powers of block j (cached). Counts clipped samples on scanned dwells."""
        cp = d.cp.get(j)
        if cp is None:
            np = self.np
            u = np.frombuffer(d.raw[j], dtype=np.uint8)
            m = (u.size // (2 * CHUNK)) * CHUNK
            f = u[:2 * m].astype(np.float32)
            f -= 127.5
            f *= f
            cp = d.cp[j] = f.reshape(-1, 2 * CHUNK).sum(axis=1) / CHUNK
            if d.scan:
                d.clip += int(np.count_nonzero(u == 0)) + int(np.count_nonzero(u == 255))
                d.samples += u.size
        return cp

    def _chunks(self, d, blocks):
        """Chunk powers of the given blocks with the sample position of each chunk's centre."""
        np = self.np
        cps, pcs = [], []
        for j in blocks:
            cp = self._power(d, j)
            cps.append(cp)
            pcs.append(d.pos[j] + (np.arange(cp.size) + 0.5) * CHUNK)
        if not cps:
            return None, None
        return np.concatenate(cps), np.concatenate(pcs)

    def _overlapping(self, d, p0, p1):
        return [j for j in range(len(d.raw))
                if d.pos[j] + self._block_n(d, j) > p0 and d.pos[j] < p1]

    def _levels(self, d, p0, p1):
        """Noise (median chunk), strongest chunk in [p0, p1], its position, and the
        strongest chunk elsewhere (None unless the whole dwell is scanned)."""
        np = self.np
        quiet_from = d.start_pos + SETTLE * self.fs
        if d.scan:
            blocks = list(range(len(d.raw)))
        else:
            inwin = self._overlapping(d, p0, p1)
            rest = [j for j in range(len(d.raw)) if d.pos[j] >= quiet_from and j not in inwin]
            if len(rest) > NOISE_BLOCKS:
                step = len(rest) / float(NOISE_BLOCKS)
                rest = [rest[int(k * step)] for k in range(NOISE_BLOCKS)]
            blocks = sorted(set(inwin) | set(rest))
        cp, pc = self._chunks(d, blocks)
        if cp is None:
            return None
        win = (pc >= p0) & (pc <= p1)
        quiet = pc >= quiet_from
        ref = quiet & ~win
        if int(ref.sum()) < 8:
            ref = quiet if int(quiet.sum()) >= 8 else np.ones(cp.size, dtype=bool)
        noise = float(np.median(cp[ref]))
        peak = p_peak = None
        if win.any():
            idx = np.flatnonzero(win)
            k = idx[int(np.argmax(cp[idx]))]
            peak, p_peak = float(cp[k]), float(pc[k])
        spike = None
        if d.scan:
            rest = quiet & ~win
            spike = float(cp[rest].max()) if rest.any() else noise
        return noise, peak, p_peak, spike

    def _carrier(self, d, p):
        """Rough carrier offset of a burst at sample position p, in Hz from where
        the decoder expects it."""
        np = self.np
        for j in range(len(d.raw)):
            n = self._block_n(d, j)
            if d.pos[j] <= p <= d.pos[j] + n:
                c = int(p - d.pos[j])
                a = max(0, min(n - 1024, c - 512))
                u = np.frombuffer(d.raw[j], dtype=np.uint8)[2 * a:2 * a + 2048].astype(np.float32)
                u -= 127.5
                z = u[0::2] + 1j * u[1::2]
                if z.size < 1024:
                    return None
                z = z - z.mean()
                s = np.abs(np.fft.fftshift(np.fft.fft(z * np.hanning(z.size)))) ** 2
                s = np.convolve(s, np.ones(8) / 8.0, mode="same")      # smooth over about 2 kHz
                fr = (np.arange(z.size) - z.size // 2) * (self.fs / float(z.size))
                top = float(s.max())
                if top < 4.0 * float(np.median(s)):
                    return None                                         # nothing stands out: no burst here
                sel = s >= 0.5 * top
                return float((fr[sel] * s[sel]).sum() / s[sel].sum()) - self.centre
        return None

    def _noise_spectrum(self, d):
        """Add this dwell's mid-dwell spectrum to the channel's average. Returns the strongest
        steady carrier near the packet frequency: (dB over the noise floor, kHz from the packet)."""
        np = self.np
        for j in range(len(d.raw)):
            if d.pos[j] - d.start_pos >= 1.0 * self.fs and len(d.raw[j]) >= 2 * SPEC_N:
                u = np.frombuffer(d.raw[j], dtype=np.uint8)[:2 * SPEC_N].astype(np.float32)
                u -= 127.5
                z = u[0::2] + 1j * u[1::2]
                z = (z - z.mean()) * self.window
                s = np.abs(np.fft.fftshift(np.fft.fft(z))) ** 2
                s = s.reshape(SPEC_BINS, SPEC_N // SPEC_BINS).sum(axis=1)
                width = self.fs / float(SPEC_BINS)
                rel = (np.arange(SPEC_BINS) - SPEC_BINS / 2.0 + 0.5) * width - self.centre
                near = np.abs(rel) <= INBAND
                floor = float(np.median(s)) or 1.0
                k = int(np.argmax(np.where(near, s, 0.0)))
                with self.lock:
                    if self.spec is None:
                        self.spec = np.zeros((self.nchan, SPEC_BINS))
                    self.spec[d.chan] += s
                    self.spec_n[d.chan] += 1
                return _db(float(s[k]) / floor), float(rel[k]) / 1000.0
        return None

    def _measure_hit(self, d):
        fs = self.fs
        c = d.c
        lv = self._levels(d, d.at - 0.006 * fs, d.at + 0.010 * fs)
        car = est = None
        if d.scan:
            car = self._noise_spectrum(d)
            est = self._carrier(d, d.at + 0.002 * fs)
        with self.lock:
            a = self.agg
            if lv is not None:
                noise, peak, _, spike = lv
                a["noise"][c] += _db(noise / 16256.25)
                a["noise_n"][c] += 1
                if peak is not None and noise > 0 and peak >= BURST_RATIO * noise:
                    snr = _db(peak / noise - 1.0)
                    a["snr"][c] += snr
                    a["snr_n"][c] += 1
                    if snr < a["snr_min"][c]:
                        a["snr_min"][c] = snr
                else:
                    a["snr_bad"][c] += 1       # the burst was not where the frame says: not measured
                if spike is not None and noise > 0 and _db(spike / noise) > a["spike"][c]:
                    a["spike"][c] = _db(spike / noise)
            if d.scan:
                a["scan"][c] += 1
                self.sys["clip"] += d.clip
                self.sys["samples"] += d.samples
            if est is not None:
                a["est_diff"][c] += est - d.fe
                a["est_n"][c] += 1
            if car is not None:
                a["car"][c] += car[0]
                a["car_n"][c] += 1
                if car[0] > a["car_max"][c]:
                    a["car_max"][c] = car[0]

    def _measure_miss(self, d):
        fs = self.fs
        rec = d.rec
        # the deadline as a sample position, from the newest block of the dwell
        dead_pos = self._pos_of(d, d.deadline)
        exp_pos = dead_pos - self.window_s * fs
        lv = self._levels(d, exp_pos - 0.20 * fs, dead_pos)
        car = self._noise_spectrum(d)
        if car is not None:
            rec["car_db"] = round(car[0], 1)
            rec["car_khz"] = round(car[1], 1)
        burst = False
        if lv is not None:
            noise, peak, p_peak, spike = lv
            rec["noise_dbfs"] = round(_db(noise / 16256.25), 1)
            rec["spike_db"] = round(_db(spike / noise), 1) if noise > 0 and spike else None
            if peak is not None and noise > 0:
                rec["peak_db"] = round(_db(peak / noise), 2)
                burst = rec["burst"] = bool(peak >= BURST_RATIO * noise)
                rec["peak_dt"] = round((p_peak - exp_pos) / fs, 3)
                if burst:
                    est = self._carrier(d, p_peak)
                    rec["burst_off"] = None if est is None else int(round(est))
                    rec["burst_snr"] = round(_db(max(peak / noise - 1.0, 1e-3)), 1)
        rec["rejects"] = d.rejects
        rec["jitter_ms"] = round(d.jitter * 1000.0, 1)
        rec["lag_ms"] = round(d.lag * 1000.0, 1)
        rec["dwell_s"] = round(d.deadline - d.start, 2)
        if d.samples:
            rec["clip_ppm"] = round(1e6 * d.clip / float(d.samples), 1)
        with self.lock:
            if burst:
                self.agg["miss_burst"][d.c] += 1
            self.sys["clip"] += d.clip
            self.sys["samples"] += d.samples
            if len(self.misses) < 20000:
                self.misses.append(rec)

    # ------------------------------------------------------------- flushing
    def collect(self, with_spectrum):
        """Called from the main thread: hand over what was gathered and start afresh."""
        with self.lock:
            agg, misses, sysd = self.agg, self.misses, self.sys
            spec, spec_n = self.spec, self.spec_n
            self.misses = []
            self.sys = self._new_sys()
            self._reset_agg()
            if not with_spectrum:
                self.spec, self.spec_n = spec, spec_n
        out = list(misses)
        now = round(time.time(), 1)
        period = max(time.monotonic() - sysd["since"], 1e-3)
        rnd = lambda v: [round(x, 2) for x in v]
        out.append({"type": "agg", "t": now, "hit": agg["hit"], "miss": agg["miss"],
                    "miss_burst": agg["miss_burst"], "wide": agg["wide"],
                    "ferr": rnd(agg["ferr"]), "ferr2": [round(x, 0) for x in agg["ferr2"]],
                    "ferr_max": rnd(agg["ferr_max"]), "snr": rnd(agg["snr"]),
                    "snr_n": agg["snr_n"], "snr_bad": agg["snr_bad"],
                    "snr_min": rnd(agg["snr_min"]), "noise": rnd(agg["noise"]),
                    "noise_n": agg["noise_n"], "est_diff": rnd(agg["est_diff"]),
                    "est_n": agg["est_n"], "slot": [round(x, 4) for x in agg["slot"]],
                    "slot_max": [round(x, 3) for x in agg["slot_max"]],
                    "spike": rnd(agg["spike"]), "scan": agg["scan"],
                    "car": rnd(agg["car"]), "car_n": agg["car_n"],
                    "car_max": rnd(agg["car_max"])})
        self.last_cost = 100.0 * (sysd["cpu"] + sysd["hook"]) / period
        out.append({"type": "sys", "t": now, "blocks": sysd["blocks"],
                    "jitter_ms": round(sysd["jitter"] * 1000.0, 1),
                    "lag_ms": round(sysd["lag"] * 1000.0, 1),
                    "clip_ppm": round(1e6 * sysd["clip"] / float(sysd["samples"]), 2)
                    if sysd["samples"] else 0.0,
                    "rej": sysd["rej"], "resync": sysd["resync"], "errors": self.errors,
                    "last_error": self.last_error, "disabled": self.disabled,
                    "mode": self.mode, "version": VERSION, "period_s": round(period, 1),
                    "cpu_ms": round(sysd["cpu"] * 1000.0, 1),
                    "hook_ms": round(sysd["hook"] * 1000.0, 1),
                    "cost_pct": round(self.last_cost, 3), "skipped": sysd["skipped"]})
        if with_spectrum:
            rx = self.rx
            learned = {}
            for _ in range(3):
                try:
                    learned = dict(rx.learned)
                    break
                except RuntimeError:
                    continue
            out.append({"type": "learned", "t": now, "global": round(float(rx.offset), 0),
                        "off": {str(k[1]): round(float(v), 0) for k, v in learned.items()}})
            if spec is not None:
                rows = {}
                for c in range(self.nchan):
                    if spec_n[c]:
                        row = spec[c] / spec_n[c]
                        med = float(self.np.median(row)) or 1.0
                        rows[str(c)] = [round(_db(float(x) / med), 1) for x in row]
                out.append({"type": "spec", "t": now, "bin_khz": round(self.fs / SPEC_BINS / 1e3, 2),
                            "centre_khz": round(self.centre / 1e3, 2),
                            "n": spec_n, "db_over_floor": rows})
        return out


class Machine(object):
    """How busy this computer is, for the log: one small reading per archive record.
    Linux only (/proc and /sys); on anything else, or if a file is missing, that
    value is simply left out."""

    def __init__(self, folder="/"):
        self.folder = folder
        self.cpu = self._cpu()
        self.own = self._own()
        self.when = time.monotonic()

    @staticmethod
    def _cpu():
        try:
            with open("/proc/stat") as f:
                v = [float(x) for x in f.readline().split()[1:9]]
            return sum(v), v[3] + v[4]                  # all time, idle + waiting for disk
        except Exception:
            return None

    @staticmethod
    def _own():
        try:
            t = os.times()
            return t[0] + t[1]
        except Exception:
            return None

    @staticmethod
    def temperature():
        """Hottest CPU temperature the system reports, in degrees C, or None."""
        import glob
        best = None
        for pattern in ("/sys/class/thermal/thermal_zone*/temp",
                        "/sys/class/hwmon/hwmon*/temp*_input"):
            for path in glob.glob(pattern):
                try:
                    with open(path) as f:
                        t = float(f.read().strip()) / 1000.0
                except Exception:
                    continue
                if 0.0 < t < 150.0 and (best is None or t > best):
                    best = t
        return best

    @staticmethod
    def memory():
        """(total MB, available MB) or None."""
        try:
            got = {}
            with open("/proc/meminfo") as f:
                for line in f:
                    k, _, rest = line.partition(":")
                    if k in ("MemTotal", "MemAvailable"):
                        got[k] = float(rest.split()[0]) / 1024.0
            return got["MemTotal"], got["MemAvailable"]
        except Exception:
            return None

    def read(self):
        """A dict for the log; the CPU figures are averages since the last call."""
        out = {}
        now = time.monotonic()
        period = max(now - self.when, 1e-3)
        cpu = self._cpu()
        if cpu and self.cpu and cpu[0] > self.cpu[0]:
            out["cpu"] = round(100.0 * (1.0 - (cpu[1] - self.cpu[1]) / (cpu[0] - self.cpu[0])), 1)
        own = self._own()
        if own is not None and self.own is not None:
            out["wx_cpu"] = round(100.0 * (own - self.own) / period, 1)    # percent of ONE core
        self.cpu, self.own, self.when = cpu, own, now
        try:
            out["load"] = [round(x, 2) for x in os.getloadavg()]
            out["cores"] = os.cpu_count()
        except Exception:
            pass
        mem = self.memory()
        if mem:
            out["mem_total"], out["mem_avail"] = round(mem[0]), round(mem[1])
        try:
            with open("/proc/self/status") as f:
                for line in f:
                    if line.startswith("VmRSS:"):
                        out["wx_rss"] = round(float(line.split()[1]) / 1024.0)
                        break
        except Exception:
            pass
        t = self.temperature()
        if t is not None:
            out["temp"] = round(t, 1)
        try:
            import shutil
            d = shutil.disk_usage(self.folder)
            out["disk_used"] = round(100.0 * d.used / d.total, 1)
        except Exception:
            pass
        return out


def _truthy(value, default=True):
    if value is None:
        return default
    return str(value).strip().lower() in ("1", "true", "yes", "on")


class RxProbe(StdService):
    """WeeWX service: attach the probe to the running rtldavis receiver."""

    def __init__(self, engine, config_dict):
        super(RxProbe, self).__init__(engine, config_dict)
        conf = config_dict.get("RxProbe", {})
        self.file = conf.get("file") or self._default_file(config_dict)
        self.max_bytes = int(float(conf.get("max_mb", 60)) * 1024 * 1024)
        self.budget = float(conf.get("cpu_budget", 5))
        mode = str(conf.get("mode", "light")).strip().lower()
        self.core = None
        self.last_spec = time.time()
        self.write_errors = 0
        self.over = 0
        self.told = False
        if not _truthy(conf.get("enabled"), True):
            log.info("rxprobe: switched off in weewx.conf ([RxProbe] enabled = false)")
            return
        try:
            receiver = engine.console._radio.receiver
            module = sys.modules[type(receiver).__module__]
            problems = check_driver(module, type(receiver), receiver)
            if problems:
                raise RuntimeError("this driver version does not match the probe (%s)"
                                   % "; ".join(problems))
            self.core = RxProbeCore(receiver, mode=mode, sample=conf.get("sample", 10))
        except Exception as e:
            why = "%s: %s" % (type(e).__name__, e)
            log.error("rxprobe: NOT attached, receiver untouched: %s", why)
            self._write([{"type": "start", "t": round(time.time(), 1), "version": VERSION,
                          "attached": False, "why": why, "pid": os.getpid()}])
            return
        self._write([{"type": "start", "t": round(time.time(), 1), "version": VERSION,
                      "attached": True, "mode": self.core.mode, "budget_pct": self.budget,
                      "slot_check": "_slot_check" in self.core._orig, "pid": os.getpid(),
                      "band": getattr(receiver, "band", None),
                      "mhz": [round(f / 1e6, 3) for f in receiver.frequencies]}])
        self.machine = Machine(os.path.dirname(self.file) or "/")
        self.bind(weewx.NEW_ARCHIVE_RECORD, self.new_archive_record)
        log.info("rxprobe: attached (version %s, %s mode), writing %s",
                 VERSION, self.core.mode, self.file)

    @staticmethod
    def _default_file(config_dict):
        """rxprobe.jsonl next to the station's SQLite databases."""
        try:
            root = config_dict["DatabaseTypes"]["SQLite"]["SQLITE_ROOT"]
            folder = os.path.join(config_dict.get("WEEWX_ROOT", "/"), root)
            if os.path.isdir(folder):
                return os.path.join(folder, os.path.basename(DEFAULT_FILE))
        except Exception:
            pass
        return DEFAULT_FILE

    def _write(self, records):
        if self.write_errors >= 3:
            return
        try:
            if os.path.exists(self.file) and os.path.getsize(self.file) > self.max_bytes:
                os.replace(self.file, self.file + ".1")
            with open(self.file, "a") as f:
                for r in records:
                    f.write(json.dumps(r, separators=(",", ":")) + "\n")
            self.write_errors = 0
        except Exception as e:
            self.write_errors += 1
            log.error("rxprobe: cannot write %s: %s%s", self.file, e,
                      " - giving up writing" if self.write_errors >= 3 else "")

    def _budget(self):
        """Step down when the probe has cost more than its budget three periods running."""
        core = self.core
        if core.disabled:
            return
        self.over = self.over + 1 if core.last_cost > self.budget else 0
        if self.over < 3:
            return
        self.over = 0
        if core.mode == "full":
            core.mode = "light"
            log.info("rxprobe: used %.1f%% of a core, over the %.1f%% budget - now in light mode",
                     core.last_cost, self.budget)
        else:
            core.disable("over the cpu budget (%.1f%% of a core)" % core.last_cost)

    def new_archive_record(self, event):
        if self.core is None:
            return
        try:
            with_spec = time.time() - self.last_spec >= 3600
            if with_spec:
                self.last_spec = time.time()
            records = self.core.collect(with_spec)
            try:
                pc = self.machine.read()
                for r in records:
                    if r["type"] == "sys":
                        r["pc"] = pc
            except Exception:
                pass
            self._write(records)
            self._budget()
            if self.core.disabled and not self.told:
                self.told = True
                log.error("rxprobe: switched itself off (%s); receiver runs as stock",
                          self.core.last_error)
        except Exception as e:
            log.error("rxprobe: flush failed: %s: %s", type(e).__name__, e)

    def shutDown(self):
        if self.core is not None:
            try:
                self.core.stop()
                self._write(self.core.collect(True))
                self.core.disable("shutdown")
            except Exception:
                pass


# ------------------------------------------------------------------ self-test
def _burst(dsp, np, f_c, amp, phase0=0.0, dev=4800.0):
    """A Davis frame as IQ samples at f_c Hz from the tuned frequency."""
    data = bytes((0x80, 0x55, 0xA6, 0x39, 0xC5, 0x5A))    # balanced bits
    crc = dsp.crc16(data)
    payload = data + bytes([crc >> 8, crc & 0xFF])
    bits = [0, 1] * 24 + list(dsp.SYNC_WORD)
    for b in payload:
        v = dsp._REVERSED[b]
        bits += [(v >> (7 - i)) & 1 for i in range(8)]
    bits += [0, 1] * 4
    sps = int(getattr(dsp, "SYMBOL_LENGTH", 14))
    f = np.repeat(np.where(np.array(bits) == 1, dev, -dev), sps) + f_c
    ph = phase0 + 2 * np.pi * np.cumsum(f) / float(dsp.SAMPLE_RATE)
    return amp * np.exp(1j * ph), 48 * sps


def _simulate(R, dsp, np, seconds, mode, seed=7, absent=(), offtune=()):
    """Run the real receiver on a simulated station. mode None = no probe.
    Returns (core, frames, receiver cpu seconds, records)."""
    fs = float(R.SAMPLE_RATE)
    n = 8192
    rng = np.random.default_rng(seed)
    rx = R.Receiver("US", [0])
    t = 1000.0
    rx.start(t)
    core = RxProbeCore(rx, np, mode=mode) if mode else None
    freqs, pattern = rx.frequencies, rx.pattern
    slot = 0
    t_iss = t + 0.7
    end = t + seconds
    carry = np.zeros(0, dtype=complex)
    frames = 0
    cpu = 0.0
    out = []
    while t < end:
        z = 4.0 * (rng.normal(size=n) + 1j * rng.normal(size=n))
        if carry.size:
            k = min(carry.size, n)
            z[:k] += carry[:k]
            carry = carry[k:]
        start = t
        t += n / fs
        while t_iss < t:
            c = pattern[slot % len(pattern)]
            if rx.channel == c and slot not in absent:
                off = 2500.0 + 30 * c + (45000.0 if slot in offtune else 0.0)
                b, s0 = _burst(dsp, np, freqs[c] - fs / 4.0 + off - rx.frequency, 20.0,
                               phase0=float(rng.uniform(0, 6.28)))
                st = max(0, int((t_iss - start) * fs) - s0)
                k = min(b.size, n - st)
                if k > 0:
                    z[st:st + k] += b[:k]
                if k < b.size:
                    carry = b[max(k, 0):]
            slot += 1
            t_iss += R.BASE_PERIOD * (1 + 15e-6)
        raw = np.empty(2 * n, dtype=np.uint8)
        raw[0::2] = np.clip(np.round(z.real + 127.4), 0, 255)
        raw[1::2] = np.clip(np.round(z.imag + 127.4), 0, 255)
        raw = raw.tobytes()
        c0 = time.thread_time()
        got = rx.feed(raw, t)
        cpu += time.thread_time() - c0
        frames += len(got)
    if core is not None:
        core.drain()
        out = core.collect(True)
        core.stop()
        core.disable("selftest")
    return core, rx, frames, cpu, out


def selftest(bench=True, seconds=60):
    """Check the probe against the driver installed on THIS machine and measure
    what it costs here. No dongle, WeeWX is not touched."""
    import importlib
    import numpy as np
    R = importlib.import_module("user.rtldavis_receiver")
    dsp = importlib.import_module("user.rtldavis_dsp")
    problems = check_driver(R, R.Receiver, R.Receiver("US", [0]))
    if problems:
        raise SystemExit("SELFTEST FAILED: this driver does not match the probe:\n  "
                         + "\n  ".join(problems))
    have_slot = hasattr(R.Receiver, "_slot_check")
    print("driver check ok (%s)" % ("with slot check" if have_slot else "stock, no slot check"))
    m = Machine()
    time.sleep(0.2)
    json.dumps(m.read())
    for name in ("crc16", "_REVERSED", "SYNC_WORD"):
        if not hasattr(dsp, name):
            raise SystemExit("SELFTEST FAILED: cannot build a test signal: rtldavis_dsp.%s is "
                             "missing" % name)

    # 1. measurements against a simulated station: two packets not sent, one sent 45 kHz off
    core, rx, frames, _, out = _simulate(R, dsp, np, 45, "full", absent=(6, 11), offtune=(9,))
    if core.errors or core.last_error not in ("", "selftest"):
        raise SystemExit("SELFTEST FAILED: probe error: %s" % core.last_error)
    for name in ("feed", "_accept", "_timeout", "_slot_check"):
        if name in rx.__dict__:
            raise SystemExit("SELFTEST FAILED: hook %s was not removed" % name)
    agg = [r for r in out if r["type"] == "agg"][-1]
    miss = [r for r in out if r["type"] == "miss"]
    hits = sum(agg["hit"])
    if hits != frames or hits < 10:
        raise SystemExit("SELFTEST FAILED: probe counted %d packets, receiver returned %d"
                         % (hits, frames))
    snr = sum(agg["snr"]) / max(1, sum(agg["snr_n"]))
    if sum(agg["snr_n"]) != hits or not 9.0 < snr < 13.5:
        raise SystemExit("SELFTEST FAILED: signal strength %.1f dB over %d of %d packets, "
                         "expected about 11 dB on all" % (snr, sum(agg["snr_n"]), hits))
    noise = sum(agg["noise"]) / max(1, sum(agg["noise_n"]))
    if not -30.0 < noise < -24.0:
        raise SystemExit("SELFTEST FAILED: noise level %.1f dBFS, expected about -27" % noise)
    est = sum(agg["est_diff"]) / max(1, sum(agg["est_n"]))
    if sum(agg["est_n"]) < hits // 2 or abs(est) > 2500.0:
        raise SystemExit("SELFTEST FAILED: carrier estimate is %.0f Hz from the driver's" % est)
    empty = [r for r in miss if not r.get("burst")]
    off = [r for r in miss if r.get("burst")]
    if len(miss) != 3 or len(empty) != 2 or len(off) != 1:
        raise SystemExit("SELFTEST FAILED: expected 2 empty misses and 1 off-frequency miss, "
                         "got %s" % [(r.get("burst"), r.get("burst_off")) for r in miss])
    if off[0].get("burst_off") is None or abs(off[0]["burst_off"] - 45000) > 5000:
        raise SystemExit("SELFTEST FAILED: off-frequency burst measured at %r Hz, expected "
                         "about 45000" % off[0].get("burst_off"))
    print("measurements ok: %d packets at %.1f dB, noise %.1f dBFS, 3 test misses classified"
          % (hits, snr, noise))

    # 2. light mode must count the same packets and measure the same strength
    core, rx, frames, _, out = _simulate(R, dsp, np, 45, "light", absent=(6, 11), offtune=(9,))
    agg = [r for r in out if r["type"] == "agg"][-1]
    lsnr = sum(agg["snr"]) / max(1, sum(agg["snr_n"]))
    if core.errors or sum(agg["hit"]) != frames or abs(lsnr - snr) > 0.5 \
            or len([r for r in out if r["type"] == "miss"]) != 3:
        raise SystemExit("SELFTEST FAILED: light mode differs: %d packets, %.1f dB (%s)"
                         % (sum(agg["hit"]), lsnr, core.last_error))
    print("light mode ok: same packets, %.1f dB" % lsnr)

    # 3. what it costs on this machine
    if bench:
        _, _, f0, base, _ = _simulate(R, dsp, np, seconds, None)
        line = "receiver alone: %.1f%% of one core" % (100.0 * base / seconds)
        for mode in ("light", "full"):
            core, _, f1, _, out = _simulate(R, dsp, np, seconds, mode)
            s = [r for r in out if r["type"] == "sys"][-1]
            cost = (s["cpu_ms"] + s["hook_ms"]) / 10.0 / seconds
            if f1 != f0:
                raise SystemExit("SELFTEST FAILED: with the probe (%s) the receiver decoded %d "
                                 "packets, without it %d" % (mode, f1, f0))
            line += " | probe %s: +%.2f%%" % (mode, cost)
        print(line)
    print("SELFTEST OK (rxprobe %s against this machine's rtldavis driver)" % VERSION)


if __name__ == "__main__":
    args = sys.argv[1:]
    if "--bin" in args:
        sys.path.insert(0, args[args.index("--bin") + 1])
    selftest(bench="--no-bench" not in args)
