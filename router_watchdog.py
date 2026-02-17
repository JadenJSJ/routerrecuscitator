#!/usr/bin/env python3

import argparse
import csv
import datetime as dt
import json
import os
import pathlib
import re
import shutil
import signal
import socket
import subprocess
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from dataclasses import dataclass, field
from typing import Optional

from router_reboot import RouterClient, normalize_base_url


CSV_COLUMNS = [
    "row_time_utc",
    "incident_id",
    "attempt",
    "state",
    "outage_start_utc",
    "outage_end_utc",
    "downtime_seconds",
    "reboots_sent_this_incident",
    "router_ping_before_reboot",
    "reboot_status",
    "reboot_response",
    "link_up_seconds_from_reboot",
    "internet_recover_seconds_from_link_up",
    "internet_recover_attempts",
    "error",
]

DEFAULT_LOG_FILENAME = "router_watchdog_events.csv"
GUARANTEED_LOG_DIRECTORY = pathlib.Path("/tmp")


@dataclass
class StopState:
    stopping: bool = False


STOP = StopState()


def handle_signal(signum: int, _frame) -> None:
    STOP.stopping = True
    signal_name = signal.Signals(signum).name
    log(f"Received {signal_name}; shutting down after current step.")


def log(message: str) -> None:
    now = dt.datetime.now().astimezone().strftime("%Y-%m-%d %H:%M:%S %Z")
    print(f"[{now}] {message}", flush=True)


def load_dotenv_file(path: pathlib.Path, override: bool = False) -> int:
    loaded = 0
    key_pattern = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*$")

    try:
        lines = path.read_text(encoding="utf-8").splitlines()
    except OSError:
        return 0

    for line_no, raw_line in enumerate(lines, start=1):
        line = raw_line.strip()
        if not line or line.startswith("#"):
            continue
        if line.startswith("export "):
            line = line[len("export ") :].lstrip()

        if "=" not in line:
            log(f"Ignoring malformed .env line {line_no} in {path}: missing '='")
            continue

        key, value = line.split("=", 1)
        key = key.strip()
        value = value.strip()

        if not key_pattern.fullmatch(key):
            log(f"Ignoring malformed .env line {line_no} in {path}: invalid key '{key}'")
            continue

        if value and value[0] in {"'", '"'} and len(value) >= 2 and value[-1] == value[0]:
            value = value[1:-1]
        else:
            value = value.split(" #", 1)[0].rstrip()

        if override or key not in os.environ:
            os.environ[key] = value
            loaded += 1

    return loaded


def auto_load_dotenv() -> None:
    script_dir = pathlib.Path(__file__).resolve().parent
    candidates = [
        pathlib.Path.cwd() / ".env",
        script_dir / ".env",
    ]

    seen: set[pathlib.Path] = set()
    for candidate in candidates:
        resolved = candidate.resolve()
        if resolved in seen or not resolved.is_file():
            continue
        seen.add(resolved)
        loaded = load_dotenv_file(resolved, override=False)
        log(f"Loaded .env from {resolved} ({loaded} variables set).")


def utc_now() -> dt.datetime:
    return dt.datetime.now(dt.timezone.utc)


