#!/usr/bin/env python3
"""Web interface for lan_test.py: run tests, browse saved results and compare them with charts.

Start it with `python3 web.py` and it opens in your browser. It listens on this
computer only unless you pass --host.
"""

import argparse
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from ipaddress import IPv4Address
import json
import mimetypes
from pathlib import Path
import subprocess
import threading
import time
from urllib.parse import parse_qs, unquote, urlparse
import webbrowser

import drive_test as dt
import lan_test as lt

STATIC_DIR = Path(__file__).resolve().parent / "static"
DEFAULT_PORT = 8765
LOCAL_NAMES = {"localhost", "127.0.0.1", "[::1]"}


class ApiError(Exception):
    def __init__(self, message, status=HTTPStatus.BAD_REQUEST):
        super().__init__(message)
        self.status = status


# --------------------------------------------------------------------------- test runs


class Run:
    """The one test run that can be active at a time."""

    def __init__(self):
        self.lock = threading.Lock()
        self.state = "idle"
        self.log = []
        self.params = None
        self.started = None
        self.finished = None
        self.estimate = None
        self.slug = None
        self.error = None
        self.cancel = threading.Event()

    def start(self, params):
        with self.lock:
            if self.state == "running":
                raise ApiError("A test is already running. Wait for it or cancel it.", HTTPStatus.CONFLICT)
            self.state, self.log, self.params = "running", [], params
            self.started, self.finished = time.time(), None
            if params.get("kind") == "drive":
                self.estimate = dt.estimate_seconds(params["seconds"])
            else:
                self.estimate = lt.estimate_seconds(params["seconds"], params["repeats"], params["internet_mbps"])
            self.slug = self.error = None
            self.cancel = threading.Event()
        threading.Thread(target=self._work, daemon=True).start()

    def append(self, line):
        with self.lock:
            self.log.append(line)

    def _work(self):
        p = self.params
        try:
            if p.get("kind") == "drive":
                data = dt.run_test(p["label"], p["volume"], p["seconds"], p["notes"],
                                   enclosure=p.get("enclosure", ""),
                                   log=self.append, cancel=self.cancel, show_table=False)
            else:
                data = lt.run_test(p["label"], p["server"], p["seconds"], p["repeats"], p["notes"],
                                   internet_mbps=p["internet_mbps"], log=self.append, cancel=self.cancel,
                                   show_table=False)
            state, slug, error = "done", lt.slugify(data["label"]), None
        except lt.Cancelled as exc:
            state, slug, error = "cancelled", None, str(exc)
        except (OSError, RuntimeError, ValueError, KeyError, subprocess.TimeoutExpired) as exc:
            state, slug, error = "failed", None, str(exc)
        except Exception as exc:  # Keep the server alive and report anything unexpected.
            state, slug, error = "failed", None, f"Unexpected error: {exc!r}"
        with self.lock:
            self.state, self.slug, self.error, self.finished = state, slug, error, time.time()
            if error:
                self.log.append(error)

    def status(self):
        with self.lock:
            now = self.finished or time.time()
            return {
                "state": self.state,
                "log": list(self.log),
                "params": self.params,
                "elapsed": round(now - self.started) if self.started else 0,
                "estimate": round(self.estimate) if self.estimate else None,
                "slug": self.slug,
                "error": self.error,
                "cancelling": self.state == "running" and self.cancel.is_set(),
            }


RUN = Run()


# --------------------------------------------------------------------------- API helpers


def meta():
    """Names and settings the page needs to lay out tables and charts."""
    return {
        "tcp_tests": [name for name, *_ in lt.TESTS],
        "latency_phases": [list(p) for p in lt.LATENCY_PHASES],
        "real_tcp_tests": list(lt.real_tcp_names()),
        "real_latency_phases": [list(p) for p in lt.REAL_LATENCY_PHASES],
        "udp_rate": lt.UDP_RATE,
        "stream_rate": lt.STREAM_RATE,
        "min_seconds": lt.MIN_SECONDS,
        "default_seconds": lt.DEFAULT_SECONDS,
        "default_internet_mbps": lt.DEFAULT_INTERNET_MBPS,
        "grades": lt.GRADES,
        "setup_hints": lt.SETUP_HINTS,
        "drive_default_seconds": dt.DEFAULT_SECONDS,
        "drive_min_seconds": dt.MIN_SECONDS,
        "drive_max_seconds": dt.MAX_SECONDS,
        # Same inputs as lt.estimate_seconds, so the page can show an estimate before starting.
        "timing": {
            "idle": lt.IDLE_PINGS * lt.PING_INTERVAL,
            "warmup": lt.WARMUP,
            "udp_seconds": lt.UDP_SECONDS,
            "stream_seconds": lt.STREAM_SECONDS,
            "real_tests": len(lt.REAL_TESTS),
        },
    }


