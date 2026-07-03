#!/usr/bin/env python3
"""
macOS AI agent resource hog watcher.

This daemon watches memory pressure trends and terminates only explicitly
expendable GUI app bundles when pressure is high enough to threaten agent
continuity. It fails closed: no exact bundle root, no kill.
"""

from __future__ import annotations

import argparse
import ctypes
import fcntl
import json
import os
import plistlib
import re
import signal
import subprocess
import sys
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Iterable


DEFAULT_STATE_DIR = Path.home() / ".agent-resource-hog-watcher"
DEFAULT_LOG = DEFAULT_STATE_DIR / "logs/resource-hog-watcher.log"
DEFAULT_STATUS = DEFAULT_STATE_DIR / "logs/resource-hog-watcher.status.json"
DEFAULT_LOCK = DEFAULT_STATE_DIR / "run/resource-hog-watcher.lock"
LABEL = "ai.100yen.resource-hog-watcher"


@dataclass(frozen=True)
class Target:
    bundle_id: str
    name: str
    tier: int
    role: str


TARGETS = (
    Target("com.google.Chrome", "Google Chrome", 1, "browser"),
    Target("com.brave.Browser", "Brave Browser", 1, "browser"),
    Target("com.apple.Safari", "Safari", 1, "browser"),
    Target("com.hnc.Discord", "Discord", 2, "chat"),
    Target("dev.lovable.build", "Lovable", 2, "builder"),
    Target("com.evaos.workbench", "evaOS Workbench", 2, "workbench"),
    Target("ru.keepcoder.Telegram", "Telegram", 3, "lifeline"),
    Target("com.apple.MobileSMS", "Messages", 3, "lifeline"),
)

TARGET_BY_ID = {target.bundle_id: target for target in TARGETS}

PROTECTED_PATH_MARKERS = (
    "/.openclaw/",
    "/Codex.app/",
    "/Terminal.app/",
    "/iTerm.app/",
    "/Visual Studio Code.app/",
    "/Applications/Claude.app/",
    "/Applications/ChatGPT.app/",
)

PROC_PIDPATH_MAXSIZE = 4096
LIBC = ctypes.CDLL("/usr/lib/libSystem.B.dylib")
PROC_PIDPATH = LIBC.proc_pidpath
PROC_PIDPATH.argtypes = [ctypes.c_int, ctypes.c_void_p, ctypes.c_uint32]
PROC_PIDPATH.restype = ctypes.c_int


@dataclass
class Sample:
    ts: float
    total_pages: int
    page_size: int
    free_pages: int
    inactive_pages: int
    speculative_pages: int
    purgeable_pages: int
    compressor_pages: int
    compressions: int
    decompressions: int
    pageouts: int
    swapouts: int
    pressure_value: int
    swap_used_mb: float | None

    @property
    def free_pct(self) -> float:
        return ((self.free_pages + self.speculative_pages) / self.total_pages) * 100

    @property
    def reclaimable_pct(self) -> float:
        reclaimable_pages = (
            self.free_pages
            + self.inactive_pages
            + self.speculative_pages
            + self.purgeable_pages
        )
        return (reclaimable_pages / self.total_pages) * 100

    @property
    def compressor_pct(self) -> float:
        return (self.compressor_pages / self.total_pages) * 100


@dataclass
class Rates:
    seconds: float
    pageouts_per_s: float
    swapouts_per_s: float
    compressions_per_s: float
    decompressions_per_s: float


@dataclass
class ProcessInfo:
    pid: int
    ppid: int
    rss_kb: int
    executable_path: str
    bundle_root: str
    bundle_id: str
    target: Target


def run_command(args: list[str], timeout: float = 3.0) -> str:
    try:
        result = subprocess.run(
            args,
            check=False,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            timeout=timeout,
        )
    except subprocess.TimeoutExpired:
        return ""
    if result.returncode != 0:
        return ""
    return result.stdout


