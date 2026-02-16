#!/usr/bin/env python3

import argparse
import csv
import dataclasses
import datetime as dt
import pathlib
import shutil
import subprocess
import sys
import time
from typing import Optional

from router_reboot import RouterClient, normalize_base_url


EVENT_KEYS = [
    "ping_router_fails",
    "iface_down_or_no_route",
    "link_back_up",
    "ping_router_recovers",
    "ping_internet_recovers",
    "dns_http_204_recovers",
]

EVENT_LABELS = {
    "ping_router_fails": "1) ping 192.168.1.1 fails",
    "iface_down_or_no_route": "2) eth0 down OR no route to router",
    "link_back_up": "3) eth0 link comes back up",
    "ping_router_recovers": "4) 192.168.1.1 ping recovers",
    "ping_internet_recovers": "5) 1.1.1.1 ping recovers",
    "dns_http_204_recovers": "6) curl generate_204 succeeds",
}


@dataclasses.dataclass
class InterfaceSnapshot:
    admin_up: Optional[bool]
    link_up: Optional[bool]
    operstate: Optional[str]


@dataclasses.dataclass
class IterationResult:
    iteration: int
    started_at_utc: str
    reboot_response: str
    event_times: dict[str, Optional[float]]

    @property
    def timed_out(self) -> bool:
        return any(self.event_times[event] is None for event in EVENT_KEYS)


def run_command(command: list[str], timeout: int = 4) -> subprocess.CompletedProcess[str]:
    return subprocess.run(command, capture_output=True, text=True, timeout=timeout, check=False)


def require_command(name: str) -> None:
    if shutil.which(name) is None:
        raise RuntimeError(f"Required command not found in PATH: {name}")


def ping_once(host: str, timeout_seconds: int = 1) -> bool:
    try:
        result = run_command(["ping", "-n", "-c", "1", "-W", str(timeout_seconds), host], timeout=timeout_seconds + 2)
    except subprocess.TimeoutExpired:
        return False
    return result.returncode == 0


def has_route(host: str) -> bool:
    try:
        result = run_command(["ip", "route", "get", host], timeout=3)
    except subprocess.TimeoutExpired:
        return False
    return result.returncode == 0


def get_interface_snapshot(interface: str) -> InterfaceSnapshot:
    result = run_command(["ip", "-o", "link", "show", "dev", interface], timeout=3)
    if result.returncode != 0:
        message = result.stderr.strip() or result.stdout.strip() or "unknown error"
        raise RuntimeError(f"Unable to inspect interface {interface!r}: {message}")

    line = result.stdout.strip()
    flags: set[str] = set()
    if "<" in line and ">" in line:
        flags_part = line.split("<", 1)[1].split(">", 1)[0]
        flags = {flag.strip() for flag in flags_part.split(",") if flag.strip()}

    admin_up: Optional[bool] = None
    link_up: Optional[bool] = None
    if flags:
        admin_up = "UP" in flags
        link_up = "LOWER_UP" in flags

    operstate: Optional[str] = None
    tokens = line.split()
    if "state" in tokens:
        index = tokens.index("state")
        if index + 1 < len(tokens):
            operstate = tokens[index + 1].lower()

    carrier_path = pathlib.Path(f"/sys/class/net/{interface}/carrier")
    if carrier_path.exists():
        carrier_value = carrier_path.read_text().strip()
        if carrier_value == "0":
            link_up = False
        elif carrier_value == "1":
            link_up = True

    return InterfaceSnapshot(admin_up=admin_up, link_up=link_up, operstate=operstate)


def interface_is_down(snapshot: InterfaceSnapshot) -> bool:
    if snapshot.admin_up is False:
        return True
    if snapshot.link_up is False:
        return True
    if snapshot.operstate in {"down", "dormant", "lowerlayerdown", "notpresent"}:
        return True
    return False


def curl_generate_204(url: str, timeout_seconds: int) -> bool:
    try:
        result = run_command(
            [
                "curl",
                "-o",
                "/dev/null",
                "-sS",
                "-L",
                "--max-time",
                str(timeout_seconds),
                "-w",
                "%{http_code}",
                url,
            ],
            timeout=timeout_seconds + 2,
        )
    except subprocess.TimeoutExpired:
        return False
    return result.returncode == 0 and result.stdout.strip() == "204"