def listing():
    return [{
        "slug": slug,
        "label": data["label"],
        "timestamp": data.get("timestamp"),
        "interface": data.get("interface"),
        "link": data.get("link"),
        "host": data.get("host"),
        "seconds": data.get("seconds"),
        "repeats": data.get("repeats", 1),
        "internet_mbps": data.get("internet_mbps") if data.get("real") else None,
        "notes": data.get("notes", ""),
    } for slug, data in lt.list_results()]


def load(slug):
    try:
        return lt.load_result(slug)
    except ValueError as exc:
        raise ApiError(str(exc), HTTPStatus.NOT_FOUND) from exc


def summary(results):
    """Summary rows as the text comparison shows them: values, % vs baseline, grade, best."""
    metrics = [lt.summary_metrics(r) for r in results]
    rows = lt.SUMMARY_ROWS + (lt.REAL_SUMMARY_ROWS if any(r.get("real") for r in results) else ())
    out = []
    for key, label, decimals, higher_better, kind in rows:
        values = [m[key] for m in metrics]
        known = [v for v in values if v is not None]
        best = (max(known) if higher_better else min(known)) if len(known) > 1 else None
        base = values[0]
        out.append({
            "key": key,
            "label": label,
            "decimals": decimals,
            "higher_better": higher_better,
            "values": values,
            "grades": [lt.grade(kind, v) if kind else "" for v in values],
            "best": [best is not None and v == best for v in values],
            "deltas": [None if i == 0 or key in lt.NO_DELTA or v is None or not base
                       else round((v - base) / base * 100) for i, v in enumerate(values)],
        })
    return out


def compare(slugs):
    if len(slugs) < 2:
        raise ApiError("Pick at least two results to compare.")
    results = [load(s) for s in slugs]
    return {
        "results": results,
        "summary": summary(results),
        "warnings": lt.compare_warnings(results),
        "notes": lt.table_notes(results),
    }


def result_detail(slug):
    data = load(slug)
    return {"result": data, "summary": summary([data]), "notes": lt.table_notes([data])}


def drive_listing():
    return dt.catalog_rows(dt.list_results())


def load_drive(slug):
    try:
        return dt.load_result(slug)
    except ValueError as exc:
        raise ApiError(str(exc), HTTPStatus.NOT_FOUND) from exc


def drive_detail(slug):
    data = load_drive(slug)
    return {"result": data, "summary": dt.summary([data]), "warnings": dt.smart_warnings(data.get("smart"))}


def compare_drives(slugs):
    if len(slugs) < 2:
        raise ApiError("Pick at least two drive results to compare.")
    results = [load_drive(s) for s in slugs]
    warnings = []
    for data in results:
        for warning in dt.smart_warnings(data.get("smart")):
            warnings.append(f"{data['label']}: {warning}")
    return {"results": results, "summary": dt.summary(results), "warnings": warnings}


def drive_smart(volume_id):
    try:
        volume = dt.resolve_volume(volume_id)
    except ValueError as exc:
        raise ApiError(str(exc)) from exc
    smart = dt.read_smart(volume)
    return {"volume": volume["id"], "suggested_enclosure": volume.get("suggested_enclosure") or "",
            "smart": smart, "warnings": dt.smart_warnings(smart)}


def update_drive(slug, body):
    data = load_drive(slug)
    if "notes" in body:
        data["notes"] = str(body["notes"]).strip()
    if "enclosure" in body:
        data["enclosure"] = str(body["enclosure"]).strip()
    if "form_factor" in body:
        form = dt.normalize_form_factor(body["form_factor"])
        if form not in dt.FORM_FACTORS:
            raise ApiError('Choose 2.5", 2.5" External, 3.5", or 3.5" External.')
        data.setdefault("smart", {})["form_factor"] = form
    if "label" in body:
        new_label = str(body["label"]).strip()
        new_slug = lt.slugify(new_label)
        if new_slug != slug and dt.drive_path(new_slug).exists():
            raise ApiError(f"A drive result named {new_slug!r} already exists.", HTTPStatus.CONFLICT)
        data["label"] = new_label
        dt.save_result(data)
        if new_slug != slug:
            dt.drive_path(slug).unlink()
        return {"slug": new_slug}
    dt.save_result(data)
    return {"slug": slug}


