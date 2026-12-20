#!/usr/bin/env python3
"""Measure LAN connections (Ethernet, MoCA, Wi-Fi, ...) from one client and compare them.

Also catalogs short sequential drive and share speed tests.

Run with no arguments for an interactive menu, or use the run / list / compare
and drive subcommands from scripts.
"""

import argparse
from concurrent.futures import ThreadPoolExecutor
from concurrent.futures import TimeoutError as FutureTimeout
from datetime import datetime
from ipaddress import IPv4Address
import json
import math
import os
from pathlib import Path
import re
import shutil
import statistics
import subprocess
import sys


WARMUP = 3
MIN_SECONDS = 10
DEFAULT_SECONDS = 15
PING_INTERVAL = 0.2
IDLE_PINGS = 50
UDP_RATE = "25M"
UDP_SECONDS = 10
GIGABIT_CAP_MBPS = 930

# (name, iperf3 flags, JSON suffix, latency phase measured during the test or None)
TESTS = (
    ("Up, 1 stream", (), "", None),
    ("Down, 1 stream", ("-R",), "", None),
    ("Up, 4 streams", ("-P", "4"), "", "upload"),
    ("Down, 4 streams", ("-P", "4", "-R"), "", "download"),
    ("Up, simultaneous", ("--bidir",), "", "bidir"),
    ("Down, simultaneous", ("--bidir",), "_bidir_reverse", "bidir"),
)
LATENCY_PHASES = (
    ("idle", "Idle"),
    ("download", "During download"),
    ("upload", "During upload"),
    ("bidir", "During up+down"),
)
LOADED_PHASES = ("download", "upload", "bidir")

# Real-life load: traffic capped at the internet plan speed instead of as fast as possible.
DEFAULT_INTERNET_MBPS = 1000
STREAM_RATE = "40M"  # High-bitrate 4K stream, such as an Apple TV playing a 4K HDR film
STREAM_SECONDS = 30
# (name, streams, bidirectional, latency phase)
REAL_TESTS = (
    ("Down at plan speed", 4, False, "download"),
    ("Up+down at plan speed", 2, True, "bidir"),
)
REAL_LATENCY_PHASES = (
    ("download", "During plan-speed download"),
    ("bidir", "During plan-speed up+down"),
)

# Grade thresholds: (good below, fair below); anything else is poor.
GRADES = {
    "added_latency": (5, 30),
    "jitter": (2, 10),
    "udp_loss": (0.1, 1),
}

SCRIPT_DIR = Path(__file__).resolve().parent
RESULTS_DIR = SCRIPT_DIR / "results"
SETTINGS_PATH = RESULTS_DIR / "settings.json"
LEGACY_FILES = {"ethernet": "Ethernet", "moca": "MoCA"}
SETUP_HINTS = {
    "ethernet": "Connect the Mac to the switch with a cable. Consider turning Wi-Fi off.",
    "moca": "Connect through the MoCA adapter pair. Consider turning Wi-Fi off.",
    "wifi": "Unplug the Ethernet cable from the Mac and make sure Wi-Fi is on.",
}


# --------------------------------------------------------------------------- measurement


def ping(host, count, interval=PING_INTERVAL):
    """Ping host and summarize round-trip times from every reply."""
    result = subprocess.run(
        ["ping", "-n", "-i", str(interval), "-c", str(count), host],
        capture_output=True,
        text=True,
        timeout=count * interval + 20,
        env={**os.environ, "LC_ALL": "C"},
    )
    loss = re.search(r"([\d.]+)%\s+packet loss", result.stdout)
    if not loss:
        raise RuntimeError(result.stderr.strip() or "Could not read the ping summary.")
    times = [float(t) for t in re.findall(r"time=([\d.]+)\s*ms", result.stdout)]
    stats = {"loss_pct": float(loss[1]), "avg_ms": None, "median_ms": None,
             "p95_ms": None, "max_ms": None, "jitter_ms": None}
    if times:
        ordered = sorted(times)
        stats.update(
            avg_ms=statistics.mean(times),
            median_ms=statistics.median(times),
            p95_ms=ordered[max(0, math.ceil(0.95 * len(ordered)) - 1)],
            max_ms=ordered[-1],
            # Jitter: mean change between consecutive replies.
            jitter_ms=statistics.mean(abs(b - a) for a, b in zip(times, times[1:])) if len(times) > 1 else 0.0,
        )
    return stats


def iperf(host, seconds, flags, warmup=WARMUP):
    command = ["iperf3", "-c", host, "-t", str(seconds), "-J", *flags]
    if warmup:
        command[5:5] = ["-O", str(warmup)]
    try:
        result = subprocess.run(command, capture_output=True, text=True, timeout=seconds + warmup + 25)
    except subprocess.TimeoutExpired as exc:
        raise RuntimeError(f"iperf3 did not finish. Is iperf3 -s running on {host}, port 5201?") from exc
    try:
        output = json.loads(result.stdout)
    except json.JSONDecodeError as exc:
        raise RuntimeError(result.stderr.strip() or "Could not read iperf3 output.") from exc
    if result.returncode or "error" in output:
        raise RuntimeError(output.get("error") or result.stderr.strip() or "iperf3 failed.")
    return output["end"]


def iperf_with_ping(host, seconds, flags):
    """Run an iperf3 test and ping the server while it carries traffic."""
    with ThreadPoolExecutor(max_workers=1) as pool:
        transfer = pool.submit(iperf, host, seconds, flags)
        try:
            transfer.result(timeout=WARMUP + 1)
        except FutureTimeout:
            latency = ping(host, int((seconds - 2) / PING_INTERVAL))
        else:
            raise RuntimeError("The throughput test ended before ping could start.")
        return transfer.result(), latency