def parse_vm_stat(output: str) -> tuple[int, dict[str, int]]:
    page_size_match = re.search(r"page size of (\d+) bytes", output)
    if not page_size_match:
        raise RuntimeError("vm_stat output did not include page size")
    page_size = int(page_size_match.group(1))

    values: dict[str, int] = {}
    for line in output.splitlines():
        if ":" not in line:
            continue
        name, value = line.split(":", 1)
        key = re.sub(r"[^a-z0-9]+", "_", name.lower().strip().strip('"')).strip("_")
        value_match = re.search(r"(-?\d+)", value.replace(".", ""))
        if value_match:
            values[key] = int(value_match.group(1))
    return page_size, values


def parse_sysctl_int(name: str) -> int:
    output = run_command(["/usr/sbin/sysctl", name], timeout=1.5)
    match = re.search(r":\s*(-?\d+)", output)
    return int(match.group(1)) if match else 0


def parse_swap_used_mb() -> float | None:
    output = run_command(["/usr/sbin/sysctl", "vm.swapusage"], timeout=1.5)
    match = re.search(r"used\s*=\s*([0-9.]+)M", output)
    return float(match.group(1)) if match else None


def collect_sample() -> Sample:
    vm_output = run_command(["/usr/bin/vm_stat"], timeout=2.0)
    page_size, values = parse_vm_stat(vm_output)
    memsize = parse_sysctl_int("hw.memsize")
    total_pages = max(1, memsize // page_size)
    pressure = parse_sysctl_int("vm.memory_pressure")
    return Sample(
        ts=time.time(),
        total_pages=total_pages,
        page_size=page_size,
        free_pages=values.get("pages_free", 0),
        inactive_pages=values.get("pages_inactive", 0),
        speculative_pages=values.get("pages_speculative", 0),
        purgeable_pages=values.get("pages_purgeable", 0),
        compressor_pages=values.get("pages_occupied_by_compressor", 0),
        compressions=values.get("compressions", 0),
        decompressions=values.get("decompressions", 0),
        pageouts=values.get("pageouts", 0),
        swapouts=values.get("swapouts", 0),
        pressure_value=pressure,
        swap_used_mb=parse_swap_used_mb(),
    )


def rates_between(previous: Sample, current: Sample) -> Rates:
    seconds = max(0.001, current.ts - previous.ts)
    return Rates(
        seconds=seconds,
        pageouts_per_s=max(0, current.pageouts - previous.pageouts) / seconds,
        swapouts_per_s=max(0, current.swapouts - previous.swapouts) / seconds,
        compressions_per_s=max(0, current.compressions - previous.compressions) / seconds,
        decompressions_per_s=max(0, current.decompressions - previous.decompressions) / seconds,
    )


def classify_pressure(
    sample: Sample,
    rates: Rates,
    warning_streak: int,
    critical_streak: int,
    warn_samples: int,
) -> tuple[str | None, str, int, int]:
    critical_now = (
        rates.swapouts_per_s >= 75
        or rates.pageouts_per_s >= 300
        or (rates.swapouts_per_s >= 25 and sample.reclaimable_pct <= 8)
        or (rates.pageouts_per_s >= 150 and sample.reclaimable_pct <= 6)
    )
    warning_now = (
        rates.swapouts_per_s >= 10
        or rates.pageouts_per_s >= 50
    )

    if critical_now:
        critical_streak += 1
        warning_streak += 1
        return "critical", "critical pressure or swap/pageout trend", warning_streak, critical_streak

    critical_streak = 0
    warning_streak = warning_streak + 1 if warning_now else 0
    if warning_streak >= warn_samples:
        return "warning", "sustained warning pressure trend", warning_streak, critical_streak

    return None, "normal", warning_streak, critical_streak


def recovered(sample: Sample, rates: Rates) -> bool:
    return (
        sample.pressure_value == 0
        and sample.reclaimable_pct >= 10
        and rates.swapouts_per_s < 2
        and rates.pageouts_per_s < 5
    )


def proc_pidpath(pid: int) -> str:
    buf = ctypes.create_string_buffer(PROC_PIDPATH_MAXSIZE)
    n = PROC_PIDPATH(pid, buf, PROC_PIDPATH_MAXSIZE)
    if n <= 0:
        return ""
    return buf.value.decode("utf-8", "replace")


def outermost_app_bundle(path: str) -> str | None:
    parts = Path(path).parts
    for index, part in enumerate(parts):
        if part.endswith(".app"):
            root = Path(*parts[: index + 1])
            return str(root)
    return None


def bundle_id_for_root(bundle_root: str) -> str | None:
    info_plist = Path(bundle_root) / "Contents/Info.plist"
    try:
        with info_plist.open("rb") as handle:
            info = plistlib.load(handle)
    except Exception:
        return None
    value = info.get("CFBundleIdentifier")
    return str(value) if value else None


def realpath(path: str) -> str:
    return os.path.realpath(path)


def path_is_inside(path: str, root: str) -> bool:
    try:
        return os.path.commonpath([realpath(path), realpath(root)]) == realpath(root)
    except ValueError:
        return False


def ps_rows() -> Iterable[tuple[int, int, int]]:
    output = run_command(["/bin/ps", "-axo", "pid=,ppid=,rss="], timeout=2.0)
    for line in output.splitlines():
        fields = line.split()
        if len(fields) < 3:
            continue
        try:
            yield int(fields[0]), int(fields[1]), int(fields[2])
        except ValueError:
            continue


def is_protected_path(path: str) -> bool:
    return any(marker in path for marker in PROTECTED_PATH_MARKERS)


def inventory_targets(max_tier: int) -> list[ProcessInfo]:
    processes: list[ProcessInfo] = []
    for pid, ppid, rss_kb in ps_rows():
        if pid <= 1:
            continue
        executable_path = proc_pidpath(pid)
        if not executable_path:
            continue
        if is_protected_path(executable_path):
            continue

        bundle_root = outermost_app_bundle(executable_path)
        if not bundle_root:
            continue
        bundle_id = bundle_id_for_root(bundle_root)
        if not bundle_id or bundle_id not in TARGET_BY_ID:
            continue

        target = TARGET_BY_ID[bundle_id]
        if target.tier > max_tier:
            continue
        if not path_is_inside(executable_path, bundle_root):
            continue

        processes.append(
            ProcessInfo(
                pid=pid,
                ppid=ppid,
                rss_kb=rss_kb,
                executable_path=executable_path,
                bundle_root=realpath(bundle_root),
                bundle_id=bundle_id,
                target=target,
            )
        )
    return processes


def select_candidates(
    processes: list[ProcessInfo],
    severity: str,
    max_tier: int,
    critical_streak: int,
    lifeline_delay_samples: int,
    protected_bundle_ids: set[str] | None = None,
) -> list[ProcessInfo]:
    protected_bundle_ids = protected_bundle_ids or set()
    if severity == "warning":
        selected_tiers = {1}
    else:
        highest_tier = min(max_tier, 2)
        if critical_streak >= lifeline_delay_samples:
            highest_tier = max_tier
        selected_tiers = set(range(1, highest_tier + 1))

    selected = [
        proc
        for proc in processes
        if proc.target.tier in selected_tiers and proc.bundle_id not in protected_bundle_ids
    ]
    selected.sort(key=lambda proc: (proc.target.tier, -proc.rss_kb, proc.pid))
    return selected


def canonical_app_candidates(processes: list[ProcessInfo]) -> list[ProcessInfo]:
    by_bundle: dict[str, list[ProcessInfo]] = {}
    for proc in processes:
        by_bundle.setdefault(proc.bundle_root, []).append(proc)

    canonical: list[ProcessInfo] = []
    for group in by_bundle.values():
        group_pids = {proc.pid for proc in group}
        canonical.append(
            min(
                group,
                key=lambda proc: (
                    proc.ppid in group_pids,
                    "/Contents/MacOS/" not in proc.executable_path,
                    len(proc.executable_path),
                    -proc.rss_kb,
                    proc.pid,
                ),
            )
        )
    return canonical


def frontmost_bundle_id() -> str | None:
    output = run_command(
        [
            "/usr/bin/osascript",
            "-e",
            (
                'tell application "System Events" to get bundle identifier of '
                "first application process whose frontmost is true"
            ),
        ],
        timeout=2.0,
    ).strip()
    return output or None


def log_event(log_path: Path, event: str, payload: dict) -> None:
    log_path.parent.mkdir(parents=True, exist_ok=True)
    row = {"ts": time.strftime("%Y-%m-%dT%H:%M:%S%z"), "event": event, **payload}
    with log_path.open("a", encoding="utf-8") as handle:
        handle.write(json.dumps(row, sort_keys=True) + "\n")


def write_status(status_path: Path, payload: dict) -> None:
    status_path.parent.mkdir(parents=True, exist_ok=True)
    tmp = status_path.with_suffix(status_path.suffix + ".tmp")
    with tmp.open("w", encoding="utf-8") as handle:
        json.dump(payload, handle, indent=2, sort_keys=True)
        handle.write("\n")
    os.replace(tmp, status_path)


def process_still_matches(proc: ProcessInfo) -> bool:
    current_path = proc_pidpath(proc.pid)
    return bool(current_path) and current_path == proc.executable_path and path_is_inside(current_path, proc.bundle_root)


def terminate_candidates(
    candidates: list[ProcessInfo],
    dry_run: bool,
    grace_seconds: float,
    log_path: Path,
    reason: str,
) -> dict:
    planned = [
        {
            "pid": proc.pid,
            "rss_mb": round(proc.rss_kb / 1024, 1),
            "bundle_id": proc.bundle_id,
            "name": proc.target.name,
            "tier": proc.target.tier,
            "path": proc.executable_path,
        }
        for proc in candidates
    ]
    if dry_run:
        log_event(log_path, "dry_run_kill_plan", {"reason": reason, "planned": planned})
        return {"dry_run": True, "planned": planned, "terminated": [], "killed": []}

    terminated: list[int] = []
    killed: list[int] = []
    for proc in candidates:
        if not process_still_matches(proc):
            continue
        try:
            os.kill(proc.pid, signal.SIGTERM)
            terminated.append(proc.pid)
        except ProcessLookupError:
            continue
        except PermissionError as exc:
            log_event(log_path, "term_permission_error", {"pid": proc.pid, "error": str(exc)})

    deadline = time.time() + grace_seconds
    while time.time() < deadline:
        if not any(process_still_matches(proc) for proc in candidates):
            break
        time.sleep(0.1)

    for proc in candidates:
        if not process_still_matches(proc):
            continue
        try:
            os.kill(proc.pid, signal.SIGKILL)
            killed.append(proc.pid)
        except ProcessLookupError:
            continue
        except PermissionError as exc:
            log_event(log_path, "kill_permission_error", {"pid": proc.pid, "error": str(exc)})

    log_event(
        log_path,
        "kill_action",
        {"reason": reason, "planned": planned, "terminated": terminated, "killed": killed},
    )
    return {"dry_run": False, "planned": planned, "terminated": terminated, "killed": killed}


def apply_bundle_cooldown(
    candidates: list[ProcessInfo],
    last_action_by_bundle_id: dict[str, float],
    cooldown_seconds: float,
    now: float,
) -> list[ProcessInfo]:
    if cooldown_seconds <= 0:
        return candidates
    selected: list[ProcessInfo] = []
    for proc in candidates:
        last_action = last_action_by_bundle_id.get(proc.bundle_id)
        if last_action is not None and now - last_action < cooldown_seconds:
            continue
        selected.append(proc)
    return selected


def apply_min_bundle_rss(candidates: list[ProcessInfo], min_bundle_rss_mb: float) -> list[ProcessInfo]:
    if min_bundle_rss_mb <= 0:
        return candidates
    rss_by_bundle: dict[str, int] = {}
    for proc in candidates:
        rss_by_bundle[proc.bundle_id] = rss_by_bundle.get(proc.bundle_id, 0) + proc.rss_kb
    return [
        proc
        for proc in candidates
        if (rss_by_bundle.get(proc.bundle_id, 0) / 1024) >= min_bundle_rss_mb
    ]


def sample_payload(sample: Sample, rates: Rates | None, severity: str | None, reason: str) -> dict:
    payload = {
        "timestamp": time.strftime("%Y-%m-%dT%H:%M:%S%z", time.localtime(sample.ts)),
        "severity": severity or "normal",
        "reason": reason,
        "pressure_value": sample.pressure_value,
        "free_pct_vm_stat": round(sample.free_pct, 2),
        "reclaimable_pct_vm_stat": round(sample.reclaimable_pct, 2),
        "compressor_pct": round(sample.compressor_pct, 2),
        "swap_used_mb": sample.swap_used_mb,
    }
    if rates:
        payload["rates"] = {
            "pageouts_per_s": round(rates.pageouts_per_s, 2),
            "swapouts_per_s": round(rates.swapouts_per_s, 2),
            "compressions_per_s": round(rates.compressions_per_s, 2),
            "decompressions_per_s": round(rates.decompressions_per_s, 2),
        }
    return payload


def acquire_lock(lock_path: Path):
    lock_path.parent.mkdir(parents=True, exist_ok=True)
    handle = lock_path.open("w", encoding="utf-8")
    try:
        fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except BlockingIOError:
        return None
    handle.write(str(os.getpid()))
    handle.flush()
    return handle


def run_watcher(args: argparse.Namespace) -> int:
    lock = acquire_lock(Path(args.lock_file))
    if lock is None:
        print("resource-hog-watcher already running", file=sys.stderr)
        return 0

    log_path = Path(args.log_file)
    status_path = Path(args.status_file)
    effective_dry_run = args.dry_run or not args.armed
    log_event(
        log_path,
        "start",
        {
            "dry_run": effective_dry_run,
            "armed": args.armed,
            "daemon": args.daemon,
            "interval": args.interval,
            "max_tier": args.max_tier,
            "min_bundle_rss_mb": args.min_bundle_rss_mb,
        },
    )

    while True:
        try:
            previous = collect_sample()
            break
        except Exception as exc:
            log_event(log_path, "sample_error", {"phase": "initial", "error": str(exc)})
            if not args.daemon:
                return 1
            time.sleep(args.interval)
    warning_streak = 0
    critical_streak = 0
    recovery_streak = 0
    last_heartbeat = 0.0
    last_action_by_bundle_id: dict[str, float] = {}
    loops_remaining = None if args.daemon else 1

    while loops_remaining is None or loops_remaining > 0:
        time.sleep(args.interval)
        try:
            current = collect_sample()
        except Exception as exc:
            log_event(log_path, "sample_error", {"phase": "loop", "error": str(exc)})
            continue
        rates = rates_between(previous, current)
        severity, reason, warning_streak, critical_streak = classify_pressure(
            current, rates, warning_streak, critical_streak, args.warn_samples
        )
        if args.force_severity:
            severity = args.force_severity
            reason = f"forced {args.force_severity} test trigger"
            if severity == "warning":
                warning_streak = max(warning_streak, args.warn_samples)
            elif severity == "critical":
                critical_streak = max(critical_streak, 1)

        if recovered(current, rates):
            recovery_streak += 1
            if recovery_streak == args.recovery_samples:
                log_event(log_path, "recovered", sample_payload(current, rates, None, "recovered"))
        else:
            recovery_streak = 0

        action: dict = {"planned": [], "terminated": [], "killed": [], "dry_run": effective_dry_run}
        if severity:
            processes = inventory_targets(args.max_tier)
            protected_bundle_ids: set[str] = set()
            if args.protect_frontmost:
                current_frontmost = frontmost_bundle_id()
                if current_frontmost:
                    protected_bundle_ids.add(current_frontmost)
            candidates = select_candidates(
                processes,
                severity,
                args.max_tier,
                critical_streak,
                args.lifeline_delay_samples,
                protected_bundle_ids,
            )
            candidates = apply_bundle_cooldown(
                candidates,
                last_action_by_bundle_id,
                args.bundle_cooldown_seconds,
                time.time(),
            )
            candidates = apply_min_bundle_rss(candidates, args.min_bundle_rss_mb)
            candidates = canonical_app_candidates(candidates)
            if candidates:
                action = terminate_candidates(candidates, effective_dry_run, args.grace_seconds, log_path, reason)
                if not effective_dry_run:
                    action_time = time.time()
                    for planned in action.get("planned", []):
                        bundle_id = planned.get("bundle_id")
                        if bundle_id:
                            last_action_by_bundle_id[str(bundle_id)] = action_time
            else:
                log_event(log_path, "no_candidates", {"severity": severity, "reason": reason})

        status = sample_payload(current, rates, severity, reason)
        status["warning_streak"] = warning_streak
        status["critical_streak"] = critical_streak
        status["recovery_streak"] = recovery_streak
        status["action"] = action
        write_status(status_path, status)

        now = time.time()
        if now - last_heartbeat >= args.heartbeat_seconds:
            log_event(log_path, "heartbeat", status)
            last_heartbeat = now

        previous = current
        if loops_remaining is not None:
            loops_remaining -= 1

    return 0


def print_inventory(args: argparse.Namespace) -> int:
    processes = inventory_targets(args.max_tier)
    rows = [
        {
            "pid": proc.pid,
            "ppid": proc.ppid,
            "rss_mb": round(proc.rss_kb / 1024, 1),
            "name": proc.target.name,
            "tier": proc.target.tier,
            "bundle_id": proc.bundle_id,
            "bundle_root": proc.bundle_root,
            "path": proc.executable_path,
        }
        for proc in sorted(processes, key=lambda item: (item.target.tier, -item.rss_kb, item.pid))
    ]
    print(json.dumps(rows, indent=2, sort_keys=True))
    return 0


def launchd_plist(args: argparse.Namespace) -> str:
    program = os.path.abspath(__file__)
    program_arguments = [
        "/usr/bin/python3",
        program,
        "--daemon",
        "--interval",
        str(args.interval),
        "--max-tier",
        str(args.max_tier),
        "--bundle-cooldown-seconds",
        str(args.bundle_cooldown_seconds),
        "--min-bundle-rss-mb",
        str(args.min_bundle_rss_mb),
    ]
    if args.armed:
        program_arguments.append("--armed")
    else:
        program_arguments.append("--dry-run")
    if not args.protect_frontmost:
        program_arguments.append("--no-protect-frontmost")

    plist = {
        "Label": LABEL,
        "ProgramArguments": program_arguments,
        "RunAtLoad": True,
        "KeepAlive": True,
        "ThrottleInterval": 10,
        "StandardOutPath": str(DEFAULT_STATE_DIR / "logs/resource-hog-watcher.stdout.log"),
        "StandardErrorPath": str(DEFAULT_STATE_DIR / "logs/resource-hog-watcher.stderr.log"),
        "EnvironmentVariables": {"PYTHONUNBUFFERED": "1"},
    }
    return plistlib.dumps(plist).decode("utf-8")


def run_self_tests() -> int:
    vm_fixture = """Mach Virtual Memory Statistics: (page size of 16384 bytes)
Pages free:                                  100.
Pages inactive:                            5000.
Pages speculative:                            50.
Pages purgeable:                              10.
Pages occupied by compressor:             20000.
Compressions:                            100000.
Decompressions:                           50000.
Pageouts:                                  1000.
Swapouts:                                  2000.
"""
    page_size, values = parse_vm_stat(vm_fixture)
    assert page_size == 16384
    assert values["pages_free"] == 100
    assert values["pages_occupied_by_compressor"] == 20000

    prev = Sample(time.time(), 100000, 16384, 10000, 0, 0, 0, 10000, 1000, 1000, 1000, 1000, 0, None)
    cur = Sample(prev.ts + 2, 100000, 16384, 9000, 0, 0, 0, 10000, 1000, 1000, 1700, 1000, 0, None)
    rates = rates_between(prev, cur)
    severity, _, _, critical_streak = classify_pressure(cur, rates, 0, 0, 3)
    assert severity == "critical"
    assert critical_streak == 1

    cur2 = Sample(prev.ts + 2, 100000, 16384, 3000, 0, 0, 0, 21000, 1000, 1000, 1100, 1000, 0, None)
    rates2 = rates_between(prev, cur2)
    severity2, _, warning_streak, _ = classify_pressure(cur2, rates2, 2, 0, 3)
    assert severity2 == "warning"
    assert warning_streak == 3

    compressor_churn_only = Sample(
        prev.ts + 2,
        100000,
        16384,
        500,
        20000,
        0,
        0,
        17000,
        5000,
        5000,
        1000,
        1000,
        9999,
        None,
    )
    low_free_rates = rates_between(prev, compressor_churn_only)
    severity3, _, warning_streak3, critical_streak3 = classify_pressure(compressor_churn_only, low_free_rates, 0, 0, 3)
    assert severity3 is None
    assert warning_streak3 == 0
    assert critical_streak3 == 0

    low_free_only = Sample(prev.ts + 2, 100000, 16384, 500, 20000, 0, 0, 17000, 1000, 1000, 1000, 1000, 9999, None)
    low_free_rates = rates_between(prev, low_free_only)
    severity4, _, warning_streak4, critical_streak4 = classify_pressure(low_free_only, low_free_rates, 0, 0, 3)
    assert severity4 is None
    assert warning_streak4 == 0
    assert critical_streak4 == 0

    helper_path = (
        "/Applications/Google Chrome.app/Contents/Frameworks/Google Chrome Framework.framework/"
        "Helpers/Google Chrome Helper.app/Contents/MacOS/Google Chrome Helper"
    )
    assert outermost_app_bundle(helper_path) == "/Applications/Google Chrome.app"

    print("self-tests passed")
    return 0


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="macOS AI agent resource hog watcher")
    parser.add_argument("--daemon", action="store_true", help="run continuously")
    parser.add_argument("--armed", action="store_true", help="allow live term/kill actions; otherwise dry-run")
    parser.add_argument("--dry-run", action="store_true", help="log kill plans without terminating apps")
    parser.add_argument("--inventory", action="store_true", help="print current target process inventory and exit")
    parser.add_argument("--print-plist", action="store_true", help="print launchd plist and exit")
    parser.add_argument("--self-test", action="store_true", help="run built-in unit tests and exit")
    parser.add_argument(
        "--force-severity",
        choices=["warning", "critical"],
        help="test hook: force one warning/critical action path; use --dry-run unless intentionally testing kills",
    )
    parser.add_argument("--interval", type=float, default=2.0, help="sample interval seconds")
    parser.add_argument("--warn-samples", type=int, default=3, help="warning samples required before tier-1 action")
    parser.add_argument("--recovery-samples", type=int, default=3, help="normal samples required to log recovery")
    parser.add_argument(
        "--lifeline-delay-samples",
        type=int,
        default=2,
        help="critical samples before tier-3 lifeline apps become candidates",
    )
    parser.add_argument("--max-tier", type=int, default=2, choices=[1, 2, 3], help="highest target tier allowed")
    parser.add_argument("--grace-seconds", type=float, default=1.5, help="SIGTERM grace period before SIGKILL")
    parser.add_argument("--heartbeat-seconds", type=float, default=60.0, help="log heartbeat interval")
    parser.add_argument(
        "--bundle-cooldown-seconds",
        type=float,
        default=600.0,
        help="suppress repeat actions against the same app bundle for this many seconds",
    )
    parser.add_argument(
        "--min-bundle-rss-mb",
        type=float,
        default=512.0,
        help="skip candidate app bundles below this total RSS; prevents killing small/non-hog instances",
    )
    parser.add_argument(
        "--no-protect-frontmost",
        action="store_false",
        dest="protect_frontmost",
        help="allow the frontmost app to be selected as a pressure candidate",
    )
    parser.add_argument("--log-file", default=str(DEFAULT_LOG), help="JSONL event log")
    parser.add_argument("--status-file", default=str(DEFAULT_STATUS), help="latest status JSON")
    parser.add_argument("--lock-file", default=str(DEFAULT_LOCK), help="singleton lock file")
    return parser


def main() -> int:
    parser = build_parser()
    args = parser.parse_args()

    if args.self_test:
        return run_self_tests()
    if args.inventory:
        return print_inventory(args)
    if args.print_plist:
        print(launchd_plist(args), end="")
        return 0
    return run_watcher(args)


if __name__ == "__main__":
    raise SystemExit(main())
