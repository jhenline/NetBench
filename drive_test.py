#!/usr/bin/env python3
"""Short sequential speed tests for local drives and mounted shares."""

from datetime import datetime
import csv
import fcntl
import io
import json
import os
from pathlib import Path
import re
import shlex
import shutil
import subprocess
import tempfile
import time

import lan_test as lt


DEFAULT_SECONDS = 5
MIN_SECONDS = 3
MAX_SECONDS = 30
BLOCK_SIZE = 8 * 1024 * 1024
MAX_BYTES = 8 * 1024 ** 3
MIN_BYTES = 64 * 1024 ** 2
FREE_MARGIN = 256 * 1024 ** 2
TEMP_DIR_NAME = ".netbench-drive-test"
TEMP_FILE_NAME = "speedtest.bin"
INTERNAL_MOUNT = "/System/Volumes/Data"
SKIP_VOLUME_NAMES = {".timemachine", "Macintosh HD"}
MOUNT_RE = re.compile(r"^(.+) on (.+) \((.+)\)$")
DISK_RE = re.compile(r"(disk\d+)")
DISK_BYTES_RE = re.compile(r"\((\d+) Bytes\)")
ATA_FIELDS = {
    "Power_On_Hours": "power_on_hours",
    "Power_Cycle_Count": "power_cycle_count",
    "Reallocated_Sector_Ct": "reallocated_sectors",
    "Current_Pending_Sector": "pending_sectors",
    "Offline_Uncorrectable": "uncorrectable_sectors",
    "UDMA_CRC_Error_Count": "crc_errors",
    "Load_Cycle_Count": "load_cycle_count",
}
ATA_IDS = {
    9: "power_on_hours",
    12: "power_cycle_count",
    5: "reallocated_sectors",
    197: "pending_sectors",
    198: "uncorrectable_sectors",
    199: "crc_errors",
    193: "load_cycle_count",
}
WD_SMART_WARNING = (
    "This WD Elements enclosure does not expose SMART through smartctl. "
    "A drive test will briefly unmount it and try USB capture."
)
WD_USB_FAIL = "USB SMART capture did not return attributes for this WD Elements enclosure."
HELPER_DIR = Path(__file__).resolve().parent / "helpers"
HELPER_SRC = HELPER_DIR / "wd_smart.c"
HELPER_BIN = HELPER_DIR / "wd_smart"
USB_HELPER_SRC = HELPER_DIR / "usb_smart.m"
USB_HELPER_BIN = HELPER_DIR / "usb_smart"
DISK_NAME_RE = re.compile(r"^disk\d+$")

DRIVES_DIR = lt.RESULTS_DIR / "drives"


def drive_path(slug):
    return DRIVES_DIR / f"{slug}.json"


def estimate_seconds(seconds):
    """Rough duration of one write + flush + read pass."""
    return seconds * 2 + 6


def _diskutil_info(target):
    try:
        output = subprocess.run(
            ["diskutil", "info", target], capture_output=True, text=True, timeout=8
        ).stdout
    except (OSError, subprocess.TimeoutExpired):
        return {}
    info = {}
    for line in output.splitlines():
        if ":" not in line:
            continue
        key, _, value = line.partition(":")
        info[key.strip()] = value.strip()
    return info


def _free_bytes(path):
    stats = os.statvfs(path)
    return stats.f_bavail * stats.f_frsize


def _total_bytes(path):
    stats = os.statvfs(path)
    return stats.f_blocks * stats.f_frsize


def _disk_bytes(info):
    for key in ("Disk Size", "Volume Total Space", "Container Total Space"):
        match = DISK_BYTES_RE.search(info.get(key) or "")
        if match:
            return int(match.group(1))
    return None


def format_size(nbytes):
    if nbytes is None:
        return "n/a"
    if nbytes >= 1_000_000_000_000:
        return f"{nbytes / 1_000_000_000_000:.1f} TB"
    if nbytes >= 1_000_000_000:
        value = nbytes / 1_000_000_000
        return f"{value:.0f} GB" if value >= 100 else f"{value:.1f} GB"
    return f"{nbytes / 1_000_000:.0f} MB"


def _capacity_fields(mount, test_path, network, info, disk):
    volume_bytes = None if network else _disk_bytes(info)
    if volume_bytes is None:
        try:
            volume_bytes = _total_bytes(test_path)
        except OSError:
            volume_bytes = None
    drive_bytes = None
    if not network and disk:
        drive_bytes = _disk_bytes(_diskutil_info(disk) or _diskutil_info(f"/dev/{disk}"))
    return {
        "drive_bytes": drive_bytes,
        "volume_bytes": volume_bytes,
        "free_bytes": _free_bytes(test_path),
    }


def _writable_dir(path):
    path = Path(path)
    return path.is_dir() and os.access(path, os.W_OK | os.X_OK)


def _yes(value):
    return str(value).strip().lower() in {"yes", "true"}


def _whole_disk(info):
    store = info.get("APFS Physical Store") or info.get("Part of Whole") or info.get("Device Identifier")
    match = DISK_RE.search(store or "")
    return match.group(1) if match else None


def _suggested_enclosure(volume_id, network, info):
    if network:
        return ""
    if volume_id == "internal":
        return "Internal"
    name = (info.get("Device / Media Name") or "").strip()
    if name:
        return name
    disk = _whole_disk(info)
    if not disk:
        return ""
    whole = _diskutil_info(disk) or _diskutil_info(f"/dev/{disk}")
    return (whole.get("Device / Media Name") or "").strip()


def _volume_from_diskutil(name, mount, test_path, network=False, filesystem=None):
    info = {} if network else _diskutil_info(mount)
    fs = filesystem or info.get("File System Personality") or info.get("Type (Bundle)")
    solid = info.get("Solid State")
    volume_id = "internal" if mount in ("/", INTERNAL_MOUNT) else mount
    disk = None if network else _whole_disk(info)
    return {
        "id": volume_id,
        "name": name,
        "mount": mount,
        "test_path": str(test_path),
        "filesystem": fs,
        "protocol": None if network else (info.get("Protocol") or None),
        "network": network,
        "solid_state": None if solid is None else _yes(solid),
        "location": "Network" if network else (info.get("Device Location") or None),
        "kind": "share" if network else "disk",
        "bsd_disk": disk,
        "suggested_enclosure": _suggested_enclosure(volume_id, network, info),
        "smart_status": None if network else (info.get("SMART Status") or None),
        **_capacity_fields(mount, test_path, network, info, disk),
    }