def format_iso_z(timestamp: dt.datetime) -> str:
    return timestamp.astimezone(dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def run_command(command: list[str], timeout: int = 5) -> subprocess.CompletedProcess[str]:
    return subprocess.run(command, capture_output=True, text=True, timeout=timeout, check=False)


def require_command(name: str) -> None:
    if shutil.which(name) is None:
        raise RuntimeError(f"Required command not found: {name}")


def ping_once(host: str, timeout_seconds: int = 1) -> bool:
    try:
        result = run_command(
            ["ping", "-n", "-c", "1", "-W", str(timeout_seconds), host],
            timeout=timeout_seconds + 2,
        )
    except subprocess.TimeoutExpired:
        return False
    return result.returncode == 0


def interface_exists(interface: str) -> bool:
    if pathlib.Path(f"/sys/class/net/{interface}").exists():
        return True
    result = run_command(["ip", "-o", "link", "show", "dev", interface], timeout=4)
    return result.returncode == 0


def get_interface_link_state(interface: str) -> Optional[bool]:
    carrier_path = pathlib.Path(f"/sys/class/net/{interface}/carrier")
    if carrier_path.exists():
        value = carrier_path.read_text(encoding="utf-8").strip()
        if value == "1":
            return True
        if value == "0":
            return False

    result = run_command(["ip", "-o", "link", "show", "dev", interface], timeout=4)
    if result.returncode != 0:
        return None

    line = result.stdout.strip()
    if "<" in line and ">" in line:
        flags_segment = line.split("<", 1)[1].split(">", 1)[0]
        flags = {flag.strip() for flag in flags_segment.split(",") if flag.strip()}
        if "LOWER_UP" in flags:
            return True
        if "NO-CARRIER" in flags:
            return False

    tokens = line.split()
    if "state" in tokens:
        index = tokens.index("state")
        if index + 1 < len(tokens):
            state = tokens[index + 1].lower()
            if state in {"up", "unknown"}:
                return True
            if state in {"down", "dormant", "lowerlayerdown", "notpresent"}:
                return False

    return None


def wait_for_link_back_up(interface_tracker: "InterfacePresenceTracker", poll_interval: float) -> Optional[float]:
    start = time.monotonic()
    seen_down = False

    while not STOP.stopping:
        if not interface_tracker.poll():
            time.sleep(poll_interval)
            continue

        link_state = get_interface_link_state(interface_tracker.interface)
        if link_state is False:
            seen_down = True

        if seen_down and link_state is True:
            return time.monotonic() - start

        time.sleep(poll_interval)

    return None


def wait_for_ping_recovery(
    host: str,
    timeout_seconds: float,
    initial_backoff: float,
    max_backoff: float,
) -> tuple[bool, Optional[float], int]:
    start = time.monotonic()
    backoff = initial_backoff
    attempts = 0

    while not STOP.stopping and (time.monotonic() - start) < timeout_seconds:
        attempts += 1
        if ping_once(host):
            return True, time.monotonic() - start, attempts

        remaining = timeout_seconds - (time.monotonic() - start)
        if remaining <= 0:
            break
        sleep_for = min(backoff, remaining)
        time.sleep(sleep_for)
        backoff = min(max_backoff, backoff * 1.6)

    return False, None, attempts


class CsvLogger:
    def __init__(self, path: str):
        self.path = pathlib.Path(path).expanduser()
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self._initialized = self.path.exists() and self.path.stat().st_size > 0

    def ensure_writable(self) -> None:
        with self.path.open("a", newline="", encoding="utf-8"):
            pass

    def append(self, row: dict) -> None:
        output = {}
        for key in CSV_COLUMNS:
            value = row.get(key, "")
            if value is None:
                output[key] = ""
            elif isinstance(value, bool):
                output[key] = "true" if value else "false"
            elif isinstance(value, float):
                output[key] = f"{value:.3f}"
            else:
                output[key] = str(value)

        with self.path.open("a", newline="", encoding="utf-8") as handle:
            writer = csv.DictWriter(handle, fieldnames=CSV_COLUMNS)
            if not self._initialized:
                writer.writeheader()
                self._initialized = True
            writer.writerow(output)


class DiscordNotifier:
    WEBHOOK_PATH_PATTERN = re.compile(r"^/api(?:/v\d+)?/webhooks/\d+/[A-Za-z0-9._-]+/?$")
    ALLOWED_WEBHOOK_HOSTS = {
        "discord.com",
        "discordapp.com",
        "ptb.discord.com",
        "canary.discord.com",
    }
    REQUEST_USER_AGENT = (
        "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 "
        "(KHTML, like Gecko) Chrome/124.0 Safari/537.36"
    )

    def __init__(self, webhook_url: Optional[str], timeout_seconds: int = 8):
        self.timeout_seconds = timeout_seconds
        self.hostname = socket.gethostname()
        self.webhook_url: Optional[str] = None
        self._webhook_status = "disabled (not configured)"

        if webhook_url:
            candidate = webhook_url.strip()
            is_valid, reason = self._validate_webhook_url(candidate)
            if is_valid:
                self.webhook_url = candidate
                target = self._describe_webhook_target(candidate)
                self._webhook_status = f"enabled ({target})"
            else:
                self._webhook_status = f"disabled (invalid URL: {reason})"

    @classmethod
    def _validate_webhook_url(cls, url: str) -> tuple[bool, str]:
        try:
            parsed = urllib.parse.urlparse(url)
        except ValueError as error:
            return False, str(error)

        if parsed.scheme.lower() != "https":
            return False, "URL must start with https://"

        host = (parsed.hostname or "").lower()
        if not host:
            return False, "missing host"
        if host not in cls.ALLOWED_WEBHOOK_HOSTS:
            return False, f"host '{host}' is not a Discord webhook host"

        if not cls.WEBHOOK_PATH_PATTERN.fullmatch(parsed.path):
            return False, "path must match /api/webhooks/<id>/<token>"

        return True, ""

    @staticmethod
    def _describe_webhook_target(url: str) -> str:
        parsed = urllib.parse.urlparse(url)
        parts = [segment for segment in parsed.path.split("/") if segment]
        webhook_id = parts[-2] if len(parts) >= 2 else "unknown"
        masked_id = webhook_id if len(webhook_id) <= 8 else f"{webhook_id[:8]}..."
        return f"{parsed.hostname}/{masked_id}"

    @property
    def webhook_status(self) -> str:
        return self._webhook_status

    def _send_embed(self, title: str, color: int, fields: Optional[list[dict]] = None) -> bool:
        if not self.webhook_url:
            return False

        payload = {
            "content": None,
            "embeds": [
                {
                    "title": title,
                    "color": color,
                    "author": {"name": self.hostname},
                    "timestamp": format_iso_z(utc_now()),
                    "fields": fields or [],
                }
            ],
            "attachments": [],
        }

        data = json.dumps(payload).encode("utf-8")
        try:
            request = urllib.request.Request(
                self.webhook_url,
                data=data,
                method="POST",
                headers={
                    "Content-Type": "application/json; charset=utf-8",
                    "Accept": "application/json",
                    "User-Agent": self.REQUEST_USER_AGENT,
                },
            )
            with urllib.request.urlopen(request, timeout=self.timeout_seconds) as response:
                response.read()
                status = getattr(response, "status", None)
                log(f"Webhook delivered for '{title}' (status={status}).")
                return True
        except ValueError as error:
            self._webhook_status = f"disabled (invalid URL: {error})"
            self.webhook_url = None
            log(f"Webhook disabled due to invalid URL: {error}")
            return False
        except urllib.error.HTTPError as error:
            body = error.read().decode("utf-8", errors="replace").strip()
            if body:
                log(f"Webhook send failed ({error.code}): {body[:200]}")
            else:
                log(f"Webhook send failed ({error.code}): {error.reason}")
            return False
        except urllib.error.URLError as error:
            log(f"Webhook send failed: {error}")
            return False

    def started(self) -> bool:
        return self._send_embed("▶️ Monitoring Script Started", 65392)

    def stopped(self) -> bool:
        return self._send_embed("🛑 Monitoring Script Gracefully Stopped", 15158332)

    def outage_logged(self, start_utc: dt.datetime, end_utc: dt.datetime, duration_seconds: float) -> bool:
        start_local = start_utc.astimezone().strftime("%Y-%m-%d %H:%M:%S %Z")
        end_local = end_utc.astimezone().strftime("%Y-%m-%d %H:%M:%S %Z")
        fields = [
            {
                "name": "Start",
                "value": f"<t:{int(start_utc.timestamp())}:f>\nLocal Time: {start_local}",
            },
            {
                "name": "End",
                "value": f"<t:{int(end_utc.timestamp())}:f>\nLocal Time: {end_local}",
            },
            {
                "name": "Duration",
                "value": f"**{duration_seconds:.0f} Seconds**",
            },
        ]
        return self._send_embed("🚨 Network Outage Logged", 9109504, fields=fields)

    def interface_missing(self, interface: str) -> bool:
        fields = [{"name": "Interface", "value": interface[:1000]}]
        return self._send_embed("⚠️ Monitored Interface Missing", 15105570, fields=fields)

    def interface_found(self, interface: str) -> bool:
        fields = [{"name": "Interface", "value": interface[:1000]}]
        return self._send_embed("✅ Monitored Interface Found", 5763719, fields=fields)

    def log_path_fallback(self, configured_path: str, active_path: str, reason: str) -> bool:
        fields = [
            {"name": "Configured path", "value": configured_path[:1000]},
            {"name": "Active path", "value": active_path[:1000]},
            {"name": "Reason", "value": reason[:1000]},
        ]
        return self._send_embed("📝 Log Path Fallback Activated", 15844367, fields=fields)

    def reboot_diagnostics(
        self,
        link_up_seconds: Optional[float],
        ping_recover_seconds: Optional[float],
        ping_window_seconds: float,
        attempt: int,
        reboot_status: str,
        interface: str,
        internet_ip: str,
        note: Optional[str] = None,
    ) -> bool:
        if link_up_seconds is None:
            link_text = "N/A"
        else:
            link_text = f"{link_up_seconds:.3f}s"

        if ping_recover_seconds is None:
            ping_text = f"timeout after {ping_window_seconds:.3f}s"
        else:
            total = (link_up_seconds or 0.0) + ping_recover_seconds
            ping_text = f"{total:.3f}s (+{ping_recover_seconds:.3f}s)"

        fields = [
            {"name": f"{interface} link comes back up", "value": link_text},
            {"name": f"{internet_ip} ping recovers", "value": ping_text},
            {"name": "Attempt", "value": str(attempt)},
            {"name": "Reboot status", "value": reboot_status},
        ]
        if note:
            fields.append({"name": "Note", "value": note[:1000]})

        return self._send_embed("🔄 Router Reboot Diagnostics", 3447003, fields=fields)

    def test(self) -> bool:
        fields = [{"name": "Status", "value": "Manual webhook test trigger from router_watchdog.py"}]
        return self._send_embed("🧪 Webhook Test", 10181046, fields=fields)


def build_log_path_candidates(configured_path: str) -> list[pathlib.Path]:
    configured = pathlib.Path(configured_path).expanduser()
    filename = configured.name or DEFAULT_LOG_FILENAME
    candidates = [
        configured,
        pathlib.Path.cwd() / filename,
        pathlib.Path(__file__).resolve().parent / filename,
        GUARANTEED_LOG_DIRECTORY / filename,
    ]

    unique_candidates: list[pathlib.Path] = []
    seen: set[str] = set()
    for candidate in candidates:
        normalized = str(candidate.resolve())
        if normalized in seen:
            continue
        seen.add(normalized)
        unique_candidates.append(candidate)
    return unique_candidates


def create_csv_logger_with_fallback(
    configured_path: str,
    notifier: DiscordNotifier,
) -> CsvLogger:
    candidates = build_log_path_candidates(configured_path)
    configured_candidate = candidates[0]
    configured_error: Optional[str] = None
    all_errors: list[str] = []

    for index, candidate in enumerate(candidates):
        try:
            logger = CsvLogger(str(candidate))
            logger.ensure_writable()
        except OSError as error:
            error_text = f"{candidate}: {error}"
            if index == 0:
                configured_error = error_text
            all_errors.append(error_text)
            continue

        if index > 0:
            reason = configured_error or "configured path is not writable"
            log(
                f"Configured log path '{configured_candidate}' is not writable; "
                f"falling back to '{candidate}'."
            )
            log(f"Log path issue: {reason}")
            if notifier.webhook_url:
                notifier.log_path_fallback(
                    configured_path=str(configured_candidate),
                    active_path=str(candidate),
                    reason=reason,
                )

        return logger

    error_summary = " | ".join(all_errors) if all_errors else "unknown error"
    raise RuntimeError(f"Unable to initialize CSV logger using any fallback path: {error_summary}")


@dataclass
class InterfacePresenceTracker:
    interface: str
    internet_ip: str
    notifier: DiscordNotifier
    is_missing: Optional[bool] = None
    pending_webhook_events: list[str] = field(default_factory=list)

    def poll(self) -> bool:
        exists = interface_exists(self.interface)
        missing = not exists

        if self.is_missing is None:
            self.is_missing = missing
            if missing:
                self._record_transition("missing")
        elif missing != self.is_missing:
            self.is_missing = missing
            self._record_transition("missing" if missing else "found")

        self._flush_pending_webhooks()
        return exists

    def _record_transition(self, event: str) -> None:
        if event == "missing":
            log(f"Configured interface '{self.interface}' does not exist; waiting for it to appear.")
        else:
            log(f"Configured interface '{self.interface}' is now available.")
        self.pending_webhook_events.append(event)

    def _flush_pending_webhooks(self) -> None:
        if not self.pending_webhook_events:
            return
        if not self.notifier.webhook_url:
            self.pending_webhook_events.clear()
            return
        if not ping_once(self.internet_ip):
            return

        while self.pending_webhook_events:
            event = self.pending_webhook_events.pop(0)
            if event == "missing":
                self.notifier.interface_missing(self.interface)
            else:
                self.notifier.interface_found(self.interface)


@dataclass
class MonitorConfig:
    base_url: str
    username: str
    password: str
    router_ip: str
    internet_ip: str
    interface: str
    outage_threshold: float
    check_interval: float
    recovery_window: float
    recovery_initial_backoff: float
    recovery_max_backoff: float
    reboot_retry_delay: float
    router_timeout: int
    verbose_http: bool


def recover_outage(
    incident_id: int,
    outage_start_mono: float,
    outage_start_utc: dt.datetime,
    config: MonitorConfig,
    logger: CsvLogger,
    notifier: DiscordNotifier,
    interface_tracker: InterfacePresenceTracker,
) -> bool:
    attempt = 0
    reboots_sent = 0

    while not STOP.stopping:
        attempt += 1
        row_time = utc_now()
        router_ping_before = ping_once(config.router_ip)
        downtime_so_far = time.monotonic() - outage_start_mono

        reboot_status = "success"
        reboot_response = ""
        error_text = ""

        try:
            client = RouterClient(
                base_url=config.base_url,
                username=config.username,
                password=config.password,
                timeout=config.router_timeout,
                verbose=config.verbose_http,
            )
            client.login()
            reboot_response = client.reboot()
            reboots_sent += 1
            log(f"[incident {incident_id}] reboot attempt {attempt} accepted (response={reboot_response!r}).")
        except Exception as error:
            reboot_status = "failed"
            error_text = str(error)
            log(f"[incident {incident_id}] reboot attempt {attempt} failed: {error_text}")
            logger.append(
                {
                    "row_time_utc": format_iso_z(row_time),
                    "incident_id": incident_id,
                    "attempt": attempt,
                    "state": "reboot_request_failed",
                    "outage_start_utc": format_iso_z(outage_start_utc),
                    "downtime_seconds": downtime_so_far,
                    "reboots_sent_this_incident": reboots_sent,
                    "router_ping_before_reboot": router_ping_before,
                    "reboot_status": reboot_status,
                    "error": error_text,
                }
            )
            notifier.reboot_diagnostics(
                link_up_seconds=None,
                ping_recover_seconds=None,
                ping_window_seconds=config.recovery_window,
                attempt=attempt,
                reboot_status=reboot_status,
                interface=config.interface,
                internet_ip=config.internet_ip,
                note=error_text,
            )

            if ping_once(config.internet_ip):
                outage_end_utc = utc_now()
                downtime_seconds = time.monotonic() - outage_start_mono
                logger.append(
                    {
                        "row_time_utc": format_iso_z(outage_end_utc),
                        "incident_id": incident_id,
                        "attempt": attempt,
                        "state": "recovered_without_successful_reboot",
                        "outage_start_utc": format_iso_z(outage_start_utc),
                        "outage_end_utc": format_iso_z(outage_end_utc),
                        "downtime_seconds": downtime_seconds,
                        "reboots_sent_this_incident": reboots_sent,
                        "reboot_status": reboot_status,
                        "error": error_text,
                    }
                )
                notifier.outage_logged(outage_start_utc, outage_end_utc, downtime_seconds)
                return True

            time.sleep(config.reboot_retry_delay)
            continue

        log(f"[incident {incident_id}] waiting for {config.interface} to go down and back up...")
        link_up_seconds = wait_for_link_back_up(interface_tracker, config.check_interval)
        if link_up_seconds is None:
            logger.append(
                {
                    "row_time_utc": format_iso_z(utc_now()),
                    "incident_id": incident_id,
                    "attempt": attempt,
                    "state": "stopped_while_waiting_link",
                    "outage_start_utc": format_iso_z(outage_start_utc),
                    "downtime_seconds": time.monotonic() - outage_start_mono,
                    "reboots_sent_this_incident": reboots_sent,
                    "router_ping_before_reboot": router_ping_before,
                    "reboot_status": reboot_status,
                    "reboot_response": reboot_response,
                }
            )
            return False

        log(
            f"[incident {incident_id}] link back up after {link_up_seconds:.3f}s; "
            f"retrying {config.internet_ip} for {config.recovery_window:.1f}s..."
        )
        recovered, ping_recover_seconds, ping_attempts = wait_for_ping_recovery(
            host=config.internet_ip,
            timeout_seconds=config.recovery_window,
            initial_backoff=config.recovery_initial_backoff,
            max_backoff=config.recovery_max_backoff,
        )

        downtime_so_far = time.monotonic() - outage_start_mono
        if recovered and ping_recover_seconds is not None:
            outage_end_utc = utc_now()
            logger.append(
                {
                    "row_time_utc": format_iso_z(outage_end_utc),
                    "incident_id": incident_id,
                    "attempt": attempt,
                    "state": "recovered",
                    "outage_start_utc": format_iso_z(outage_start_utc),
                    "outage_end_utc": format_iso_z(outage_end_utc),
                    "downtime_seconds": downtime_so_far,
                    "reboots_sent_this_incident": reboots_sent,
                    "router_ping_before_reboot": router_ping_before,
                    "reboot_status": reboot_status,
                    "reboot_response": reboot_response,
                    "link_up_seconds_from_reboot": link_up_seconds,
                    "internet_recover_seconds_from_link_up": ping_recover_seconds,
                    "internet_recover_attempts": ping_attempts,
                }
            )
            notifier.reboot_diagnostics(
                link_up_seconds=link_up_seconds,
                ping_recover_seconds=ping_recover_seconds,
                ping_window_seconds=config.recovery_window,
                attempt=attempt,
                reboot_status=reboot_status,
                interface=config.interface,
                internet_ip=config.internet_ip,
            )
            notifier.outage_logged(outage_start_utc, outage_end_utc, downtime_so_far)
            log(f"[incident {incident_id}] internet recovered after {downtime_so_far:.3f}s.")
            return True

        logger.append(
            {
                "row_time_utc": format_iso_z(utc_now()),
                "incident_id": incident_id,
                "attempt": attempt,
                "state": "ping_recovery_timeout_rebooting_again",
                "outage_start_utc": format_iso_z(outage_start_utc),
                "downtime_seconds": downtime_so_far,
                "reboots_sent_this_incident": reboots_sent,
                "router_ping_before_reboot": router_ping_before,
                "reboot_status": reboot_status,
                "reboot_response": reboot_response,
                "link_up_seconds_from_reboot": link_up_seconds,
                "internet_recover_attempts": ping_attempts,
                "error": f"Ping {config.internet_ip} did not recover in {config.recovery_window:.1f}s",
            }
        )
        notifier.reboot_diagnostics(
            link_up_seconds=link_up_seconds,
            ping_recover_seconds=None,
            ping_window_seconds=config.recovery_window,
            attempt=attempt,
            reboot_status="recovery_timeout",
            interface=config.interface,
            internet_ip=config.internet_ip,
        )
        log(f"[incident {incident_id}] internet still down; triggering another reboot attempt.")

    return False


def monitor_loop(
    config: MonitorConfig,
    logger: CsvLogger,
    notifier: DiscordNotifier,
    interface_tracker: InterfacePresenceTracker,
) -> int:
    incident_counter = 0
    internet_seen_working = ping_once(config.internet_ip)
    outage_start_mono: Optional[float] = None
    outage_start_utc: Optional[dt.datetime] = None
    waiting_for_interface_after_outage = False

    if internet_seen_working:
        log(f"Initial connectivity check succeeded ({config.internet_ip}).")
    else:
        log(f"Initial connectivity check failed ({config.internet_ip}); waiting for first success.")

    while not STOP.stopping:
        interface_available = interface_tracker.poll()
        if waiting_for_interface_after_outage and interface_available:
            waiting_for_interface_after_outage = False
            log(f"Configured interface '{config.interface}' returned; outage recovery can proceed.")

        internet_ok = ping_once(config.internet_ip)
        now_mono = time.monotonic()

        if internet_ok:
            if outage_start_mono is not None:
                log("Internet recovered before outage threshold; clearing failure timer.")
            outage_start_mono = None
            outage_start_utc = None
            waiting_for_interface_after_outage = False
            internet_seen_working = True
            time.sleep(config.check_interval)
            continue

        if not internet_seen_working:
            time.sleep(config.check_interval)
            continue

        if outage_start_mono is None:
            outage_start_mono = now_mono
            outage_start_utc = utc_now()
            log(
                f"Internet failure detected ({config.internet_ip}); "
                f"waiting {config.outage_threshold:.1f}s before rebooting."
            )
            time.sleep(config.check_interval)
            continue

        failure_duration = now_mono - outage_start_mono
        if failure_duration < config.outage_threshold:
            time.sleep(config.check_interval)
            continue

        if not interface_available:
            if not waiting_for_interface_after_outage:
                waiting_for_interface_after_outage = True
                log(
                    f"Outage threshold reached but interface '{config.interface}' is missing; "
                    "waiting before triggering router reboot."
                )
            time.sleep(config.check_interval)
            continue

        incident_counter += 1
        log(f"Outage threshold reached; starting incident {incident_counter}.")
        recovered = recover_outage(
            incident_id=incident_counter,
            outage_start_mono=outage_start_mono,
            outage_start_utc=outage_start_utc,
            config=config,
            logger=logger,
            notifier=notifier,
            interface_tracker=interface_tracker,
        )

        outage_start_mono = None
        outage_start_utc = None
        internet_seen_working = ping_once(config.internet_ip) or recovered
        time.sleep(config.check_interval)

    return 0


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description=(
            "Watch internet connectivity and auto-reboot router when 1.1.1.1 "
            "fails continuously for 30s (configurable)."
        )
    )
    parser.add_argument(
        "--router",
        default=os.environ.get("ROUTER", "192.168.1.1"),
        help="Router host or URL for web reboot API",
    )
    parser.add_argument(
        "--router-ip",
        default=os.environ.get("ROUTER_IP", "192.168.1.1"),
        help="Router IP for reachability checks",
    )
    parser.add_argument(
        "--internet-ip",
        default=os.environ.get("INTERNET_IP", "1.1.1.1"),
        help="Internet probe IP (default: 1.1.1.1)",
    )
    parser.add_argument(
        "--interface",
        default=os.environ.get("INTERFACE", "eth0"),
        help="Interface to watch for link down/up",
    )
    parser.add_argument(
        "--username",
        default=os.environ.get("ROUTER_USERNAME", "admin"),
        help="Router admin username",
    )
    parser.add_argument(
        "--password",
        default=os.environ.get("ROUTER_PASSWORD", "admin"),
        help="Router admin password",
    )
    parser.add_argument(
        "--outage-threshold",
        type=float,
        default=os.environ.get("OUTAGE_THRESHOLD_SECONDS", "30"),
        help="Seconds of continuous failure before reboot",
    )
    parser.add_argument(
        "--check-interval",
        type=float,
        default=os.environ.get("CHECK_INTERVAL_SECONDS", "1"),
        help="Base monitor polling interval in seconds",
    )
    parser.add_argument(
        "--recovery-window",
        type=float,
        default=os.environ.get("RECOVERY_WINDOW_SECONDS", "50"),
        help="Seconds to retry internet ping after link up",
    )
    parser.add_argument(
        "--recovery-initial-backoff",
        type=float,
        default=os.environ.get("RECOVERY_INITIAL_BACKOFF_SECONDS", "1"),
        help="Initial backoff between recovery ping attempts",
    )
    parser.add_argument(
        "--recovery-max-backoff",
        type=float,
        default=os.environ.get("RECOVERY_MAX_BACKOFF_SECONDS", "6"),
        help="Maximum backoff between recovery ping attempts",
    )
    parser.add_argument(
        "--reboot-retry-delay",
        type=float,
        default=os.environ.get("REBOOT_RETRY_DELAY_SECONDS", "5"),
        help="Delay before another reboot attempt after failed reboot request",
    )
    parser.add_argument(
        "--router-timeout",
        type=int,
        default=os.environ.get("ROUTER_HTTP_TIMEOUT_SECONDS", "10"),
        help="HTTP timeout for router login/reboot requests",
    )
    parser.add_argument(
        "--log-csv",
        default=os.environ.get("LOG_CSV_PATH", DEFAULT_LOG_FILENAME),
        help="CSV path for outage attempt log",
    )
    parser.add_argument(
        "--discord-webhook",
        default=os.environ.get("DISCORD_WEBHOOK_URL", ""),
        help="Discord webhook URL (or set DISCORD_WEBHOOK_URL env var)",
    )
    parser.add_argument(
        "--test-webhook",
        action="store_true",
        help="Send one Discord webhook test embed and exit",
    )
    parser.add_argument(
        "--test-webhook-flow",
        action="store_true",
        help=(
            "Send a simulated outage/reboot webhook flow and exit "
            "(includes repeated reboot diagnostics before recovery)"
        ),
    )
    parser.add_argument(
        "--test-webhook-all",
        action="store_true",
        help="Send one example of every webhook type and exit",
    )
    parser.add_argument(
        "--test-webhook-reboots",
        type=int,
        default=3,
        help="Number of simulated reboot attempts for --test-webhook-flow (default: 3)",
    )
    parser.add_argument("--verbose-http", action="store_true", help="Print detailed router HTTP requests")
    return parser