def throughput(end, suffix):
    received = end["sum_received" + suffix]
    sent = end.get("sum_sent" + suffix, {})
    return {
        "mbps": received["bits_per_second"] / 1_000_000,
        "retransmits": sent.get("retransmits"),
    }


def udp(host, reverse, rate=UDP_RATE, seconds=UDP_SECONDS):
    # 1400-byte datagrams fit a standard 1500-byte MTU, so no IP fragmentation skews the loss.
    flags = ["-u", "-b", rate, "-l", "1400"] + (["-R"] if reverse else [])
    end = iperf(host, seconds, flags, warmup=0)
    received = end.get("sum_received") or end["sum"]
    return {"loss_pct": float(received["lost_percent"]), "jitter_ms": float(received["jitter_ms"])}


class Cancelled(Exception):
    """Raised between tests when a run is cancelled; nothing is saved."""


def check_cancel(cancel):
    if cancel is not None and cancel.is_set():
        raise Cancelled("Test cancelled. Nothing was saved.")


def estimate_seconds(seconds, repeats=1, internet_mbps=None):
    """Rough duration of a run, for progress estimates."""
    per_pass = IDLE_PINGS * PING_INTERVAL + 5 * (seconds + WARMUP + 2) + 2 * (UDP_SECONDS + 2)
    if internet_mbps:
        per_pass += len(REAL_TESTS) * (seconds + WARMUP + 2) + STREAM_SECONDS + 2
    return repeats * per_pass


def measure_real(host, seconds, internet_mbps, log=print, cancel=None):
    """Traffic a household actually makes: downloads at the plan speed and a 4K stream."""
    results = {"tcp": {}, "latency": {}, "udp": {}}
    for name, streams, bidir, phase in REAL_TESTS:
        check_cancel(cancel)
        log(f"  {name} ({internet_mbps:g} Mbps), with ping...")
        # iperf3 applies -b to each stream (and to each direction with --bidir).
        flags = ["-P", str(streams), "-b", f"{internet_mbps / streams:g}M"]
        flags.append("--bidir" if bidir else "-R")
        end, results["latency"][phase] = iperf_with_ping(host, seconds, flags)
        if bidir:
            results["tcp"][name + ", up"] = throughput(end, "")
            results["tcp"][name + ", down"] = throughput(end, "_bidir_reverse")
        else:
            results["tcp"][name] = throughput(end, "")
    check_cancel(cancel)
    log(f"  4K stream, UDP {STREAM_RATE}bps down for {STREAM_SECONDS} s...")
    results["udp"]["stream"] = udp(host, True, STREAM_RATE, STREAM_SECONDS)
    return results


def real_tcp_names():
    for name, _, bidir, _ in REAL_TESTS:
        yield from ((name + ", up", name + ", down") if bidir else (name,))


def measure_pass(host, seconds, internet_mbps=None, log=print, cancel=None):
    results = {"tcp": {}, "latency": {}, "udp": {}}
    log("  Idle ping...")
    results["latency"]["idle"] = ping(host, IDLE_PINGS)

    for name, flags, suffix, phase in TESTS[:-1]:
        check_cancel(cancel)
        if name == "Up, simultaneous":
            log("  Simultaneous upload and download, with ping...")
        else:
            log(f"  {name}{', with ping' if phase else ''}...")
        if phase:
            end, results["latency"][phase] = iperf_with_ping(host, seconds, flags)
        else:
            end = iperf(host, seconds, flags)
        results["tcp"][name] = throughput(end, suffix)
        if name == "Up, simultaneous":
            name, _, suffix, _ = TESTS[-1]
            results["tcp"][name] = throughput(end, suffix)

    for direction, reverse in (("up", False), ("down", True)):
        check_cancel(cancel)
        log(f"  UDP {UDP_RATE}bps {direction}, packet loss and jitter...")
        results["udp"][direction] = udp(host, reverse)
    if internet_mbps:
        results["real"] = measure_real(host, seconds, internet_mbps, log, cancel)
    return results


def median_merge(passes):
    """Combine passes into one result holding the median of every number."""
    first = passes[0]
    if isinstance(first, dict):
        keys = dict.fromkeys(k for p in passes for k in p)
        return {k: median_merge([p[k] for p in passes if k in p]) for k in keys}
    numbers = [p for p in passes if isinstance(p, (int, float)) and not isinstance(p, bool)]
    if numbers and len(numbers) == len([p for p in passes if p is not None]):
        return statistics.median(numbers)
    return first


def measure(host, seconds, repeats=1, internet_mbps=None, log=print, cancel=None):
    for command in ("ping", "iperf3"):
        if not shutil.which(command):
            raise RuntimeError(f"{command} is missing. On macOS, install iperf3 with brew install iperf3.")
    log(f"Testing {host}. Keep the connection in place until the summary appears.")
    passes = []
    for number in range(1, repeats + 1):
        log(f"Pass {number} of {repeats}:")
        passes.append(measure_pass(host, seconds, internet_mbps, log, cancel))
    results = {"host": host, "seconds": seconds, "repeats": repeats, "internet_mbps": internet_mbps,
               **median_merge(passes)}
    if repeats > 1:
        results["runs"] = passes
    return results


# --------------------------------------------------------------------------- link details