def list_volumes():
    """User-visible writable volumes that can host a temporary test file."""
    volumes = []
    home = Path.home()
    if _writable_dir(home):
        volumes.append(_volume_from_diskutil(
            "Macintosh HD", INTERNAL_MOUNT, home, filesystem="APFS"
        ))

    try:
        mounts = subprocess.run(["mount"], capture_output=True, text=True, timeout=5).stdout
    except (OSError, subprocess.TimeoutExpired):
        mounts = ""

    seen = {INTERNAL_MOUNT, "/"}
    for line in mounts.splitlines():
        match = MOUNT_RE.match(line)
        if not match:
            continue
        device, mount, options = match.groups()
        if mount in seen or not mount.startswith("/Volumes/"):
            continue
        name = Path(mount).name
        if name in SKIP_VOLUME_NAMES or name.startswith("."):
            continue
        if not _writable_dir(mount):
            continue
        option_set = {part.strip() for part in options.split(",")}
        network = "smbfs" in option_set or device.startswith("//")
        filesystem = options.split(",", 1)[0].strip()
        volumes.append(_volume_from_diskutil(
            name, mount, mount, network=network, filesystem=filesystem.upper() if network else None
        ))
        seen.add(mount)
    return volumes


def resolve_volume(target):
    """Find a listed volume by id, name, mount, or test path."""
    if not target:
        raise ValueError("Pick a volume to test.")
    wanted = str(target).rstrip("/") or "/"
    aliases = {wanted, str(Path(wanted).expanduser())}
    if wanted in ("/", "Macintosh HD", "internal", INTERNAL_MOUNT, str(Path.home())):
        aliases.update({"/", "Macintosh HD", "internal", INTERNAL_MOUNT, str(Path.home())})
    for volume in list_volumes():
        keys = {volume["id"], volume["name"], volume["mount"], volume["test_path"]}
        if aliases & keys:
            return volume
    raise ValueError(f"No writable volume named {target!r}. Run volumes to see the list.")


def _set_nocache(fd):
    try:
        fcntl.fcntl(fd, fcntl.F_NOCACHE, 1)
        return True
    except (AttributeError, OSError):
        return False


def _flush(fd):
    os.fsync(fd)
    try:
        fcntl.fcntl(fd, fcntl.F_FULLFSYNC)
    except (AttributeError, OSError):
        pass


def _mb_s(byte_count, elapsed):
    if elapsed <= 0:
        raise RuntimeError("The drive test finished too quickly to measure.")
    return byte_count / elapsed / 1_000_000


def _write_pass(path, buf, seconds, max_bytes, cancel, log):
    fd = os.open(path, os.O_CREAT | os.O_WRONLY | os.O_TRUNC, 0o644)
    cache_bypass = False
    try:
        cache_bypass = _set_nocache(fd)
        written = 0
        view = memoryview(buf)
        start = time.perf_counter()
        deadline = start + seconds
        while written < max_bytes and time.perf_counter() < deadline:
            lt.check_cancel(cancel)
            chunk = view if written + len(buf) <= max_bytes else view[: max_bytes - written]
            n = os.write(fd, chunk)
            if n <= 0:
                raise RuntimeError("The write test stopped before any data was saved.")
            written += n
        log("  Flushing writes...")
        _flush(fd)
        elapsed = time.perf_counter() - start
    finally:
        os.close(fd)
    if written < MIN_BYTES:
        raise RuntimeError(
            f"Wrote only {written / 1_000_000:.0f} MB. Need at least {MIN_BYTES / 1_000_000:.0f} MB "
            "for a usable result. Check free space and permissions."
        )
    return written, elapsed, cache_bypass


def _read_pass(path, seconds, cancel):
    fd = os.open(path, os.O_RDONLY)
    cache_bypass = False
    try:
        cache_bypass = _set_nocache(fd)
        read_total = 0
        start = time.perf_counter()
        deadline = start + seconds
        while time.perf_counter() < deadline:
            lt.check_cancel(cancel)
            data = os.read(fd, BLOCK_SIZE)
            if not data:
                break
            read_total += len(data)
        elapsed = time.perf_counter() - start
    finally:
        os.close(fd)
    if read_total < MIN_BYTES:
        raise RuntimeError(
            f"Read only {read_total / 1_000_000:.0f} MB. Need at least {MIN_BYTES / 1_000_000:.0f} MB "
            "for a usable result."
        )
    return read_total, elapsed, cache_bypass


def _cleanup(folder, path):
    try:
        if path.exists():
            path.unlink()
    except OSError:
        pass
    try:
        if folder.exists() and not any(folder.iterdir()):
            folder.rmdir()
    except OSError:
        pass


def _smartctl():
    return shutil.which("smartctl") or (
        "/opt/homebrew/bin/smartctl" if Path("/opt/homebrew/bin/smartctl").exists() else None
    )


def _ata_raw(table, name):
    for attr in table:
        if attr.get("name") == name:
            raw = attr.get("raw") or {}
            if raw.get("value") is not None:
                return raw["value"]
            text = str(raw.get("string") or "").split()[0]
            return int(text) if text.isdigit() else None
    return None


def _usable_health(value):
    """Keep real pass/fail health. diskutil 'Not Supported' is not a SMART result."""
    text = str(value or "").strip()
    if not text or text.lower() in {"not supported", "not supported.", "unsupported"}:
        return None
    if text.lower() == "verified":
        return "passed"
    if text.lower() == "failing":
        return "failed"
    return text


def _has_smart_details(snapshot):
    if not snapshot:
        return False
    if snapshot.get("health") in {"passed", "failed"}:
        return True
    return any(
        snapshot.get(key) is not None
        for key in (
            "power_on_hours", "model", "serial", "reallocated_sectors",
            "pending_sectors", "uncorrectable_sectors", "percentage_used",
        )
    )