def validate_args(args: argparse.Namespace) -> None:
    if args.outage_threshold <= 0:
        raise ValueError("--outage-threshold must be > 0")
    if args.check_interval <= 0:
        raise ValueError("--check-interval must be > 0")
    if args.recovery_window <= 0:
        raise ValueError("--recovery-window must be > 0")
    if args.recovery_initial_backoff <= 0:
        raise ValueError("--recovery-initial-backoff must be > 0")
    if args.recovery_max_backoff < args.recovery_initial_backoff:
        raise ValueError("--recovery-max-backoff must be >= --recovery-initial-backoff")
    if args.reboot_retry_delay < 0:
        raise ValueError("--reboot-retry-delay must be >= 0")
    if args.router_timeout <= 0:
        raise ValueError("--router-timeout must be > 0")
    if args.test_webhook_reboots <= 0:
        raise ValueError("--test-webhook-reboots must be > 0")


def _run_test_event(name: str, sender) -> bool:
    log(f"Sending webhook test event: {name}")
    ok = sender()
    if not ok:
        log(f"Webhook test event failed: {name}")
    return ok


def run_webhook_test_all(notifier: DiscordNotifier, interface: str, internet_ip: str) -> bool:
    now = utc_now()
    start_utc = now - dt.timedelta(minutes=4, seconds=18)
    end_utc = now - dt.timedelta(minutes=1, seconds=2)
    duration_seconds = (end_utc - start_utc).total_seconds()

    events = [
        ("script started", notifier.started),
        ("generic test", notifier.test),
        ("interface missing", lambda: notifier.interface_missing(interface)),
        ("interface found", lambda: notifier.interface_found(interface)),
        (
            "log path fallback",
            lambda: notifier.log_path_fallback(
                configured_path="/var/log/router_watchdog_events.csv",
                active_path=str(pathlib.Path.cwd() / DEFAULT_LOG_FILENAME),
                reason="simulated permission denied on configured path",
            ),
        ),
        (
            "reboot diagnostics",
            lambda: notifier.reboot_diagnostics(
                link_up_seconds=7.320,
                ping_recover_seconds=10.640,
                ping_window_seconds=50.0,
                attempt=1,
                reboot_status="success",
                interface=interface,
                internet_ip=internet_ip,
                note="simulated successful reboot recovery",
            ),
        ),
        (
            "outage logged",
            lambda: notifier.outage_logged(
                start_utc=start_utc,
                end_utc=end_utc,
                duration_seconds=duration_seconds,
            ),
        ),
        ("script stopped", notifier.stopped),
    ]

    for name, sender in events:
        if not _run_test_event(name, sender):
            return False
    return True