def delete_drive(slug):
    load_drive(slug)
    dt.drive_path(lt.slugify(slug)).unlink()
    return {"deleted": slug}


def validate_run(body):
    label = str(body.get("label", "")).strip()
    if not label:
        raise ApiError("Enter a label for this test.")
    slug = lt.slugify(label)
    try:
        server = str(IPv4Address(str(body.get("server", "")).strip()))
    except ValueError as exc:
        raise ApiError("Enter the iperf3 server's IPv4 address.") from exc
    seconds = int(body.get("seconds") or lt.DEFAULT_SECONDS)
    if seconds < lt.MIN_SECONDS:
        raise ApiError(f"Seconds must be at least {lt.MIN_SECONDS}.")
    repeats = int(body.get("repeats") or 1)
    if not 1 <= repeats <= 10:
        raise ApiError("Passes must be from 1 to 10.")
    internet_mbps = float(body.get("internet_mbps") or 0)
    if internet_mbps < 0:
        raise ApiError("Internet speed can't be negative. Use 0 to skip the real-life tests.")
    if lt.result_path(slug).exists() and not body.get("replace"):
        raise ApiError(f"A result named {slug!r} already exists.", HTTPStatus.CONFLICT)
    return {"kind": "lan", "label": label, "server": server, "seconds": seconds, "repeats": repeats,
            "notes": str(body.get("notes", "")).strip(), "internet_mbps": internet_mbps}


def start_run(body):
    params = validate_run(body)
    settings = lt.load_settings()
    settings.update(server=params["server"], seconds=params["seconds"], internet_mbps=params["internet_mbps"])
    lt.save_settings(settings)
    RUN.start(params)
    return RUN.status()


def validate_drive_run(body):
    label = str(body.get("label", "")).strip()
    if not label:
        raise ApiError("Enter a label for this drive test.")
    slug = lt.slugify(label)
    try:
        volume = dt.resolve_volume(str(body.get("volume", "")).strip())
    except ValueError as exc:
        raise ApiError(str(exc)) from exc
    seconds = int(body.get("seconds") or dt.DEFAULT_SECONDS)
    if seconds < dt.MIN_SECONDS or seconds > dt.MAX_SECONDS:
        raise ApiError(f"Seconds must be from {dt.MIN_SECONDS} to {dt.MAX_SECONDS}.")
    if dt.drive_path(slug).exists() and not body.get("replace"):
        raise ApiError(f"A drive result named {slug!r} already exists.", HTTPStatus.CONFLICT)
    enclosure = str(body.get("enclosure", "")).strip() or (volume.get("suggested_enclosure") or "")
    return {"kind": "drive", "label": label, "volume": volume["id"], "volume_name": volume["name"],
            "seconds": seconds, "notes": str(body.get("notes", "")).strip(), "enclosure": enclosure}


def start_drive_run(body):
    params = validate_drive_run(body)
    settings = lt.load_settings()
    settings["drive_seconds"] = params["seconds"]
    if params["enclosure"] and params["enclosure"] != "Internal":
        settings["drive_enclosure"] = params["enclosure"]
    lt.save_settings(settings)
    RUN.start(params)
    return RUN.status()


def preflight(body):
    try:
        server = str(IPv4Address(str(body.get("server", "")).strip()))
    except ValueError as exc:
        raise ApiError("Enter the iperf3 server's IPv4 address.") from exc
    label = str(body.get("label", "")).strip() or "test"
    lines = []
    link, warnings = lt.preflight(server, label, log=lines.append)
    return {"link": link, "warnings": warnings, "log": lines}