def _looks_like_wd_enclosure(volume):
    text = " ".join(
        str(volume.get(key) or "")
        for key in ("suggested_enclosure", "name", "protocol", "bsd_disk")
    ).lower()
    return any(token in text for token in ("wd", "elements", "western digital", "my book", "easystore", "my passport"))


def _wd_helper():
    """Return the compiled WD SMART helper, building it with clang when needed."""
    if HELPER_BIN.exists() and (
        not HELPER_SRC.exists() or HELPER_BIN.stat().st_mtime >= HELPER_SRC.stat().st_mtime
    ):
        return str(HELPER_BIN)
    clang = shutil.which("clang")
    if not clang or not HELPER_SRC.exists():
        return str(HELPER_BIN) if HELPER_BIN.exists() else None
    HELPER_DIR.mkdir(exist_ok=True)
    try:
        built = subprocess.run(
            [clang, "-O2", "-o", str(HELPER_BIN), str(HELPER_SRC),
             "-framework", "IOKit", "-framework", "CoreFoundation"],
            capture_output=True, text=True, timeout=30,
        )
    except (OSError, subprocess.TimeoutExpired):
        return str(HELPER_BIN) if HELPER_BIN.exists() else None
    if built.returncode != 0 or not HELPER_BIN.exists():
        return None
    return str(HELPER_BIN)


def _parse_wd_smart_table(blob):
    """Parse a 512-byte ATA SMART attribute table, skipping a short WD page header if present."""
    if not blob:
        return {}
    for offset in (0, 2, 4):
        attrs = {}
        found_known = False
        for index in range(30):
            start = offset + 2 + index * 12
            entry = blob[start:start + 12]
            if len(entry) < 12:
                break
            ident = entry[0]
            if ident == 0:
                continue
            raw = int.from_bytes(entry[5:11], "little")
            field = ATA_IDS.get(ident)
            if field:
                attrs[field] = raw
                found_known = True
        if found_known:
            return attrs
    return {}


def _read_wd_smart(disk):
    helper = _wd_helper()
    if not helper or not disk:
        return None
    try:
        result = subprocess.run(
            [helper, "--disk", str(disk)],
            capture_output=True, text=True, timeout=12,
        )
        data = json.loads(result.stdout or "{}")
    except (OSError, subprocess.TimeoutExpired, json.JSONDecodeError):
        return None
    return data if isinstance(data, dict) else None


def _apply_wd_smart(snapshot, disk):
    data = _read_wd_smart(disk)
    if not data or not data.get("ok"):
        return False
    try:
        blob = bytes.fromhex(data.get("page85") or "")
    except ValueError:
        return False
    attrs = _parse_wd_smart_table(blob)
    if not attrs:
        return False
    snapshot["source"] = "wd-ses"
    snapshot["model"] = snapshot.get("model") or data.get("model")
    snapshot["serial"] = snapshot.get("serial") or data.get("serial")
    for field, value in attrs.items():
        if field == "power_on_hours":
            snapshot[field] = normalize_hours(value)
        else:
            snapshot[field] = value
    page84 = data.get("page84") or ""
    if page84:
        try:
            status = bytes.fromhex(page84)
        except ValueError:
            status = b""
        # WD page 0x84 is a short pass/fail payload; treat a zero status byte as passed.
        if len(status) >= 5:
            snapshot["health"] = "passed" if status[4] == 0 else "failed"
        elif status:
            snapshot["health"] = "passed" if status[-1] == 0 else snapshot.get("health")
    snapshot["available"] = True
    snapshot["warning"] = None
    return True


def _usb_helper():
    """Return the compiled USB raw SMART helper, building it with clang when needed."""
    if USB_HELPER_BIN.exists() and (
        not USB_HELPER_SRC.exists() or USB_HELPER_BIN.stat().st_mtime >= USB_HELPER_SRC.stat().st_mtime
    ):
        return str(USB_HELPER_BIN)
    clang = shutil.which("clang")
    if not clang or not USB_HELPER_SRC.exists():
        return str(USB_HELPER_BIN) if USB_HELPER_BIN.exists() else None
    HELPER_DIR.mkdir(exist_ok=True)
    try:
        built = subprocess.run(
            [clang, "-fobjc-arc", "-O2", "-o", str(USB_HELPER_BIN), str(USB_HELPER_SRC),
             "-framework", "Foundation", "-framework", "IOKit", "-framework", "IOUSBHost"],
            capture_output=True, text=True, timeout=30,
        )
    except (OSError, subprocess.TimeoutExpired):
        return str(USB_HELPER_BIN) if USB_HELPER_BIN.exists() else None
    if built.returncode != 0 or not USB_HELPER_BIN.exists():
        return None
    return str(USB_HELPER_BIN)


def _json_from_helper(result):
    try:
        data = json.loads((result.stdout or "").strip() or "{}")
    except json.JSONDecodeError:
        return None
    return data if isinstance(data, dict) else None


def _run_usb_helper_direct(helper, disk, timeout=40):
    command = [helper, "--disk", disk]
    if os.geteuid() != 0:
        command = ["sudo", "-n", *command]
    try:
        result = subprocess.run(command, capture_output=True, text=True, timeout=timeout)
    except (OSError, subprocess.TimeoutExpired):
        return None
    return _json_from_helper(result)


def _stop_usb_terminal(work):
    try:
        subprocess.run(["pkill", "-f", str(work)], capture_output=True, text=True, timeout=5)
    except (OSError, subprocess.TimeoutExpired):
        pass