def run_webhook_test_flow(
    notifier: DiscordNotifier,
    interface: str,
    internet_ip: str,
    reboot_attempts: int,
) -> bool:
    start_utc = utc_now() - dt.timedelta(seconds=90 + (reboot_attempts * 35))
    if not _run_test_event("script started", notifier.started):
        return False

    for attempt in range(1, reboot_attempts + 1):
        if attempt < reboot_attempts:
            if not _run_test_event(
                f"reboot diagnostics attempt {attempt}/{reboot_attempts}",
                lambda current_attempt=attempt: notifier.reboot_diagnostics(
                    link_up_seconds=6.0 + current_attempt,
                    ping_recover_seconds=None,
                    ping_window_seconds=50.0,
                    attempt=current_attempt,
                    reboot_status="recovery_timeout",
                    interface=interface,
                    internet_ip=internet_ip,
                    note=f"simulated: internet still down after reboot attempt {current_attempt}",
                ),
            ):
                return False
            continue

        if not _run_test_event(
            f"reboot diagnostics attempt {attempt}/{reboot_attempts}",
            lambda current_attempt=attempt: notifier.reboot_diagnostics(
                link_up_seconds=5.8,
                ping_recover_seconds=11.2,
                ping_window_seconds=50.0,
                attempt=current_attempt,
                reboot_status="success",
                interface=interface,
                internet_ip=internet_ip,
                note="simulated: connectivity recovered",
            ),
        ):
            return False

    end_utc = utc_now()
    duration_seconds = (end_utc - start_utc).total_seconds()
    if not _run_test_event(
        "outage logged",
        lambda: notifier.outage_logged(
            start_utc=start_utc,
            end_utc=end_utc,
            duration_seconds=duration_seconds,
        ),
    ):
        return False

    if not _run_test_event("script stopped", notifier.stopped):
        return False

    return True


