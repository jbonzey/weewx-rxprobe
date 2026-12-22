# rxprobe - reception diagnostics for weewx-rtldavis

An add-on for the Python [weewx-rtldavis](https://github.com/weewx-packages/weewx-rtldavis)
driver that shows **why** packets are missed, not just how many.

The driver reports one number, `rxCheckPercent`. rxprobe looks at the radio samples the
receiver has already read and records, for each of the hop frequencies:

- the signal strength of every received packet
- the noise level
- for every missed packet: whether a burst was there, how strong, and how far off frequency
  (a weak signal, nothing at all, or a collision with another device)
- bursts from other devices, steady carriers, ADC overload
- receiver timing hiccups and backlog, and the frequency offsets the driver has learned
- how busy the computer is (CPU, memory, temperature, WeeWX's own use), so a missed packet
  can be told apart from a busy machine

`rx_report.py` turns the log into one self-contained web page: status tiles, every
frequency against a baseline you set, a trend, a time/frequency map, the computer's CPU,
memory and receiver backlog over time, and the list of missed packets with their cause.
Views from one hour to 30 days.

It was written to find out why a station that sat at 100 % most of the day dropped packets
in cold or wet weather. The answer was the antenna position: a handful of frequencies were
received by reflection only, 10 to 20 dB down, and drifted in and out of failure. Moving the
antenna a few feet fixed it. None of that was visible in `rxCheckPercent`.

## What the page looks like

A real day from the author's station (Vantage Pro2, US band, Intel NUC, probe in full mode).
Three packets were missed in 24 hours; the probe shows all three were collisions with
another device, not weak signal.

![Status tiles and the signal on every frequency](docs/overview.png)

![Signal over time, and the time/frequency map](docs/over-time.png)

![The computer's load and receiver backlog, and the missed packets with their cause](docs/pc-and-misses.png)

## Requirements

- WeeWX 5 with the Python rtldavis driver (0.22 or later). Not the older Go-based receiver.
- Nothing else. The probe needs numpy, which the driver already requires. The report uses
  the Python standard library only.

Tested so far:

- In daily use since December 2026 on WeeWX 5.5.2 with weewx-rtldavis 0.23.0 (US band,
  RTL-SDR Blog V4 dongle, Intel NUC running Ubuntu).
- The built-in self-test passes against the stock driver releases 0.22.2 and 0.23.0.
- Install and uninstall with `weectl extension` checked on a second WeeWX 5 machine.

Only the US band and one transmitter have been tried. Reports from other setups
(EU/AU band, several transmitters, a Raspberry Pi) are welcome as GitHub issues.

## Install

    sudo weectl extension install https://github.com/jbonzey/weewx-rxprobe/archive/main.zip
    sudo systemctl restart weewx

(`sudo` is for a WeeWX installed from the Debian/Ubuntu or RPM package. If you installed
WeeWX with pip, run `weectl` from its virtual environment as your own user, without sudo.)

The installer adds `user.rxprobe.RxProbe` to `data_services` and this section to weewx.conf:

    [RxProbe]
        mode = light

After the restart the log says either

    rxprobe: attached (version 2.1, light mode), writing /var/lib/weewx/rxprobe.jsonl

or `rxprobe: NOT attached, receiver untouched: <reason>`.

Check it against your driver and see what it costs on your machine first, if you like
(no dongle needed, WeeWX is not touched; takes about a minute):

    python3 /etc/weewx/bin/user/rxprobe.py --bin /etc/weewx/bin

(For a pip install the folder is `~/weewx-data/bin` instead of `/etc/weewx/bin`, here and
below.)

    receiver alone: 5.4% of one core | probe light: +0.08% | probe full: +0.39%
    SELFTEST OK (rxprobe 2.1 against this machine's rtldavis driver)

## See the page

    python3 /etc/weewx/bin/user/rx_report.py --hours 24 --out reception.html

Open `reception.html` in any browser. Once reception is as good as you can get it, save
that as the baseline the page compares against:

    sudo python3 /etc/weewx/bin/user/rx_report.py --set-baseline 12

The page needs no web server; it is one file you can open anywhere. If the station's
computer already runs a web server with PHP, a small page like this builds it fresh on every
visit, with buttons for 1 hour to 30 days (save it as, for example, `reception.php`):

```php
<?php
// Reception Monitor: builds the rxprobe page on every visit.
header('Content-Type: text/html; charset=utf-8');
header('Cache-Control: no-store, no-cache, must-revalidate');
$h = isset($_GET['h']) ? max(1, min(720, (int)$_GET['h'])) : 24;
passthru('python3 /etc/weewx/bin/user/rx_report.py --links --hours ' . $h);
```

Building the page takes well under a second for a day and a few seconds for 30 days.

## Options ([RxProbe] in weewx.conf)

| Option | Default | Meaning |
|---|---|---|
| `mode` | `light` | `light` or `full`, see below |
| `file` | `rxprobe.jsonl` next to the station database | the log |
| `max_mb` | `60` | size at which the log is rotated to `.1` (about 1.8 MB a day; 60 keeps over a month) |
| `cpu_budget` | `5` | percent of one core; above it for three archive periods the probe steps down |
| `sample` | `10` | light mode: every Nth packet gets the full scan |
| `enabled` | `true` | `false` switches it off without uninstalling |

**light** measures the strength of every packet and analyses every missed packet in full.
The expensive scan of the whole 2.5 s between packets (bursts from other devices that did
not hit a packet, overload, the noise spectrum) is done on every Nth packet only.
**full** does that scan for every packet. Use it on a PC, or for a troubleshooting session.

## How it stays out of the receiver's way

- The driver files are not edited. At start-up the probe wraps three methods of the running
  receiver object (`feed`, `_accept`, `_timeout`) in memory.
- Before attaching it checks that those methods and the constants it uses look as expected.
  If not, for example after a driver upgrade, it does not attach and says why.
- In the radio thread it only keeps references to sample blocks the driver has read anyway
  and counts packets. All arithmetic runs in a separate thread, once per packet.
- Nothing is logged per packet. Results are written once per archive record.
- It times its own work and steps down (full -> light -> off) when over budget.
- Every hook is wrapped in try/except; after 25 errors the probe removes its hooks.

## Limits

- It depends on driver internals. A new driver release may need a matching rxprobe release;
  until then it reports "not attached" and the receiver runs as stock. A small observer hook
  in the driver would remove this dependency.
- Signal strength is the packet's power over the noise in the full sampled bandwidth, in dB.
  It is a relative number for comparing frequencies and antenna positions, not a calibrated
  measurement. Packets stop decoding at roughly 5 dB on this scale.
- One transmitter has been tested. With several, numbers are per frequency, not per
  transmitter.

## Remove

    sudo weectl extension uninstall rxprobe
    sudo systemctl restart weewx

The log (`rxprobe.jsonl`) and any baseline file are left in place; delete them by hand if
you no longer want them.

## Licence

GPLv3, the same as weewx-rtldavis. See `LICENSE`.