def _run_usb_helper_in_terminal(helper, disk, log=None, timeout=120):
    """Unmount, capture, and remount from a Terminal .command, matching the working USB path."""
    work = Path(tempfile.mkdtemp(prefix="netbench-usb-smart-"))
    output = work / "result.json"
    status = work / "status"
    script = work / "run.command"
    script.write_text(
        "#!/bin/zsh\n"
        "set -u\n"
        f"DISK={shlex.quote(disk)}\n"
        f"HELPER={shlex.quote(helper)}\n"
        f"OUT={shlex.quote(str(output))}\n"
        f"STATUS={shlex.quote(str(status))}\n"
        "diskutil unmountDisk \"$DISK\"\n"
        "sudo \"$HELPER\" --disk \"$DISK\" > \"$OUT\"\n"
        "for i in {1..40}; do\n"
        "  diskutil info \"$DISK\" >/dev/null 2>&1 && break\n"
        "  sleep 0.25\n"
        "done\n"
        "diskutil mountDisk \"$DISK\"\n"
        "echo $? > \"$STATUS\"\n"
    )
    script.chmod(0o755)
    if log:
        log("  USB SMART capture needs administrator access. Approve the password prompt in Terminal.")
    try:
        opened = subprocess.run(
            ["open", str(script)],
            capture_output=True, text=True, timeout=10,
        )
    except (OSError, subprocess.TimeoutExpired):
        _stop_usb_terminal(work)
        return None
    if opened.returncode != 0:
        _stop_usb_terminal(work)
        return None
    deadline = time.time() + timeout
    while time.time() < deadline:
        if status.exists():
            try:
                data = json.loads(output.read_text() or "{}")
            except (OSError, json.JSONDecodeError):
                _stop_usb_terminal(work)
                return None
            return data if isinstance(data, dict) else None
        time.sleep(0.4)
    _stop_usb_terminal(work)
    _mount_disk(disk)
    return None


def _run_usb_helper(helper, disk, log=None):
    if os.geteuid() == 0:
        return _run_usb_helper_direct(helper, disk)
    # IOUSBHostInterface open needs the helper to run from Terminal, not from the web server.
    return _run_usb_helper_in_terminal(helper, disk, log=log)


def _unmount_disk(disk):
    try:
        result = subprocess.run(
            ["diskutil", "unmountDisk", disk],
            capture_output=True, text=True, timeout=20,
        )
    except (OSError, subprocess.TimeoutExpired):
        return False
    return result.returncode == 0


def _mount_disk(disk):
    for _ in range(40):
        if Path(f"/dev/{disk}").exists():
            break
        time.sleep(0.25)
    try:
        result = subprocess.run(
            ["diskutil", "mountDisk", disk],
            capture_output=True, text=True, timeout=20,
        )
    except (OSError, subprocess.TimeoutExpired):
        return False
    return result.returncode == 0


def _apply_usb_smart(snapshot, volume, log=None):
    """Unmount, capture USB BOT SMART, then remount. Catalog loads must not call this."""
    disk = volume.get("bsd_disk")
    if not disk or not DISK_NAME_RE.match(disk):
        return False, "Could not tell which disk to capture for USB SMART."
    helper = _usb_helper()
    if not helper:
        return False, "The USB SMART helper could not be built."
    if log:
        log(f"  Unmounting {disk} for USB SMART capture...")
    if os.geteuid() == 0 and not _unmount_disk(disk):
        return False, f"Could not unmount {disk} for USB SMART capture."
    data = None
    error = None
    try:
        data = _run_usb_helper(helper, disk, log=log)
        if not data:
            error = "USB SMART capture did not return a result."
        elif not data.get("ok"):
            error = data.get("error") or WD_USB_FAIL
    finally:
        if log:
            log(f"  Remounting {disk}...")
        if not _mount_disk(disk):
            error = error or f"{disk} did not remount after USB SMART capture."
    if error or not data or not data.get("ok"):
        return False, error or WD_USB_FAIL
    snapshot["source"] = "usb-raw"
    snapshot["model"] = data.get("identify_model") or snapshot.get("model")
    snapshot["serial"] = data.get("identify_serial") or snapshot.get("serial")
    snapshot["health"] = _usable_health(data.get("health")) or snapshot.get("health")
    blob = b""
    if data.get("smart"):
        try:
            blob = bytes.fromhex(data["smart"])
        except ValueError:
            blob = b""
    attrs = _parse_wd_smart_table(blob)
    for field in (
        "power_on_hours", "power_cycle_count", "reallocated_sectors",
        "pending_sectors", "uncorrectable_sectors", "crc_errors", "load_cycle_count",
    ):
        value = attrs.get(field, data.get(field))
        if value is None:
            continue
        snapshot[field] = normalize_hours(value) if field == "power_on_hours" else value
    if data.get("page85") and not attrs:
        try:
            page_attrs = _parse_wd_smart_table(bytes.fromhex(data.get("page85") or ""))
        except ValueError:
            page_attrs = {}
        for field, value in page_attrs.items():
            snapshot[field] = normalize_hours(value) if field == "power_on_hours" else value
    if not _has_smart_details(snapshot):
        return False, WD_USB_FAIL
    snapshot["available"] = True
    snapshot["warning"] = None
    return True, None


def _finish_smart(snapshot, volume, fallback_warning, usb_error=None):
    snapshot["health"] = _usable_health(snapshot.get("health"))
    if _has_smart_details(snapshot):
        snapshot["available"] = True
        snapshot["warning"] = None
        return snapshot
    snapshot["available"] = False
    snapshot["health"] = None
    if usb_error:
        snapshot["warning"] = usb_error
    elif _looks_like_wd_enclosure(volume):
        snapshot["warning"] = WD_SMART_WARNING
    else:
        snapshot["warning"] = fallback_warning or "SMART data was not available for this drive."
    return snapshot


def normalize_hours(hours):
    """Return decoded power-on hours. Some Seagate raw values pack extra fields above 16 bits."""
    if not isinstance(hours, (int, float)):
        return hours
    hours = int(hours)
    if hours > 1_000_000:
        return hours & 0xFFFF
    return hours


FORM_FACTORS = ('2.5"', '2.5" External', '3.5"', '3.5" External')


def normalize_form_factor(value):
    text = str(value or "").strip().lower()
    external = "external" in text
    if "2.5" in text:
        return '2.5" External' if external else '2.5"'
    if "3.5" in text:
        return '3.5" External' if external else '3.5"'
    return ""


def _nvme_written_tb(units):
    if units is None:
        return None
    # NVMe reports data units as thousands of 512-byte blocks.
    return units * 1000 * 512 / 1_000_000_000_000