def main() -> int:
    signal.signal(signal.SIGINT, handle_signal)
    signal.signal(signal.SIGTERM, handle_signal)

    auto_load_dotenv()
    args = build_parser().parse_args()
    try:
        validate_args(args)
    except ValueError as error:
        print(f"ERROR: {error}", file=sys.stderr)
        return 2

    test_mode_count = sum(
        bool(mode)
        for mode in (
            args.test_webhook,
            args.test_webhook_flow,
            args.test_webhook_all,
        )
    )
    if test_mode_count > 1:
        print(
            "ERROR: Choose only one of --test-webhook, --test-webhook-flow, or --test-webhook-all.",
            file=sys.stderr,
        )
        return 2
    test_mode_active = test_mode_count == 1

    try:
        if not test_mode_active:
            require_command("ping")
            require_command("ip")
    except RuntimeError as error:
        print(f"ERROR: {error}", file=sys.stderr)
        return 2

    config = MonitorConfig(
        base_url=normalize_base_url(args.router),
        username=args.username,
        password=args.password,
        router_ip=args.router_ip,
        internet_ip=args.internet_ip,
        interface=args.interface,
        outage_threshold=args.outage_threshold,
        check_interval=args.check_interval,
        recovery_window=args.recovery_window,
        recovery_initial_backoff=args.recovery_initial_backoff,
        recovery_max_backoff=args.recovery_max_backoff,
        reboot_retry_delay=args.reboot_retry_delay,
        router_timeout=args.router_timeout,
        verbose_http=args.verbose_http,
    )
    notifier = DiscordNotifier(args.discord_webhook.strip() or None)
    if test_mode_active:
        log(f"Discord webhook: {notifier.webhook_status}")
        if notifier.webhook_url is None:
            print(f"ERROR: Cannot test webhook because it is {notifier.webhook_status}.", file=sys.stderr)
            return 2
        if args.test_webhook:
            success = _run_test_event("generic test", notifier.test)
        elif args.test_webhook_flow:
            success = run_webhook_test_flow(
                notifier=notifier,
                interface=args.interface,
                internet_ip=args.internet_ip,
                reboot_attempts=args.test_webhook_reboots,
            )
        else:
            success = run_webhook_test_all(
                notifier=notifier,
                interface=args.interface,
                internet_ip=args.internet_ip,
            )

        if success:
            log("Webhook test completed successfully.")
            return 0
        print("ERROR: Webhook test failed. Check network access and webhook URL.", file=sys.stderr)
        return 1
    try:
        logger = create_csv_logger_with_fallback(
            configured_path=args.log_csv,
            notifier=notifier,
        )
    except RuntimeError as error:
        print(f"ERROR: {error}", file=sys.stderr)
        return 2
    interface_tracker = InterfacePresenceTracker(
        interface=config.interface,
        internet_ip=config.internet_ip,
        notifier=notifier,
    )

    log("Router watchdog starting.")
    log(f"CSV logging to: {logger.path}")
    log(f"Discord webhook: {notifier.webhook_status}")
    notifier.started()
    try:
        return monitor_loop(config, logger, notifier, interface_tracker)
    finally:
        notifier.stopped()
        log("Router watchdog stopped.")


if __name__ == "__main__":
    raise SystemExit(main())