def update_result(slug, body):
    data = load(slug)
    if "notes" in body:
        data["notes"] = str(body["notes"]).strip()
    if "label" in body:
        new_label = str(body["label"]).strip()
        new_slug = lt.slugify(new_label)
        if new_slug != slug and lt.result_path(new_slug).exists():
            raise ApiError(f"A result named {new_slug!r} already exists.", HTTPStatus.CONFLICT)
        data["label"] = new_label
        lt.save_result(data)
        if new_slug != slug:
            lt.result_path(slug).unlink()
        return {"slug": new_slug}
    lt.save_result(data)
    return {"slug": slug}


def delete_result(slug):
    load(slug)
    lt.result_path(lt.slugify(slug)).unlink()
    return {"deleted": slug}


def save_settings(body):
    settings = lt.load_settings()
    if body.get("server"):
        settings["server"] = str(IPv4Address(str(body["server"]).strip()))
    if body.get("seconds") is not None:
        seconds = int(body["seconds"])
        if seconds < lt.MIN_SECONDS:
            raise ApiError(f"Seconds must be at least {lt.MIN_SECONDS}.")
        settings["seconds"] = seconds
    if body.get("internet_mbps") is not None:
        internet_mbps = float(body["internet_mbps"])
        if internet_mbps < 0:
            raise ApiError("Internet speed can't be negative.")
        settings["internet_mbps"] = internet_mbps
    if body.get("drive_seconds") is not None:
        drive_seconds = int(body["drive_seconds"])
        if drive_seconds < dt.MIN_SECONDS or drive_seconds > dt.MAX_SECONDS:
            raise ApiError(f"Drive seconds must be from {dt.MIN_SECONDS} to {dt.MAX_SECONDS}.")
        settings["drive_seconds"] = drive_seconds
    if "drive_enclosure" in body:
        settings["drive_enclosure"] = str(body.get("drive_enclosure") or "").strip()
    lt.save_settings(settings)
    return settings


def settings_with_defaults():
    settings = lt.load_settings()
    settings.setdefault("seconds", lt.DEFAULT_SECONDS)
    settings.setdefault("internet_mbps", lt.DEFAULT_INTERNET_MBPS)
    settings.setdefault("drive_seconds", dt.DEFAULT_SECONDS)
    settings.setdefault("drive_enclosure", "")
    return settings


# --------------------------------------------------------------------------- HTTP