def read_smart(volume, allow_usb=False, log=None):
    """Collect a small SMART snapshot. Missing tools or USB support are recorded, not fatal.

    USB raw capture unmounts the disk, so catalog and preview reads leave allow_usb false.
    """
    snapshot = {
        "available": False,
        "source": None,
        "health": _usable_health(volume.get("smart_status")),
        "model": None,
        "serial": None,
        "power_on_hours": None,
        "power_cycle_count": None,
        "reallocated_sectors": None,
        "pending_sectors": None,
        "uncorrectable_sectors": None,
        "crc_errors": None,
        "load_cycle_count": None,
        "percentage_used": None,
        "available_spare": None,
        "data_written_tb": None,
        "form_factor": "",
        "warning": None,
    }
    if volume.get("network"):
        snapshot["warning"] = "SMART data is not available for network shares."
        snapshot["health"] = None
        return snapshot
    disk = volume.get("bsd_disk")
    command = _smartctl()
    data = {}
    fallback = "SMART data was not available for this drive."
    if not command or not disk:
        snapshot["source"] = "diskutil"
        fallback = (
            "Install smartmontools with brew install smartmontools to record power-on hours and other SMART details."
            if not command else "Could not tell which disk to query for SMART data."
        )
    else:
        try:
            result = subprocess.run(
                [command, "-j", "-a", f"/dev/{disk}"],
                capture_output=True, text=True, timeout=20,
            )
            data = json.loads(result.stdout or "{}")
        except (OSError, subprocess.TimeoutExpired, json.JSONDecodeError) as exc:
            snapshot["source"] = "diskutil"
            fallback = f"Could not read SMART data ({exc})."
            data = {}
        else:
            snapshot["source"] = "smartctl"
            snapshot["model"] = data.get("model_name")
            snapshot["serial"] = data.get("serial_number")
            health = data.get("smart_status") or {}
            if "passed" in health:
                snapshot["health"] = "passed" if health["passed"] else "failed"
            snapshot["power_on_hours"] = normalize_hours((data.get("power_on_time") or {}).get("hours"))
            snapshot["power_cycle_count"] = data.get("power_cycle_count")
            snapshot["form_factor"] = normalize_form_factor((data.get("form_factor") or {}).get("name"))
            nvme = data.get("nvme_smart_health_information_log") or {}
            if nvme:
                snapshot["power_on_hours"] = snapshot["power_on_hours"] or normalize_hours(nvme.get("power_on_hours"))
                snapshot["power_cycle_count"] = snapshot["power_cycle_count"] or nvme.get("power_cycles")
                snapshot["percentage_used"] = nvme.get("percentage_used")
                snapshot["available_spare"] = nvme.get("available_spare")
                snapshot["data_written_tb"] = _nvme_written_tb(nvme.get("data_units_written"))
                snapshot["uncorrectable_sectors"] = nvme.get("media_errors")
            table = ((data.get("ata_smart_attributes") or {}).get("table")) or []
            for attr_name, field in ATA_FIELDS.items():
                value = _ata_raw(table, attr_name)
                if value is None:
                    continue
                if field == "power_on_hours":
                    if snapshot["power_on_hours"] is None:
                        snapshot[field] = normalize_hours(value)
                    continue
                snapshot[field] = value
            messages = data.get("smartctl", {}).get("messages") or []
            if messages:
                fallback = messages[0]["string"]

    if _has_smart_details(snapshot):
        snapshot["available"] = True
        snapshot["health"] = _usable_health(snapshot.get("health"))
        return snapshot
    if disk and _apply_wd_smart(snapshot, disk):
        return snapshot
    usb_error = None
    if allow_usb and disk and _looks_like_wd_enclosure(volume):
        ok, usb_error = _apply_usb_smart(snapshot, volume, log=log)
        if ok:
            snapshot["health"] = _usable_health(snapshot.get("health"))
            return snapshot
    return _finish_smart(snapshot, volume, fallback, usb_error=usb_error)


def smart_warnings(smart):
    warnings = []
    if not smart:
        return warnings
    if smart.get("health") in {"failed", "Failing"}:
        warnings.append("SMART health check failed. Treat this drive as unsafe for important data.")
    for key, label in (
        ("reallocated_sectors", "reallocated sectors"),
        ("pending_sectors", "pending sectors"),
        ("uncorrectable_sectors", "uncorrectable errors"),
        ("crc_errors", "interface CRC errors"),
    ):
        value = smart.get(key)
        if isinstance(value, (int, float)) and value > 0:
            warnings.append(f"SMART reports {value:g} {label}.")
    spare = smart.get("available_spare")
    if isinstance(spare, (int, float)) and spare < 100:
        warnings.append(f"NVMe available spare is {spare:g}%.")
    used = smart.get("percentage_used")
    if isinstance(used, (int, float)) and used >= 90:
        warnings.append(f"SSD wear is {used:g}% of rated endurance.")
    hours = normalize_hours(smart.get("power_on_hours"))
    if isinstance(hours, (int, float)) and hours >= 5 * 8766:
        warnings.append(f"Power-on time is {format_hours(hours)}.")
    loads = smart.get("load_cycle_count")
    if isinstance(loads, (int, float)) and loads >= 300_000:
        warnings.append(f"SMART reports {loads:g} load cycles.")
    return warnings


def format_hours(hours):
    hours = normalize_hours(hours)
    if hours is None:
        return "n/a"
    return f"{hours:.0f} h ({hours / 8766:.1f} years)"