def route_device(host):
    """Interface device (e.g. en0) the OS will use to reach host, or None."""
    try:
        route = subprocess.run(["route", "-n", "get", host], capture_output=True, text=True, timeout=5)
    except (OSError, subprocess.TimeoutExpired):
        return None
    match = re.search(r"interface:\s*(\S+)", route.stdout)
    return match[1] if match else None


def port_name(device):
    """Hardware port name for a device, such as 'Wi-Fi' or 'Ethernet'."""
    try:
        ports = subprocess.run(["networksetup", "-listallhardwareports"],
                               capture_output=True, text=True, timeout=5)
    except (OSError, subprocess.TimeoutExpired):
        return None
    match = re.search(rf"Hardware Port:\s*(.+)\nDevice:\s*{re.escape(device)}\s*$", ports.stdout, re.M)
    return match[1].strip() if match else None


def wired_media(device):
    try:
        output = subprocess.run(["ifconfig", device], capture_output=True, text=True, timeout=5).stdout
    except (OSError, subprocess.TimeoutExpired):
        return None
    match = re.search(r"media:\s*\S+\s*\((.+?)\)", output) or re.search(r"media:\s*(.+)", output)
    return match[1].strip() if match else None


def parse_wifi(text):
    """Pull the current Wi-Fi connection details from system_profiler SPAirPortDataType."""
    section = text.split("Current Network Information:", 1)
    if len(section) < 2:
        return None
    section = section[1].split("Other Local Wi-Fi Networks:", 1)[0]

    def field(name):
        match = re.search(rf"^\s*{re.escape(name)}:\s*(.+)$", section, re.M)
        return match[1].strip() if match else None

    info = {"phy": field("PHY Mode"), "channel": field("Channel"), "signal_dbm": None,
            "noise_dbm": None, "tx_rate_mbps": None}
    signal = re.search(r"Signal / Noise:\s*(-?\d+)\s*dBm\s*/\s*(-?\d+)\s*dBm", section)
    if signal:
        info["signal_dbm"], info["noise_dbm"] = int(signal[1]), int(signal[2])
    rate = field("Transmit Rate")
    if rate and re.match(r"[\d.]+", rate):
        info["tx_rate_mbps"] = float(re.match(r"[\d.]+", rate)[0])
    return info if any(info.values()) else None


def wifi_details():
    try:
        output = subprocess.run(["system_profiler", "SPAirPortDataType"],
                                capture_output=True, text=True, timeout=30).stdout
    except (OSError, subprocess.TimeoutExpired):
        return None
    return parse_wifi(output)


def link_details(host):
    """Describe the connection used to reach host: interface, wired speed or Wi-Fi details."""
    device = route_device(host)
    if not device:
        return {"interface": None, "is_wifi": False, "link": None, "wifi": None}
    port = port_name(device)
    is_wifi = bool(port and ("wi-fi" in port.lower() or "airport" in port.lower()))
    return {
        "interface": f"{device} ({port})" if port else device,
        "is_wifi": is_wifi,
        "link": None if is_wifi else wired_media(device),
        "wifi": wifi_details() if is_wifi else None,
    }


def link_warnings(label, link):
    warnings = []
    compact = slugify(label).replace("-", "")
    if link["interface"] is None:
        return ["Could not tell which network interface will carry the test."]
    if "wifi" in compact and not link["is_wifi"]:
        warnings.append(f"This is labelled Wi-Fi, but traffic will use {link['interface']}. Unplug the Ethernet cable.")
    if any(word in compact for word in ("ethernet", "moca", "wired")) and link["is_wifi"]:
        warnings.append(f"This is labelled as wired, but traffic will use {link['interface']}. Check the cable.")
    media = link["link"] or ""
    speed = re.search(r"(\d+)(G?)base", media)
    if speed:
        mbps = int(speed[1]) * (1000 if speed[2] else 1)
        if mbps < 1000:
            warnings.append(f"The wired link negotiated only {media}. Check the cable and ports.")
    if "half-duplex" in media:
        warnings.append(f"The wired link is half duplex ({media}). Check the cable and ports.")
    return warnings


def preflight(host, label, log=print):
    """Quick checks before a long run. Returns (link details, list of warnings)."""
    link = link_details(host)
    log(f"Traffic to {host} will use {link['interface'] or 'an unknown interface'}"
          + (f", {link['link']}" if link["link"] else "") + ".")
    if link["wifi"]:
        wifi = link["wifi"]
        log(f"Wi-Fi: {wifi.get('phy') or '?'}, channel {wifi.get('channel') or '?'}, "
              f"signal {wifi.get('signal_dbm')} dBm, noise {wifi.get('noise_dbm')} dBm, "
              f"rate {wifi.get('tx_rate_mbps')} Mbps")
    warnings = link_warnings(label, link)

    quick = ping(host, 5)
    if quick["loss_pct"] >= 100:
        raise RuntimeError(f"{host} does not answer ping. Check the address and that it is on this network.")
    try:
        iperf(host, 1, (), warmup=0)
    except RuntimeError as exc:
        raise RuntimeError(f"iperf3 -s is not reachable on {host}:5201 ({exc}).") from exc
    if not link["is_wifi"] and quick["median_ms"] and quick["median_ms"] > 1:
        warnings.append(
            f"Idle ping is {quick['median_ms']:.2f} ms, high for a wired LAN (usually under 0.5 ms). "
            "Power saving on the Mac, server, or MoCA adapters can cause this and slightly inflate results."
        )
    for warning in warnings:
        log(f"Warning: {warning}")
    return link, warnings


# --------------------------------------------------------------------------- storage