def format_seconds(value: Optional[float]) -> str:
    return "N/A" if value is None else f"{value:.3f}s"


def wait_for_ready(router_ip: str, internet_ip: str, url: str, timeout_seconds: int, poll_interval: float) -> bool:
    deadline = time.monotonic() + timeout_seconds
    while time.monotonic() < deadline:
        if ping_once(router_ip) and ping_once(internet_ip) and curl_generate_204(url, timeout_seconds=4):
            return True
        time.sleep(poll_interval)
    return False


def capture_iteration(
    iteration: int,
    base_url: str,
    username: str,
    password: str,
    router_ip: str,
    internet_ip: str,
    interface: str,
    poll_interval: float,
    max_wait_seconds: int,
    verbose_http: bool,
    connectivity_url: str,
) -> IterationResult:
    client = RouterClient(
        base_url=base_url,
        username=username,
        password=password,
        timeout=10,
        verbose=verbose_http,
    )

    client.login()
    started_at_utc = dt.datetime.now(dt.timezone.utc).isoformat()
    start = time.monotonic()
    reboot_response = client.reboot()

    event_times = {event: None for event in EVENT_KEYS}
    link_seen_down = False
    deadline = start + max_wait_seconds

    while time.monotonic() <= deadline:
        now = time.monotonic()
        elapsed = now - start

        snapshot = get_interface_snapshot(interface)
        route_ok = has_route(router_ip)
        router_ping_ok = ping_once(router_ip)

        if event_times["ping_router_fails"] is None and not router_ping_ok:
            event_times["ping_router_fails"] = elapsed

        down_or_no_route = interface_is_down(snapshot) or (not route_ok)
        if event_times["iface_down_or_no_route"] is None and down_or_no_route:
            event_times["iface_down_or_no_route"] = elapsed

        if snapshot.link_up is False:
            link_seen_down = True
        if event_times["link_back_up"] is None and link_seen_down and snapshot.link_up is True:
            event_times["link_back_up"] = elapsed

        if (
            event_times["ping_router_recovers"] is None
            and event_times["ping_router_fails"] is not None
            and router_ping_ok
        ):
            event_times["ping_router_recovers"] = elapsed

        if (
            event_times["ping_internet_recovers"] is None
            and event_times["ping_router_recovers"] is not None
            and ping_once(internet_ip)
        ):
            event_times["ping_internet_recovers"] = elapsed

        if (
            event_times["dns_http_204_recovers"] is None
            and event_times["ping_internet_recovers"] is not None
            and curl_generate_204(connectivity_url, timeout_seconds=6)
        ):
            event_times["dns_http_204_recovers"] = elapsed

        if all(event_times[key] is not None for key in EVENT_KEYS):
            break

        time.sleep(poll_interval)

    return IterationResult(
        iteration=iteration,
        started_at_utc=started_at_utc,
        reboot_response=reboot_response,
        event_times=event_times,
    )


def print_iteration_result(result: IterationResult) -> None:
    print(f"\nIteration {result.iteration}: reboot response={result.reboot_response!r}")
    for event in EVENT_KEYS:
        print(f"  {EVENT_LABELS[event]} -> {format_seconds(result.event_times[event])}")
    if result.timed_out:
        print("  Status -> incomplete (one or more milestones not observed before timeout)")
    else:
        print("  Status -> complete")


def write_csv(path: str, results: list[IterationResult]) -> None:
    fieldnames = ["iteration", "started_at_utc", "reboot_response", *EVENT_KEYS, "timed_out"]
    with open(path, "w", newline="", encoding="utf-8") as handle:
        writer = csv.DictWriter(handle, fieldnames=fieldnames)
        writer.writeheader()
        for result in results:
            row = {
                "iteration": result.iteration,
                "started_at_utc": result.started_at_utc,
                "reboot_response": result.reboot_response,
                "timed_out": str(result.timed_out).lower(),
            }
            for event in EVENT_KEYS:
                row[event] = "" if result.event_times[event] is None else f"{result.event_times[event]:.3f}"
            writer.writerow(row)