def measure_volume(volume, seconds=DEFAULT_SECONDS, log=print, cancel=None):
    """Timed sequential write, flush, and read on one volume."""
    if seconds < MIN_SECONDS or seconds > MAX_SECONDS:
        raise ValueError(f"Seconds must be from {MIN_SECONDS} to {MAX_SECONDS}.")
    test_root = Path(volume["test_path"])
    if not _writable_dir(test_root):
        raise RuntimeError(f"{volume['name']} is not writable at {test_root}.")
    free = _free_bytes(test_root)
    max_bytes = min(MAX_BYTES, max(0, free - FREE_MARGIN))
    if max_bytes < MIN_BYTES:
        raise RuntimeError(
            f"{volume['name']} has only {free / 1_000_000_000:.1f} GB free. "
            f"Need at least {(MIN_BYTES + FREE_MARGIN) / 1_000_000_000:.1f} GB free."
        )

    kind = "share" if volume["network"] else "disk"
    log(f"Testing {volume['name']} ({'share speed' if kind == 'share' else 'disk speed'}) "
        f"at {test_root}.")
    smart = read_smart(volume, allow_usb=not volume.get("network"), log=log)
    if not volume.get("network"):
        try:
            volume = resolve_volume(volume.get("id") or volume.get("mount") or volume["name"])
        except ValueError as exc:
            raise RuntimeError(f"{volume['name']} is not mounted after the SMART read.") from exc
        test_root = Path(volume["test_path"])
        if not _writable_dir(test_root):
            raise RuntimeError(f"{volume['name']} is not writable at {test_root}.")
        free = _free_bytes(test_root)
        max_bytes = min(MAX_BYTES, max(0, free - FREE_MARGIN))
        if max_bytes < MIN_BYTES:
            raise RuntimeError(
                f"{volume['name']} has only {free / 1_000_000_000:.1f} GB free. "
                f"Need at least {(MIN_BYTES + FREE_MARGIN) / 1_000_000_000:.1f} GB free."
            )

    folder = test_root / TEMP_DIR_NAME
    path = folder / TEMP_FILE_NAME
    folder.mkdir(exist_ok=True)
    buf = os.urandom(BLOCK_SIZE)
    if smart.get("available"):
        bits = [f"health {smart.get('health') or 'unknown'}"]
        if smart.get("power_on_hours") is not None:
            bits.append(f"power-on {format_hours(smart['power_on_hours'])}")
        if smart.get("model"):
            bits.append(smart["model"])
        log("  SMART: " + ", ".join(bits))
    elif smart.get("warning"):
        log(f"  SMART: {smart['warning']}")
    for warning in smart_warnings(smart):
        log(f"  Warning: {warning}")
    log(f"  Sequential write for up to {seconds} s, max {max_bytes / 1_000_000_000:.1f} GB...")
    try:
        write_bytes, write_elapsed, write_cache = _write_pass(
            path, buf, seconds, max_bytes, cancel, log
        )
        write_mbs = _mb_s(write_bytes, write_elapsed)
        log(f"  Write: {write_mbs:.1f} MB/s ({write_bytes / 1_000_000:.0f} MB in {write_elapsed:.1f} s)")
        lt.check_cancel(cancel)
        log(f"  Sequential read for up to {seconds} s...")
        read_bytes, read_elapsed, read_cache = _read_pass(path, seconds, cancel)
        read_mbs = _mb_s(read_bytes, read_elapsed)
        log(f"  Read:  {read_mbs:.1f} MB/s ({read_bytes / 1_000_000:.0f} MB in {read_elapsed:.1f} s)")
    finally:
        _cleanup(folder, path)

    return {
        "volume": {
            "name": volume["name"],
            "mount": volume["mount"],
            "test_path": volume["test_path"],
            "filesystem": volume.get("filesystem"),
            "protocol": volume.get("protocol"),
            "network": volume["network"],
            "solid_state": volume.get("solid_state"),
            "location": volume.get("location"),
            "kind": kind,
            "bsd_disk": volume.get("bsd_disk"),
            "drive_bytes": volume.get("drive_bytes"),
            "volume_bytes": volume.get("volume_bytes"),
            "free_bytes": volume.get("free_bytes"),
        },
        "smart": smart,
        "seconds": seconds,
        "write_mbs": write_mbs,
        "read_mbs": read_mbs,
        "write_bytes": write_bytes,
        "read_bytes": read_bytes,
        "write_seconds": write_elapsed,
        "read_seconds": read_elapsed,
        "cache_bypass": bool(write_cache and read_cache),
        "kind": kind,
    }


def _size_bytes(data):
    volume = data.get("volume") or {}
    return volume.get("drive_bytes") or volume.get("volume_bytes")


def enrich_capacity(data):
    """Fill missing capacity from the currently mounted volume, without rewriting the file."""
    volume = data.setdefault("volume", {})
    if volume.get("drive_bytes") is not None or volume.get("volume_bytes") is not None:
        return data
    target = volume.get("mount") or volume.get("name") or data.get("label")
    try:
        live = resolve_volume(target)
    except ValueError:
        return data
    volume["drive_bytes"] = live.get("drive_bytes")
    volume["volume_bytes"] = live.get("volume_bytes")
    volume.setdefault("free_bytes", live.get("free_bytes"))
    if not volume.get("bsd_disk"):
        volume["bsd_disk"] = live.get("bsd_disk")
    return data


def _live_smart_by_serial():
    found = {}
    try:
        volumes = list_volumes()
    except (OSError, subprocess.SubprocessError, ValueError):
        return found
    for volume in volumes:
        if volume.get("network"):
            continue
        smart = read_smart(volume)
        serial = smart.get("serial")
        if serial:
            found[serial] = smart
    return found


def enrich_result(data, live_smart=None):
    """Fill missing capacity, correct packed Seagate hours, and fill form factor when the same disk is mounted."""
    enrich_capacity(data)
    smart = data.setdefault("smart", {})
    if smart.get("power_on_hours") is not None:
        smart["power_on_hours"] = normalize_hours(smart.get("power_on_hours"))
    health = _usable_health(smart.get("health"))
    if smart.get("health") and health is None:
        smart["health"] = None
        if not _has_smart_details(smart):
            smart["available"] = False
            enclosure = str(data.get("enclosure") or "")
            volume = data.get("volume") or {}
            if not smart.get("warning"):
                smart["warning"] = (
                    WD_SMART_WARNING
                    if _looks_like_wd_enclosure({
                        "suggested_enclosure": enclosure,
                        "name": volume.get("name"),
                        "protocol": volume.get("protocol"),
                    })
                    else "SMART data was not available for this drive."
                )
    elif smart.get("health") is not None:
        smart["health"] = health
    if smart.get("form_factor"):
        smart["form_factor"] = normalize_form_factor(smart.get("form_factor"))
        return data
    serial = smart.get("serial")
    if not serial or (data.get("volume") or {}).get("network"):
        return data
    live = (live_smart if live_smart is not None else _live_smart_by_serial()).get(serial) or {}
    if live.get("form_factor"):
        smart["form_factor"] = live["form_factor"]
    return data