def slugify(label):
    slug = re.sub(r"[^a-z0-9]+", "-", label.lower()).strip("-")
    if not slug:
        raise ValueError("The label needs at least one letter or digit.")
    return slug


def result_path(slug):
    return RESULTS_DIR / f"{slug}.json"


def normalize(data, slug):
    """Fill in fields that results from older versions of this script lack."""
    data.setdefault("label", slug)
    if "latency" not in data:
        data["latency"] = {}
        if "idle" in data:
            data["latency"]["idle"] = data.pop("idle")
        if "loaded" in data:
            data["latency"]["bidir"] = data.pop("loaded")
    return data


def migrate_legacy():
    """Move lan-ethernet.json / lan-moca.json from the first version into results/."""
    for folder in {SCRIPT_DIR, Path.cwd()}:
        for slug, label in LEGACY_FILES.items():
            old = folder / f"lan-{slug}.json"
            new = result_path(slug)
            if old.exists() and not new.exists():
                data = json.loads(old.read_text())
                data.setdefault("label", label)
                RESULTS_DIR.mkdir(exist_ok=True)
                new.write_text(json.dumps(data, indent=2) + "\n")
                old.unlink()
                print(f"Moved {old.name} to {new.relative_to(SCRIPT_DIR)}")


def list_results():
    """Saved results as (slug, data), oldest first."""
    if not RESULTS_DIR.exists():
        return []
    results = []
    for path in RESULTS_DIR.glob("*.json"):
        if path == SETTINGS_PATH:
            continue
        try:
            data = json.loads(path.read_text())
        except (OSError, json.JSONDecodeError):
            print(f"Skipping unreadable {path.name}")
            continue
        results.append((path.stem, normalize(data, path.stem)))
    return sorted(results, key=lambda item: (item[1].get("timestamp", ""), item[0]))


def load_result(name):
    slug = slugify(name)
    path = result_path(slug)
    if not path.exists():
        raise ValueError(f"No saved result named {name!r}.")
    return normalize(json.loads(path.read_text()), slug)


def save_result(data):
    RESULTS_DIR.mkdir(exist_ok=True)
    path = result_path(slugify(data["label"]))
    path.write_text(json.dumps(data, indent=2) + "\n")
    return path


def load_settings():
    try:
        return json.loads(SETTINGS_PATH.read_text())
    except (OSError, json.JSONDecodeError):
        return {}


def save_settings(settings):
    RESULTS_DIR.mkdir(exist_ok=True)
    SETTINGS_PATH.write_text(json.dumps(settings, indent=2) + "\n")


def run_test(label, server, seconds, repeats=1, notes="", link=None, internet_mbps=None,
             log=print, cancel=None, show_table=True):
    if seconds < MIN_SECONDS:
        raise ValueError(f"Seconds must be at least {MIN_SECONDS} to allow time for the loaded ping.")
    if repeats < 1:
        raise ValueError("Repeats must be at least 1.")
    if internet_mbps is not None and internet_mbps < 0:
        raise ValueError("Internet speed can't be negative. Use 0 to skip the real-life tests.")
    host = str(IPv4Address(server))
    if link is None:
        link, _ = preflight(host, label, log)
    data = {
        "label": label,
        "timestamp": datetime.now().isoformat(timespec="seconds"),
        "interface": link["interface"],
        "link": link["link"],
        "wifi": link["wifi"],
        "notes": notes,
        **measure(host, seconds, repeats, internet_mbps or None, log, cancel),
    }
    path = save_result(data)
    if show_table:
        print()
        table([data])
    log(f"Saved {path.relative_to(SCRIPT_DIR)}")
    return data


# --------------------------------------------------------------------------- reporting


def get(result, *path):
    value = result
    for key in path:
        if not isinstance(value, dict) or value.get(key) is None:
            return None
        value = value[key]
    return value


def fmt(value, decimals):
    return "n/a" if value is None else f"{value:.{decimals}f}"


def grade(kind, value):
    if value is None:
        return ""
    good, fair = GRADES[kind]
    return "good" if value < good else "fair" if value < fair else "poor"


def delta(value, baseline):
    if value is None or not baseline:
        return ""
    change = round((value - baseline) / baseline * 100)
    return f" ({change:+d}%)" if change else ""


def summary_metrics(result):
    """The few numbers that best separate one connection from another."""
    mbps = [get(result, "tcp", name, "mbps") for name, *_ in TESTS]
    mbps = [m for m in mbps if m is not None]
    loaded_p95 = [get(result, "latency", p, "p95_ms") for p in LOADED_PHASES]
    loaded_p95 = [v for v in loaded_p95 if v is not None]
    jitter = [get(result, "latency", p, "jitter_ms") for p in LOADED_PHASES]
    jitter = [v for v in jitter if v is not None]
    idle = get(result, "latency", "idle", "median_ms")
    udp_loss = [get(result, "udp", d, "loss_pct") for d in ("up", "down")]
    udp_loss = [v for v in udp_loss if v is not None]
    worst_p95 = max(loaded_p95) if loaded_p95 else None
    real_p95 = [get(result, "real", "latency", p, "p95_ms") for p, _ in REAL_LATENCY_PHASES]
    real_p95 = [v for v in real_p95 if v is not None]
    worst_real = max(real_p95) if real_p95 else None
    return {
        "slowest": min(mbps) if mbps else None,
        "loaded_p95": worst_p95,
        "added_latency": (worst_p95 - idle) if worst_p95 is not None and idle is not None else None,
        "jitter": max(jitter) if jitter else None,
        "udp_loss": max(udp_loss) if udp_loss else None,
        "real_added": (worst_real - idle) if worst_real is not None and idle is not None else None,
        "stream_loss": get(result, "real", "udp", "stream", "loss_pct"),
    }