def print_summary(results: list[IterationResult]) -> None:
    print("\n=== Summary (seconds) ===")
    for event in EVENT_KEYS:
        values = [result.event_times[event] for result in results if result.event_times[event] is not None]
        if not values:
            avg_text = "N/A"
            min_text = "N/A"
            max_text = "N/A"
        else:
            avg_text = f"{(sum(values) / len(values)):.3f}"
            min_text = f"{min(values):.3f}"
            max_text = f"{max(values):.3f}"
        print(f"{EVENT_LABELS[event]}: avg={avg_text}, min={min_text}, max={max_text}")


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="Reboot router repeatedly and measure recovery milestones for LAN/WAN/DNS connectivity."
    )
    parser.add_argument("--iterations", type=int, default=3, help="How many reboot loops to run (default: 3)")
    parser.add_argument("--router", default="192.168.1.1", help="Router host or URL used for web login/reboot")
    parser.add_argument("--router-ip", default="192.168.1.1", help="Router IP used for ping/route checks")
    parser.add_argument("--internet-ip", default="1.1.1.1", help="Internet IP used for recovery ping checks")
    parser.add_argument("--interface", default="eth0", help="Network interface to monitor (default: eth0)")
    parser.add_argument("--username", default="admin", help="Router admin username")
    parser.add_argument("--password", default="admin", help="Router admin password")
    parser.add_argument("--poll-interval", type=float, default=0.5, help="Polling interval in seconds (default: 0.5)")
    parser.add_argument(
        "--max-wait",
        type=int,
        default=240,
        help="Max seconds to wait for all milestones per reboot (default: 240)",
    )
    parser.add_argument(
        "--ready-timeout",
        type=int,
        default=180,
        help="Max seconds to wait for baseline connectivity before each reboot (default: 180)",
    )
    parser.add_argument(
        "--connectivity-url",
        default="https://www.gstatic.com/generate_204",
        help="HTTP URL used for DNS+HTTP recovery test",
    )
    parser.add_argument("--csv", default="reboot_timings.csv", help="Output CSV path")
    parser.add_argument("--verbose-http", action="store_true", help="Print router HTTP request details")
    return parser


def main() -> int:
    args = build_parser().parse_args()
    if args.iterations <= 0:
        print("ERROR: --iterations must be greater than 0", file=sys.stderr)
        return 1
    if args.poll_interval <= 0:
        print("ERROR: --poll-interval must be greater than 0", file=sys.stderr)
        return 1

    for command in ("ip", "ping", "curl"):
        require_command(command)

    base_url = normalize_base_url(args.router)

    results: list[IterationResult] = []
    for iteration in range(1, args.iterations + 1):
        print(f"\n=== Iteration {iteration}/{args.iterations} ===")
        print("Waiting for baseline connectivity before reboot...")
        if not wait_for_ready(
            router_ip=args.router_ip,
            internet_ip=args.internet_ip,
            url=args.connectivity_url,
            timeout_seconds=args.ready_timeout,
            poll_interval=args.poll_interval,
        ):
            print(
                "ERROR: baseline connectivity did not recover in time before reboot attempt; aborting.",
                file=sys.stderr,
            )
            break

        print("Triggering router reboot and collecting timings...")
        try:
            result = capture_iteration(
                iteration=iteration,
                base_url=base_url,
                username=args.username,
                password=args.password,
                router_ip=args.router_ip,
                internet_ip=args.internet_ip,
                interface=args.interface,
                poll_interval=args.poll_interval,
                max_wait_seconds=args.max_wait,
                verbose_http=args.verbose_http,
                connectivity_url=args.connectivity_url,
            )
        except Exception as exc:
            print(f"ERROR: iteration {iteration} failed: {exc}", file=sys.stderr)
            break

        results.append(result)
        print_iteration_result(result)

    if not results:
        return 1

    write_csv(args.csv, results)
    print_summary(results)
    print(f"\nSaved results to {args.csv}")

    return 0 if len(results) == args.iterations else 1


if __name__ == "__main__":
    raise SystemExit(main())