def list_results():
    """Saved drive results as (slug, data), oldest first."""
    if not DRIVES_DIR.exists():
        return []
    results = []
    for path in DRIVES_DIR.glob("*.json"):
        try:
            data = json.loads(path.read_text())
        except (OSError, json.JSONDecodeError):
            print(f"Skipping unreadable {path.name}")
            continue
        data.setdefault("label", path.stem)
        data.setdefault("kind", "share" if data.get("volume", {}).get("network") else "disk")
        results.append((path.stem, data))
    live_smart = _live_smart_by_serial()
    filled = [(slug, enrich_result(data, live_smart)) for slug, data in results]
    return sorted(filled, key=lambda item: (item[1].get("timestamp", ""), item[0]))


def load_result(name):
    slug = lt.slugify(name)
    path = drive_path(slug)
    if not path.exists():
        raise ValueError(f"No saved drive result named {name!r}.")
    data = json.loads(path.read_text())
    data.setdefault("label", slug)
    return enrich_result(data)


def save_result(data):
    DRIVES_DIR.mkdir(parents=True, exist_ok=True)
    path = drive_path(lt.slugify(data["label"]))
    path.write_text(json.dumps(data, indent=2) + "\n")
    return path


def run_test(label, volume, seconds=DEFAULT_SECONDS, notes="", enclosure="", log=print, cancel=None, show_table=True):
    if not str(label).strip():
        raise ValueError("Enter a label for this drive test.")
    info = volume if isinstance(volume, dict) else resolve_volume(volume)
    measured = measure_volume(info, seconds, log, cancel)
    enclosure = str(enclosure or "").strip() or (info.get("suggested_enclosure") or "")
    data = {
        "label": str(label).strip(),
        "timestamp": datetime.now().isoformat(timespec="seconds"),
        "notes": notes,
        "enclosure": enclosure,
        **measured,
    }
    path = save_result(data)
    if show_table:
        print()
        table([data])
    log(f"Saved {path.relative_to(lt.SCRIPT_DIR)}")
    return data


def _fmt_speed(value):
    return "n/a" if value is None else f"{value:.1f}"


def _media(result):
    volume = result.get("volume") or {}
    if volume.get("network") or result.get("kind") == "share":
        return "share"
    if volume.get("solid_state") is True:
        return "SSD"
    if volume.get("solid_state") is False:
        return "HDD"
    return volume.get("protocol") or "disk"


def table(results):
    headings = [result["label"] for result in results]
    printer = lt.Printer()
    printer.row("", headings)
    if len(results) > 1:
        printer.section("Summary (first column is the baseline; * marks the best)")
        for key, label in (("write_mbs", "Write (MB/s)"), ("read_mbs", "Read (MB/s)")):
            values = [result.get(key) for result in results]
            known = [value for value in values if value is not None]
            best = max(known) if len(known) > 1 else None
            cells = []
            for index, value in enumerate(values):
                cell = _fmt_speed(value)
                if index:
                    cell += lt.delta(value, values[0])
                if best is not None and value == best:
                    cell += " *"
                cells.append(cell)
            printer.row(label, cells)

    printer.section("Volume")
    printer.row("Date", [(r.get("timestamp") or "n/a")[:16].replace("T", " ") for r in results])
    printer.row("Name", [(r.get("volume") or {}).get("name") or "n/a" for r in results])
    printer.row("Mount", [(r.get("volume") or {}).get("mount") or "n/a" for r in results])
    printer.row("Kind", [_media(r) for r in results])
    printer.row("Form", [((r.get("smart") or {}).get("form_factor") or "-") for r in results])
    printer.row("Drive Size", [format_size(_size_bytes(r)) for r in results])
    printer.row("Volume Size", [format_size((r.get("volume") or {}).get("volume_bytes")) for r in results])
    printer.row("Enclosure", [r.get("enclosure") or "-" for r in results])
    printer.row("Filesystem", [(r.get("volume") or {}).get("filesystem") or "n/a" for r in results])
    printer.row("Seconds per pass", [r.get("seconds", DEFAULT_SECONDS) for r in results])
    printer.row("Cache bypass", ["yes" if r.get("cache_bypass") else "no" for r in results])
    printer.section("Sequential speed (MB/s)")
    printer.row("Write", [_fmt_speed(r.get("write_mbs")) for r in results])
    printer.row("Read", [_fmt_speed(r.get("read_mbs")) for r in results])
    printer.section("SMART")
    printer.row("Health", [((r.get("smart") or {}).get("health") or "n/a") for r in results])
    printer.row("Model", [((r.get("smart") or {}).get("model") or "n/a") for r in results])
    printer.row("Power-on time", [format_hours((r.get("smart") or {}).get("power_on_hours")) for r in results])
    printer.row("Power cycles", [
        "n/a" if (r.get("smart") or {}).get("power_cycle_count") is None
        else str((r.get("smart") or {}).get("power_cycle_count"))
        for r in results])
    printer.row("Reallocated / pending / uncorrectable", [
        " / ".join(
            "n/a" if (r.get("smart") or {}).get(key) is None else str((r.get("smart") or {}).get(key))
            for key in ("reallocated_sectors", "pending_sectors", "uncorrectable_sectors")
        )
        for r in results])
    printer.row("CRC errors", [
        "n/a" if (r.get("smart") or {}).get("crc_errors") is None
        else str((r.get("smart") or {}).get("crc_errors"))
        for r in results])
    printer.row("Load cycles", [
        "n/a" if (r.get("smart") or {}).get("load_cycle_count") is None
        else str((r.get("smart") or {}).get("load_cycle_count"))
        for r in results])
    printer.row("SSD used / spare %", [
        " / ".join(
            "n/a" if (r.get("smart") or {}).get(key) is None else f"{(r.get('smart') or {}).get(key):g}"
            for key in ("percentage_used", "available_spare")
        )
        for r in results])
    printer.row("SSD written (TB)", [
        _fmt_speed((r.get("smart") or {}).get("data_written_tb")) for r in results])
    printer.flush()
    print()
    print("MB/s uses 1,000,000 bytes. Share results include the network path, not just the NAS disks.")
    for result in results:
        smart = result.get("smart") or {}
        if not smart.get("available") and smart.get("warning"):
            print(f"SMART for {result['label']}: {smart['warning']}")
        for warning in smart_warnings(smart):
            print(f"Warning for {result['label']}: {warning}")
        if result.get("notes"):
            print(f"Notes for {result['label']}: {result['notes']}")