SUMMARY_ROWS = (
    # key, label, decimals, higher is better, grade kind
    ("slowest", "Slowest TCP test (Mbps)", 1, True, None),
    ("loaded_p95", "Worst latency under load (ms)", 2, False, None),
    ("added_latency", "Added latency under load (ms)", 2, False, "added_latency"),
    ("jitter", "Jitter under load (ms)", 2, False, "jitter"),
    ("udp_loss", "UDP packet loss (%)", 2, False, "udp_loss"),
)
# Shown only when at least one result includes the real-life tests.
REAL_SUMMARY_ROWS = (
    ("real_added", "Added latency, real-life (ms)", 2, False, "added_latency"),
    ("stream_loss", "4K stream packet loss (%)", 2, False, "udp_loss"),
)
NO_DELTA = ("udp_loss", "stream_loss")


class Printer:
    """Collects rows, then prints them with each column as wide as its longest cell."""

    def __init__(self):
        self.lines = []

    def row(self, label, values):
        self.lines.append((label, [str(v) for v in values]))

    def section(self, title):
        self.lines.append((None, title))

    def flush(self):
        rows = [cells for label, cells in self.lines if label is not None]
        widths = [max(len(row[i]) for row in rows) + 3 for i in range(len(rows[0]))]
        for label, cells in self.lines:
            if label is None:
                print()
                print(cells)
            else:
                print(f"{label:<30}" + "".join(f"{cell:>{w}}" for cell, w in zip(cells, widths)))
        self.lines = []


def summary(results, printer):
    metrics = [summary_metrics(r) for r in results]
    printer.section("Summary (first column is the baseline; * marks the best)")
    rows = SUMMARY_ROWS + (REAL_SUMMARY_ROWS if any(r.get("real") for r in results) else ())
    for key, label, decimals, higher_better, kind in rows:
        values = [m[key] for m in metrics]
        known = [v for v in values if v is not None]
        best = (max(known) if higher_better else min(known)) if len(known) > 1 else None
        cells = []
        for index, value in enumerate(values):
            cell = fmt(value, decimals)
            if index and key not in NO_DELTA:
                cell += delta(value, values[0])
            if kind and value is not None:
                cell += f" {grade(kind, value)}"
            if best is not None and value == best:
                cell += " *"
            cells.append(cell)
        printer.row(label, cells)


def tcp_rows(printer, results, names):
    for name in names:
        baseline = get(results[0], "tcp", name, "mbps")
        cells = []
        for index, result in enumerate(results):
            mbps = get(result, "tcp", name, "mbps")
            if mbps is None:
                cells.append("n/a")
                continue
            cell = f"{mbps:.1f} / {fmt(get(result, 'tcp', name, 'retransmits'), 0)}"
            cells.append(cell + (delta(mbps, baseline) if index else ""))
        printer.row(name, cells)


def latency_rows(printer, results, phases):
    for phase, title in phases:
        cells = []
        for result in results:
            stats = get(result, "latency", phase)
            if not stats:
                cells.append("n/a")
                continue
            if stats.get("median_ms") is None and stats.get("avg_ms") is not None:
                # Older results only kept the average and maximum.
                cells.append(f"avg {fmt(stats['avg_ms'], 1)}, max {fmt(stats.get('max_ms'), 1)}, "
                             f"loss {fmt(stats.get('loss_pct'), 0)}")
                continue
            cells.append(" / ".join((fmt(stats.get("median_ms"), 1), fmt(stats.get("p95_ms"), 1),
                                     fmt(stats.get("jitter_ms"), 1), fmt(stats.get("loss_pct"), 0))))
        printer.row(title, cells)


def udp_rows(printer, results, directions):
    for direction, title in directions:
        printer.row(title, [
            f"{fmt(get(r, 'udp', direction, 'loss_pct'), 2)} / {fmt(get(r, 'udp', direction, 'jitter_ms'), 2)}"
            if get(r, "udp", direction) else "n/a"
            for r in results])


def table(results):
    headings = [result["label"] for result in results]
    printer = Printer()
    printer.row("", headings)

    if len(results) > 1:
        summary(results, printer)

    printer.section("Connection")
    printer.row("Date", [(r.get("timestamp") or "n/a")[:16].replace("T", " ") for r in results])
    printer.row("Interface", [r.get("interface") or "n/a" for r in results])
    printer.row("Wired link", [r.get("link") or "-" for r in results])
    printer.row("Wi-Fi signal / noise (dBm)", [
        f"{get(r, 'wifi', 'signal_dbm')} / {get(r, 'wifi', 'noise_dbm')}" if get(r, "wifi") else "-"
        for r in results])
    printer.row("Wi-Fi channel", [get(r, "wifi", "channel") or "-" for r in results])
    printer.row("Wi-Fi link rate (Mbps)", [fmt(get(r, "wifi", "tx_rate_mbps"), 0) if get(r, "wifi") else "-"
                                           for r in results])
    printer.row("Passes (median shown)", [r.get("repeats", 1) for r in results])

    printer.section("TCP throughput (Mbps / retransmits)")
    tcp_rows(printer, results, [name for name, *_ in TESTS])

    printer.section("Latency (ms): median / 95th percentile / jitter / loss %")
    latency_rows(printer, results, LATENCY_PHASES)

    printer.section(f"UDP at {UDP_RATE}bps: loss % / jitter ms")
    udp_rows(printer, results, (("up", "Up"), ("down", "Down")))

    if any(r.get("real") for r in results):
        real = [r.get("real") or {} for r in results]
        printer.section("Real-life load: traffic capped at the internet plan speed")
        printer.row("Internet plan speed (Mbps)", [fmt(r.get("internet_mbps"), 0) if r.get("real") else "-"
                                                   for r in results])
        printer.section("Real-life TCP (Mbps / retransmits)")
        tcp_rows(printer, real, list(real_tcp_names()))
        printer.section("Real-life latency (ms): median / 95th percentile / jitter / loss %")
        latency_rows(printer, real, REAL_LATENCY_PHASES)
        printer.section(f"4K stream, UDP {STREAM_RATE}bps down: loss % / jitter ms")
        udp_rows(printer, real, (("stream", "4K stream"),))
    printer.flush()

    print()
    print("Up means Mac to server. Lower latency, jitter and loss are better.")
    for note in table_notes(results):
        print(f"Note: {note}")
    for result in results:
        if result.get("notes"):
            print(f"Notes for {result['label']}: {result['notes']}")