class Handler(BaseHTTPRequestHandler):
    server_version = "NetBench"
    allowed_hosts = set(LOCAL_NAMES)

    def log_message(self, fmt, *args):
        pass  # Keep the terminal quiet; errors are returned to the page.

    def do_GET(self):
        self.handle_request("GET")

    def do_POST(self):
        self.handle_request("POST")

    def do_PUT(self):
        self.handle_request("PUT")

    def do_PATCH(self):
        self.handle_request("PATCH")

    def do_DELETE(self):
        self.handle_request("DELETE")

    def handle_request(self, method):
        url = urlparse(self.path)
        try:
            self.check_host()
            if method == "GET" and url.path == "/api/drives.csv":
                self.send_csv(dt.drives_csv(dt.list_results()), "netbench-drives.csv")
            elif url.path.startswith("/api/"):
                self.send_json(self.route(method, url))
            elif method == "GET":
                self.send_static(url.path)
            else:
                raise ApiError("Not found.", HTTPStatus.NOT_FOUND)
        except ApiError as exc:
            self.send_json({"error": str(exc)}, exc.status)
        except (OSError, RuntimeError, ValueError, KeyError, subprocess.TimeoutExpired) as exc:
            self.send_json({"error": str(exc)}, HTTPStatus.BAD_REQUEST)

    def check_host(self):
        # Refuse requests addressed to other host names, so a web page elsewhere
        # can't use DNS tricks to start tests through this server.
        host = (self.headers.get("Host") or "").rsplit(":", 1)[0].lower()
        if self.allowed_hosts and host not in self.allowed_hosts:
            raise ApiError("This host name is not allowed.", HTTPStatus.FORBIDDEN)

    def body(self):
        if self.headers.get("Content-Type", "").split(";")[0].strip() != "application/json":
            raise ApiError("Send JSON with Content-Type: application/json.", HTTPStatus.UNSUPPORTED_MEDIA_TYPE)
        length = int(self.headers.get("Content-Length") or 0)
        try:
            data = json.loads(self.rfile.read(length) or b"{}")
        except json.JSONDecodeError as exc:
            raise ApiError("The request body is not valid JSON.") from exc
        if not isinstance(data, dict):
            raise ApiError("The request body must be a JSON object.")
        return data

    def route(self, method, url):
        parts = [unquote(p) for p in url.path.split("/")[2:] if p]
        query = parse_qs(url.query)
        match (method, parts):
            case ("GET", ["meta"]):
                return meta()
            case ("GET", ["settings"]):
                return settings_with_defaults()
            case ("PUT", ["settings"]):
                return save_settings(self.body())
            case ("GET", ["results"]):
                return listing()
            case ("GET", ["results", slug]):
                return result_detail(slug)
            case ("PATCH", ["results", slug]):
                return update_result(slug, self.body())
            case ("DELETE", ["results", slug]):
                return delete_result(slug)
            case ("GET", ["compare"]):
                slugs = [s for value in query.get("slugs", []) for s in value.split(",") if s]
                return compare(slugs)
            case ("GET", ["volumes"]):
                return dt.list_volumes()
            case ("GET", ["smart"]):
                volume_id = (query.get("volume") or [""])[0]
                return drive_smart(volume_id)
            case ("GET", ["drives"]):
                return drive_listing()
            case ("GET", ["drives", slug]):
                return drive_detail(slug)
            case ("PATCH", ["drives", slug]):
                return update_drive(slug, self.body())
            case ("DELETE", ["drives", slug]):
                return delete_drive(slug)
            case ("GET", ["compare-drives"]):
                slugs = [s for value in query.get("slugs", []) for s in value.split(",") if s]
                return compare_drives(slugs)
            case ("POST", ["preflight"]):
                return preflight(self.body())
            case ("GET", ["run"]):
                return RUN.status()
            case ("POST", ["run"]):
                return start_run(self.body())
            case ("POST", ["drive-run"]):
                return start_drive_run(self.body())
            case ("POST", ["run", "cancel"]):
                self.body()
                RUN.cancel.set()
                return RUN.status()
        raise ApiError("Not found.", HTTPStatus.NOT_FOUND)

    def send_csv(self, text, filename):
        payload = ("\ufeff" + text).encode("utf-8")
        self.send_response(HTTPStatus.OK)
        self.send_header("Content-Type", "text/csv; charset=utf-8")
        self.send_header("Content-Disposition", f'attachment; filename="{filename}"')
        self.send_header("Content-Length", str(len(payload)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(payload)

    def send_json(self, data, status=HTTPStatus.OK):
        payload = json.dumps(data).encode()
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(payload)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(payload)

    def send_static(self, path):
        relative = "index.html" if path in ("", "/") else path.lstrip("/").split("?", 1)[0]
        file = (STATIC_DIR / relative).resolve()
        if not file.is_relative_to(STATIC_DIR) or not file.is_file():
            raise ApiError("Not found.", HTTPStatus.NOT_FOUND)
        payload = file.read_bytes()
        kind = mimetypes.guess_type(file.name)[0] or "application/octet-stream"
        self.send_response(HTTPStatus.OK)
        self.send_header("Content-Type", kind + ("; charset=utf-8" if kind.startswith("text/") or
                                                 kind == "application/javascript" else ""))
        self.send_header("Content-Length", str(len(payload)))
        self.send_header("Cache-Control", "no-cache")
        self.end_headers()
        self.wfile.write(payload)


def main():
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--host", default="127.0.0.1",
                        help="Address to listen on (default 127.0.0.1, this computer only; "
                             "0.0.0.0 allows other devices on your network)")
    parser.add_argument("--port", type=int, default=DEFAULT_PORT, help=f"Port (default {DEFAULT_PORT})")
    parser.add_argument("--no-browser", action="store_true", help="Don't open the page in a browser")
    args = parser.parse_args()

    lt.migrate_legacy()
    if args.host not in ("127.0.0.1", "localhost", "::1"):
        Handler.allowed_hosts = set()  # Reached by IP or name from other devices; accept any Host header.
        print("Warning: anyone on your network who can reach this address can start tests and edit results.")
    server = ThreadingHTTPServer((args.host, args.port), Handler)
    url = f"http://{'127.0.0.1' if args.host in ('0.0.0.0', '::') else args.host}:{args.port}/"
    print(f"NetBench is running at {url}  (Ctrl-C to stop)")
    if not args.no_browser:
        threading.Timer(0.5, webbrowser.open, (url,)).start()
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        print("\nStopped.")


if __name__ == "__main__":
    main()