def compare(results):
    if len(results) < 2:
        raise ValueError("Pick at least two drive results to compare.")
    table(results)


def view(data):
    table([data])


def print_volumes(volumes=None):
    volumes = list_volumes() if volumes is None else volumes
    if not volumes:
        print("No writable volumes found.")
        return
    for number, volume in enumerate(volumes, 1):
        free_gb = volume["free_bytes"] / 1_000_000_000
        media = "share" if volume["network"] else (
            "SSD" if volume.get("solid_state") else "HDD" if volume.get("solid_state") is False else "disk"
        )
        extra = volume.get("suggested_enclosure") or ""
        size = format_size(volume.get("drive_bytes") or volume.get("volume_bytes"))
        print(f"{number:>3}) {volume['name']:<16} {media:<6} {volume['mount']:<28} "
              f"{size:>8}  {free_gb:7.1f} GB free  {volume.get('filesystem') or ''}"
              + (f"  {extra}" if extra else ""))


def print_list(results):
    if not results:
        print("No saved drive results yet.")
        return
    ranked = sorted(results, key=lambda item: item[1].get("write_mbs") or 0, reverse=True)
    for number, (slug, data) in enumerate(ranked, 1):
        when = (data.get("timestamp") or "unknown date")[:16].replace("T", " ")
        volume = (data.get("volume") or {}).get("name") or "?"
        hours = (data.get("smart") or {}).get("power_on_hours")
        enclosure = data.get("enclosure") or "-"
        print(f"{number:>3}) {data['label']:<24} {when:<17} {volume:<16} "
              f"write {_fmt_speed(data.get('write_mbs'))} MB/s, "
              f"read {_fmt_speed(data.get('read_mbs'))} MB/s, "
              f"{format_size(_size_bytes(data))}, "
              f"{format_hours(hours)}, {enclosure}")


def catalog_rows(results):
    """Drive catalog sorted by write speed, fastest first."""
    rows = []
    for slug, data in results:
        rows.append({
            "slug": slug,
            "label": data["label"],
            "timestamp": data.get("timestamp"),
            "notes": data.get("notes", ""),
            "volume": (data.get("volume") or {}).get("name"),
            "mount": (data.get("volume") or {}).get("mount"),
            "kind": data.get("kind") or ("share" if (data.get("volume") or {}).get("network") else "disk"),
            "media": _media(data),
            "form_factor": (data.get("smart") or {}).get("form_factor") or "",
            "enclosure": data.get("enclosure") or "",
            "write_mbs": data.get("write_mbs"),
            "read_mbs": data.get("read_mbs"),
            "seconds": data.get("seconds"),
            "drive_bytes": (data.get("volume") or {}).get("drive_bytes"),
            "volume_bytes": (data.get("volume") or {}).get("volume_bytes"),
            "size_bytes": _size_bytes(data),
            "power_on_hours": (data.get("smart") or {}).get("power_on_hours"),
            "load_cycle_count": (data.get("smart") or {}).get("load_cycle_count"),
            "smart_health": (data.get("smart") or {}).get("health"),
            "smart_warning": (data.get("smart") or {}).get("warning") or "",
            "model": (data.get("smart") or {}).get("model") or "",
            "serial": (data.get("smart") or {}).get("serial") or "",
            "warnings": smart_warnings(data.get("smart")),
        })
    return sorted(rows, key=lambda row: row.get("write_mbs") or 0, reverse=True)


def _csv_cell(value):
    return "" if value is None else value


def drives_csv(results):
    """Saved drive results as CSV, including SMART flags and load cycles."""
    output = io.StringIO()
    writer = csv.writer(output)
    writer.writerow([
        "Label", "Kind", "Form", "Write MB/s", "Read MB/s", "Drive size bytes",
        "Date", "Enclosure", "Volume", "Model", "Serial", "Power-on hours",
        "SMART health", "Load cycles", "SMART flags", "SMART warning", "Notes",
    ])
    for row in catalog_rows(results):
        writer.writerow([
            row["label"],
            row.get("media") or row.get("kind") or "",
            row.get("form_factor") or "",
            _csv_cell(row.get("write_mbs")),
            _csv_cell(row.get("read_mbs")),
            _csv_cell(row.get("size_bytes")),
            row.get("timestamp") or "",
            row.get("enclosure") or "",
            row.get("volume") or "",
            row.get("model") or "",
            row.get("serial") or "",
            _csv_cell(row.get("power_on_hours")),
            row.get("smart_health") or "",
            _csv_cell(row.get("load_cycle_count")),
            "; ".join(row.get("warnings") or []),
            row.get("smart_warning") or "",
            row.get("notes") or "",
        ])
    return output.getvalue()


def summary(results):
    """Write and read rows with best marks and percent change from the baseline."""
    rows = []
    for key, label in (("write_mbs", "Write (MB/s)"), ("read_mbs", "Read (MB/s)")):
        values = [result.get(key) for result in results]
        known = [value for value in values if value is not None]
        best = max(known) if len(known) > 1 else None
        base = values[0]
        rows.append({
            "key": key,
            "label": label,
            "decimals": 1,
            "higher_better": True,
            "values": values,
            "grades": ["" for _ in values],
            "best": [best is not None and value == best for value in values],
            "deltas": [None if i == 0 or value is None or not base
                       else round((value - base) / base * 100) for i, value in enumerate(values)],
        })
    return rows


def choose_volume(prompt="Number"):
    volumes = list_volumes()
    print_volumes(volumes)
    if not volumes:
        return None
    answer = lt.ask(prompt + " (blank to cancel)")
    if not answer:
        return None
    if not answer.isdigit() or not 1 <= int(answer) <= len(volumes):
        raise ValueError(f"Enter a number from 1 to {len(volumes)}.")
    return volumes[int(answer) - 1]