def table_notes(results):
    notes = []
    capped = [r for r in results if any(GIGABIT_CAP_MBPS <= (get(r, "tcp", name, "mbps") or 0) <= 1000
                                        for name, *_ in TESTS[:4])]
    if len(capped) >= 2:
        notes.append(f"{', '.join(r['label'] for r in capped)} reach the ~940 Mbps limit of gigabit Ethernet "
                     "in one-way tests, so those rows can't separate them. "
                     "Compare the simultaneous, latency and UDP rows.")
    if any("median_ms" not in (get(r, "latency", "idle") or {}) for r in results):
        notes.append("n/a values come from results saved by an older version. Run those tests again to fill them in.")
    return notes


def compare(results):
    if len(results) < 2:
        raise ValueError("Pick at least two results to compare.")
    for warning in compare_warnings(results):
        print(f"Warning: {warning}")
        print()
    table(results)


def compare_warnings(results):
    """Differences in setup that make a comparison less fair."""
    warnings = []
    if len({(r["host"], r["seconds"]) for r in results}) > 1:
        warnings.append("These runs used different servers or test durations:\n" + "\n".join(
            f"  {r['label']}: server {r['host']}, {r['seconds']} s" for r in results))
    if len({r.get("internet_mbps") for r in results if r.get("real")}) > 1:
        warnings.append("The real-life tests used different internet plan speeds:\n" + "\n".join(
            f"  {r['label']}: {r['internet_mbps']:g} Mbps" for r in results if r.get("real")))
    return warnings


def view(data):
    table([data])
    if data.get("runs"):
        print()
        print(f"Individual passes for {data['label']}:")
        passes = [{**run, "label": f"pass {n}", "repeats": 1} for n, run in enumerate(data["runs"], 1)]
        table(passes)


def print_list(results):
    if not results:
        print("No saved results yet.")
        return
    for number, (slug, data) in enumerate(results, 1):
        when = (data.get("timestamp") or "unknown date")[:16].replace("T", " ")
        interface = data.get("interface") or "?"
        print(f"{number:>3}) {data['label']:<24} {when:<17} {interface:<18} "
              f"server {data['host']}, {data['seconds']} s, {data.get('repeats', 1)} pass(es)")


# --------------------------------------------------------------------------- menu


def ask(prompt, default=None):
    suffix = f" [{default}]" if default not in (None, "") else ""
    answer = input(f"{prompt}{suffix}: ").strip()
    return answer or ("" if default is None else str(default))


def confirm(prompt, default="n"):
    return ask(f"{prompt} (y/n)", default).lower().startswith("y")


def choose_one(results, prompt="Number"):
    print_list(results)
    if not results:
        return None
    answer = ask(prompt + " (blank to cancel)")
    if not answer:
        return None
    if not answer.isdigit() or not 1 <= int(answer) <= len(results):
        raise ValueError(f"Enter a number from 1 to {len(results)}.")
    return results[int(answer) - 1]


def choose_many(results):
    print_list(results)
    if len(results) < 2:
        raise ValueError("Save at least two results before comparing.")
    print("The first one you list is the baseline the others are compared against.")
    answer = ask("Numbers to compare, e.g. 1,3,4 (or 'all')", "all")
    if answer.lower() == "all":
        return [data for _, data in results]
    picked = []
    for part in re.split(r"[,\s]+", answer):
        if not part:
            continue
        if "-" in part:
            start, _, stop = part.partition("-")
            numbers = range(int(start), int(stop) + 1)
        else:
            numbers = [int(part)]
        for number in numbers:
            if not 1 <= number <= len(results):
                raise ValueError(f"{number} is not in the list.")
            if results[number - 1][1] not in picked:
                picked.append(results[number - 1][1])
    return picked


def ask_internet_mbps(settings):
    answer = float(ask("Internet plan speed in Mbps for the real-life tests (0 to skip)",
                       f"{settings.get('internet_mbps', DEFAULT_INTERNET_MBPS):g}"))
    if answer < 0:
        raise ValueError("Internet speed can't be negative.")
    return answer


def menu_run(settings):
    print("Suggested labels: ethernet, moca, wifi (any text works, e.g. 'moca installed').")
    label = ask("Label for this test")
    if not label:
        return
    slug = slugify(label)
    if result_path(slug).exists() and not confirm(f"A result named {slug!r} exists. Replace it?"):
        return
    notes = ask("Notes (optional, e.g. 'AP in hallway, Mac in bedroom')", "")
    server = str(IPv4Address(ask("iperf3 server IPv4 address", settings.get("server"))))
    seconds = int(ask("Seconds per throughput test", settings.get("seconds", DEFAULT_SECONDS)))
    if seconds < MIN_SECONDS:
        raise ValueError(f"Seconds must be at least {MIN_SECONDS}.")
    is_wifi_label = "wifi" in slug.replace("-", "")
    repeats = int(ask("Passes to run (3 recommended for Wi-Fi)", 3 if is_wifi_label else 1))
    if repeats < 1:
        raise ValueError("Passes must be at least 1.")
    internet_mbps = ask_internet_mbps(settings)
    hint = next((text for key, text in SETUP_HINTS.items() if key in slug.replace("-", "")), None)
    if hint:
        print(f"Setup: {hint}")
    input("Press Enter when the connection is ready...")
    print("Checking the connection...")
    link, warnings = preflight(server, label)
    if warnings and not confirm("Continue anyway?"):
        return
    settings.update(server=server, seconds=seconds, internet_mbps=internet_mbps)
    save_settings(settings)
    minutes = estimate_seconds(seconds, repeats, internet_mbps) / 60
    input(f"About {minutes:.0f} minute(s). Press Enter to start (Ctrl-C to cancel)...")
    try:
        run_test(label, server, seconds, repeats, notes, link, internet_mbps)
    except KeyboardInterrupt:
        print("\nTest cancelled. Nothing was saved.")


def menu_rename_delete():
    picked = choose_one(list_results())
    if not picked:
        return
    slug, data = picked
    action = ask("r = rename, n = edit notes, d = delete", "").lower()
    if action.startswith("d"):
        if confirm(f"Delete {data['label']!r}?"):
            result_path(slug).unlink()
            print("Deleted.")
    elif action.startswith("n"):
        data["notes"] = ask("Notes", data.get("notes", ""))
        save_result(data)
        print("Saved.")
    elif action.startswith("r"):
        new_label = ask("New label")
        if not new_label:
            return
        new_slug = slugify(new_label)
        if new_slug != slug and result_path(new_slug).exists():
            raise ValueError(f"A result named {new_slug!r} already exists.")
        data["label"] = new_label
        save_result(data)
        if new_slug != slug:
            result_path(slug).unlink()
        print("Renamed.")


def menu_settings(settings):
    server = ask("Default iperf3 server IPv4 address", settings.get("server"))
    if server:
        settings["server"] = str(IPv4Address(server))
    seconds = int(ask("Default seconds per throughput test", settings.get("seconds", DEFAULT_SECONDS)))
    if seconds < MIN_SECONDS:
        raise ValueError(f"Seconds must be at least {MIN_SECONDS}.")
    settings["seconds"] = seconds
    settings["internet_mbps"] = ask_internet_mbps(settings)
    save_settings(settings)
    print("Saved.")


def menu_drive_run(settings):
    import drive_test
    print("Pick the volume to test. Share results include the network path.")
    volume = drive_test.choose_volume()
    if not volume:
        return
    label = ask("Label for this drive", volume["name"])
    if not label:
        return
    slug = slugify(label)
    if drive_test.drive_path(slug).exists() and not confirm(f"A drive result named {slug!r} exists. Replace it?"):
        return
    suggested = volume.get("suggested_enclosure") or (
        "" if volume.get("network") or volume.get("id") == "internal" else settings.get("drive_enclosure", "")
    )
    enclosure = ask("Enclosure / dock (optional, e.g. 'Sabrent EC-HD2B')", suggested)
    notes = ask("Notes (optional, e.g. 'USB-C cable, rear port')", "")
    seconds = int(ask("Seconds per write or read pass", settings.get("drive_seconds", drive_test.DEFAULT_SECONDS)))
    if seconds < drive_test.MIN_SECONDS or seconds > drive_test.MAX_SECONDS:
        raise ValueError(f"Seconds must be from {drive_test.MIN_SECONDS} to {drive_test.MAX_SECONDS}.")
    settings["drive_seconds"] = seconds
    if enclosure and enclosure != "Internal" and not volume.get("network"):
        settings["drive_enclosure"] = enclosure
    save_settings(settings)
    estimate = drive_test.estimate_seconds(seconds)
    input(f"About {estimate} seconds. Press Enter to start (Ctrl-C to cancel)...")
    try:
        drive_test.run_test(label, volume, seconds, notes, enclosure)
    except KeyboardInterrupt:
        print("\nTest cancelled. Nothing was saved.")


def menu_drive_compare():
    import drive_test
    results = drive_test.list_results()
    drive_test.print_list(results)
    if len(results) < 2:
        raise ValueError("Save at least two drive results before comparing.")
    print("The first one you list is the baseline the others are compared against.")
    answer = ask("Numbers to compare, e.g. 1,3,4 (or 'all')", "all")
    if answer.lower() == "all":
        picked = [data for _, data in results]
    else:
        picked = []
        ranked = sorted(results, key=lambda item: item[1].get("write_mbs") or 0, reverse=True)
        for part in re.split(r"[,\s]+", answer):
            if not part:
                continue
            if "-" in part:
                start, _, stop = part.partition("-")
                numbers = range(int(start), int(stop) + 1)
            else:
                numbers = [int(part)]
            for number in numbers:
                if not 1 <= number <= len(ranked):
                    raise ValueError(f"{number} is not in the list.")
                if ranked[number - 1][1] not in picked:
                    picked.append(ranked[number - 1][1])
    drive_test.compare(picked)


def menu():
    settings = load_settings()
    while True:
        results = list_results()
        print()
        print(f"LAN tester - {len(results)} saved result(s), server {settings.get('server', 'not set')}, "
              f"{settings.get('seconds', DEFAULT_SECONDS)} s")
        print(" 1) Run a new test")
        print(" 2) List saved results")
        print(" 3) Compare results")
        print(" 4) View one result")
        print(" 5) Rename / edit notes / delete a result")
        print(" 6) Settings (server, seconds, internet speed)")
        print(" 7) List volumes")
        print(" 8) Run a drive test")
        print(" 9) List drive results")
        print("10) Compare drive results")
        print(" 0) Quit")
        try:
            choice = ask("Choice")
            print()
            if choice == "1":
                menu_run(settings)
            elif choice == "2":
                print_list(results)
            elif choice == "3":
                compare(choose_many(results))
            elif choice == "4":
                picked = choose_one(results)
                if picked:
                    print()
                    view(picked[1])
            elif choice == "5":
                menu_rename_delete()
            elif choice == "6":
                menu_settings(settings)
            elif choice == "7":
                import drive_test
                drive_test.print_volumes()
            elif choice == "8":
                menu_drive_run(settings)
            elif choice == "9":
                import drive_test
                drive_test.print_list(drive_test.list_results())
            elif choice == "10":
                menu_drive_compare()
            elif choice in ("0", "q", "quit"):
                return
            else:
                print("Pick one of the listed numbers.")
        except KeyboardInterrupt:
            print("\nCancelled.")
        except EOFError:
            return
        except (OSError, RuntimeError, ValueError, KeyError, subprocess.TimeoutExpired) as exc:
            print(f"Error: {exc}")


# --------------------------------------------------------------------------- CLI


def main():
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    subcommands = parser.add_subparsers(dest="mode")
    run = subcommands.add_parser("run", help="Run and save one connection test")
    run.add_argument("label", help="Any name, e.g. ethernet, moca, wifi, 'moca installed'")
    run.add_argument("server", type=IPv4Address, help="Wired iperf3 server IPv4 address")
    run.add_argument("--seconds", type=int, default=DEFAULT_SECONDS,
                     help=f"Seconds per throughput test (default {DEFAULT_SECONDS})")
    run.add_argument("--repeat", type=int, default=1, help="Passes to run; the median is saved (default 1)")
    run.add_argument("--notes", default="", help="Free-text notes saved with the result")
    run.add_argument("--internet-mbps", type=float, default=0,
                     help="Also run real-life tests with traffic capped at this internet plan speed "
                          "(default 0: skip them)")
    subcommands.add_parser("list", help="List saved results")
    comp = subcommands.add_parser("compare", help="Compare saved results side by side")
    comp.add_argument("labels", nargs="*", help="Results to compare, baseline first (default: all)")
    show = subcommands.add_parser("view", help="Show one saved result")
    show.add_argument("label")
    subcommands.add_parser("volumes", help="List writable volumes for a drive test")
    drive = subcommands.add_parser("drive", help="Run and save one sequential drive or share test")
    drive.add_argument("label", help="Any name, e.g. 'usb 1tb', 'internal', 'film share'")
    drive.add_argument("volume", help="Volume name or mount, e.g. 'Macintosh HD', /Volumes/1tb, film")
    drive.add_argument("--seconds", type=int, default=None,
                       help="Seconds per write or read pass (default 5)")
    drive.add_argument("--notes", default="", help="Free-text notes saved with the result")
    drive.add_argument("--enclosure", default=None,
                       help="Enclosure or dock used for this test, e.g. 'Sabrent EC-HD2B'")
    subcommands.add_parser("list-drives", help="List saved drive results, fastest write first")
    drive_comp = subcommands.add_parser("compare-drives", help="Compare saved drive results side by side")
    drive_comp.add_argument("labels", nargs="*", help="Drive results to compare, baseline first (default: all)")
    args = parser.parse_args()

    migrate_legacy()
    if args.mode is None:
        menu()
    elif args.mode == "list":
        print_list(list_results())
    elif args.mode == "view":
        view(load_result(args.label))
    elif args.mode == "compare":
        if args.labels:
            compare([load_result(label) for label in args.labels])
        else:
            compare([data for _, data in list_results()])
    elif args.mode == "volumes":
        import drive_test
        drive_test.print_volumes()
    elif args.mode == "drive":
        import drive_test
        seconds = drive_test.DEFAULT_SECONDS if args.seconds is None else args.seconds
        drive_test.run_test(args.label, args.volume, seconds, args.notes,
                            enclosure="" if args.enclosure is None else args.enclosure)
    elif args.mode == "list-drives":
        import drive_test
        drive_test.print_list(drive_test.list_results())
    elif args.mode == "compare-drives":
        import drive_test
        if args.labels:
            drive_test.compare([drive_test.load_result(label) for label in args.labels])
        else:
            drive_test.compare([data for _, data in drive_test.list_results()])
    else:
        run_test(args.label, str(args.server), args.seconds, args.repeat, args.notes,
                 internet_mbps=args.internet_mbps)


if __name__ == "__main__":
    try:
        main()
    except (OSError, RuntimeError, ValueError, KeyError, subprocess.TimeoutExpired) as exc:
        sys.exit(f"Error: {exc}")
    except KeyboardInterrupt:
        sys.exit("Interrupted.")
