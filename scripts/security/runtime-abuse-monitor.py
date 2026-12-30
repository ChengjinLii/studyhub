#!/usr/bin/env python3
from __future__ import annotations

import argparse
from collections import Counter
from datetime import datetime, timedelta, timezone
from email.message import EmailMessage
import hashlib
import gzip
import json
import os
from pathlib import Path
import re
import shutil
import smtplib
import socket
import ssl
import subprocess
import sys
import time
from urllib.request import Request, urlopen
from urllib.parse import unquote, urlsplit


ACCESS_PATTERN = re.compile(
    r'^(?P<ip>\S+) .* \[(?P<timestamp>[^\]]+)\] "(?P<method>\S+) (?P<path>\S+) [^"]+" '
    r'(?P<status>\d{3}) '
)
CERTIFICATE_ALERT_CODES = frozenset({"certificate_days_remaining", "certificate_probe_failed"})
PROMETHEUS_LINE_PATTERN = re.compile(
    r"^(?P<name>[A-Za-z_:][A-Za-z0-9_:]*)(?:\{(?P<labels>.*)\})?\s+(?P<value>-?[0-9.eE+]+)$"
)
PROMETHEUS_LABEL_PATTERN = re.compile(r'(?P<key>[A-Za-z_][A-Za-z0-9_]*)="(?P<value>(?:\\.|[^"])*)"')


def positive_int(value: str) -> int:
    parsed = int(value)
    if parsed <= 0:
        raise argparse.ArgumentTypeError("must be positive")
    return parsed


def percentage(value: str) -> float:
    parsed = float(value)
    if parsed <= 0 or parsed > 100:
        raise argparse.ArgumentTypeError("must be greater than 0 and at most 100")
    return parsed


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="Check recent StudyHub traffic and host pressure.")
    parser.add_argument("--access-log", default="/var/log/nginx/access.log")
    parser.add_argument("--status-file")
    parser.add_argument("--alert-state-file")
    parser.add_argument("--history-dir")
    parser.add_argument("--history-retention-days", type=positive_int, default=14)
    parser.add_argument("--metrics-url")
    parser.add_argument("--env-file")
    parser.add_argument("--alert-email", action="append", default=[])
    parser.add_argument("--alert-cooldown-seconds", type=positive_int, default=3600)
    parser.add_argument("--certificate-alert-cooldown-seconds", type=positive_int, default=86400)
    parser.add_argument("--alert-retry-seconds", type=positive_int, default=300)
    parser.add_argument("--alert-confirm-runs", type=positive_int, default=3)
    parser.add_argument("--recovery-confirm-runs", type=positive_int, default=2)
    parser.add_argument("--service", action="append", default=[])
    parser.add_argument("--probe-url", action="append", default=[])
    parser.add_argument("--filesystem", action="append", default=[])
    parser.add_argument("--certificate-file")
    parser.add_argument("--certificate-expiry-days", type=positive_int, default=21)
    parser.add_argument("--window-seconds", type=positive_int, default=300)
    parser.add_argument("--tail-lines", type=positive_int, default=100000)
    parser.add_argument("--requests-per-minute", type=positive_int, default=900)
    parser.add_argument("--requests-per-ip-minute", type=positive_int, default=300)
    parser.add_argument("--rate-limited", type=positive_int, default=20)
    parser.add_argument("--server-errors", type=positive_int, default=20)
    parser.add_argument("--active-connections", type=positive_int, default=800)
    parser.add_argument("--available-memory-mb", type=positive_int, default=256)
    parser.add_argument("--load-one", type=float, default=8.0)
    parser.add_argument("--cpu-percent", type=percentage, default=90.0)
    parser.add_argument("--disk-used-percent", type=percentage, default=90.0)
    parser.add_argument("--inode-used-percent", type=percentage, default=90.0)
    parser.add_argument("--test-notification", action="store_true")
    parser.add_argument("--fail-on-alert", action="store_true")
    return parser.parse_args()


def tail_lines(path: Path, maximum: int) -> list[str]:
    if not path.exists():
        return []
    with path.open("rb") as handle:
        handle.seek(0, os.SEEK_END)
        position = handle.tell()
        chunks: list[bytes] = []
        line_count = 0
        while position > 0 and line_count <= maximum:
            size = min(65536, position)
            position -= size
            handle.seek(position)
            chunk = handle.read(size)
            chunks.append(chunk)
            line_count += chunk.count(b"\n")
    return b"".join(reversed(chunks)).decode("utf-8", errors="replace").splitlines()[-maximum:]


def active_connections() -> int | None:
    request = Request("http://127.0.0.1/nginx_status", headers={"Host": "127.0.0.1"})
    try:
        with urlopen(request, timeout=2) as response:
            first_line = response.read(256).decode("ascii", errors="replace").splitlines()[0]
    except Exception:
        return None
    match = re.search(r"Active connections:\s*(\d+)", first_line)
    return int(match.group(1)) if match else None


def available_memory_mb() -> int | None:
    try:
        values = Path("/proc/meminfo").read_text(encoding="ascii").splitlines()
    except OSError:
        return None
    for line in values:
        if line.startswith("MemAvailable:"):
            return int(line.split()[1]) // 1024
    return None


def _read_cpu_totals() -> tuple[int, int] | None:
    try:
        fields = Path("/proc/stat").read_text(encoding="ascii").splitlines()[0].split()
        values = [int(value) for value in fields[1:]]
    except (OSError, ValueError, IndexError):
        return None
    idle = values[3] + (values[4] if len(values) > 4 else 0)
    return sum(values), idle


def cpu_percent(sample_seconds: float = 0.1) -> float | None:
    first = _read_cpu_totals()
    if first is None:
        return None
    time.sleep(sample_seconds)
    second = _read_cpu_totals()
    if second is None:
        return None
    total_delta = second[0] - first[0]
    idle_delta = second[1] - first[1]
    if total_delta <= 0:
        return None
    return round(100.0 * (total_delta - idle_delta) / total_delta, 2)


def filesystem_usage(path: str) -> dict[str, float | str] | None:
    try:
        usage = shutil.disk_usage(path)
        stats = os.statvfs(path)
    except OSError:
        return None
    inode_total = stats.f_files
    return {
        "path": path,
        "diskUsedPercent": round(100.0 * usage.used / usage.total, 2) if usage.total else 0.0,
        "inodeUsedPercent": round(100.0 * (inode_total - stats.f_ffree) / inode_total, 2) if inode_total else 0.0,
    }


def certificate_days_remaining(path: str) -> float | None:
    try:
        certificate = ssl._ssl._test_decode_cert(path)  # type: ignore[attr-defined]
        expires = datetime.strptime(certificate["notAfter"], "%b %d %H:%M:%S %Y %Z").replace(tzinfo=timezone.utc)
    except (KeyError, OSError, TypeError, ValueError, ssl.SSLError):
        return None
    return round((expires - datetime.now(timezone.utc)).total_seconds() / 86400, 2)


def service_is_active(name: str) -> bool:
    try:
        result = subprocess.run(
            ["systemctl", "is-active", "--quiet", name],
            check=False,
            timeout=4,
        )
    except (OSError, subprocess.TimeoutExpired):
        return False
    return result.returncode == 0


def probe_url(url: str) -> str | None:
    request = Request(url, headers={"User-Agent": "StudyHub-Runtime-Monitor/1.0"})
    try:
        with urlopen(request, timeout=5) as response:
            status_code = response.status
            body = response.read(65536)
            content_type = response.headers.get_content_type()
    except Exception as exc:
        return type(exc).__name__
    if status_code < 200 or status_code >= 400:
        return f"http_{status_code}"
    if content_type == "application/json":
        try:
            payload = json.loads(body)
        except (json.JSONDecodeError, UnicodeDecodeError):
            return "invalid_json"
        readiness = payload.get("data", {}).get("status") if isinstance(payload, dict) else None
        if readiness not in (None, "ok"):
            return f"status_{readiness}"
    return None


def collect_application_metrics(url: str | None) -> dict[str, object]:
    if not url:
        return {"available": False, "error": "not_configured"}
    request = Request(url, headers={"User-Agent": "StudyHub-Runtime-Monitor/1.0"})
    try:
        with urlopen(request, timeout=5) as response:
            body = response.read(2_000_000).decode("utf-8", errors="replace")
    except Exception as exc:
        return {"available": False, "error": type(exc).__name__}

    return parse_application_metrics(body)


def parse_application_metrics(body: str) -> dict[str, object]:

    process_start: float | None = None
    requests_total = 0
    rejected = 0
    server_errors_total = 0
    fingerprints: list[dict[str, object]] = []
    for raw_line in body.splitlines():
        line = raw_line.strip()
        if not line or line.startswith("#"):
            continue
        match = PROMETHEUS_LINE_PATTERN.match(line)
        if match is None:
            continue
        name = match.group("name")
        try:
            value = float(match.group("value"))
        except ValueError:
            continue
        labels = {
            label.group("key"): label.group("value")
            for label in PROMETHEUS_LABEL_PATTERN.finditer(match.group("labels") or "")
        }
        if name == "studyhub_process_start_time_seconds":
            process_start = value
        elif name == "studyhub_http_requests_total":
            requests_total += int(value)
            if labels.get("status_code", "").startswith("5"):
                server_errors_total += int(value)
        elif name == "studyhub_security_events_total" and labels.get("event") == "payment_callback_rejected":
            rejected += int(value)
        elif name == "studyhub_errors_total":
            fingerprints.append(
                {
                    "fingerprint": labels.get("fingerprint", "unknown")[:24],
                    "kind": labels.get("kind", "unknown")[:96],
                    "route": labels.get("route", "/")[:160],
                    "statusCode": labels.get("status_code", "500")[:3],
                    "count": int(value),
                }
            )
    fingerprints.sort(key=lambda item: int(item["count"]), reverse=True)
    return {
        "available": True,
        "processStartTimeSeconds": process_start,
        "requestsTotal": requests_total,
        "paymentRejected": rejected,
        "serverErrorsTotal": server_errors_total,
        "errorFingerprints": fingerprints[:20],
    }


def append_history(
    history_dir: str | None,
    *,
    now: datetime,
    retention_days: int,
    payload: dict[str, object],
) -> None:
    if not history_dir:
        return
    directory = Path(history_dir)
    directory.mkdir(parents=True, exist_ok=True, mode=0o750)
    target = directory / f"runtime-history-{now.date().isoformat()}.jsonl"
    with target.open("a", encoding="utf-8") as handle:
        handle.write(json.dumps(payload, ensure_ascii=True, separators=(",", ":")) + "\n")
    target.chmod(0o640)

    cutoff = now.date() - timedelta(days=retention_days - 1)
    for candidate in directory.glob("runtime-history-????-??-??.jsonl"):
        date_text = candidate.name.removeprefix("runtime-history-").removesuffix(".jsonl")
        try:
            candidate_date = datetime.strptime(date_text, "%Y-%m-%d").date()
        except ValueError:
            continue
        if candidate_date < cutoff:
            candidate.unlink(missing_ok=True)


def load_env_file(path: str | None) -> dict[str, str]:
    values: dict[str, str] = {}
    if not path:
        return values
    try:
        raw_lines = Path(path).read_text(encoding="utf-8").splitlines()
    except OSError:
        return values
    for raw_line in raw_lines:
        line = raw_line.strip()
        if not line or line.startswith("#"):
            continue
        if line.startswith("export "):
            line = line[7:].lstrip()
        key, separator, value = line.partition("=")
        if not separator:
            continue
        value = value.strip()
        if len(value) >= 2 and value[0] == value[-1] and value[0] in {"'", '"'}:
            value = value[1:-1]
        values[key.strip()] = value
    return values


def resolve_alert_recipients(*, env_file: str | None, explicit: list[str]) -> list[str]:
    settings = load_env_file(env_file)
    configured = re.split(r"[,;\n]", settings.get("STUDYHUB_ABUSE_MONITOR_ALERT_EMAILS", ""))
    recipients: list[str] = []
    seen: set[str] = set()
    for raw_value in [*explicit, *configured]:
        value = raw_value.strip()
        normalized = value.casefold()
        if not value or normalized in seen:
            continue
        recipients.append(value)
        seen.add(normalized)
    return recipients


def _env_bool(values: dict[str, str], key: str, default: bool) -> bool:
    raw = values.get(key)
    if raw is None:
        return default
    return raw.strip().lower() in {"1", "true", "yes", "on"}


def send_email(*, env_file: str | None, recipients: list[str], subject: str, body: str) -> None:
    settings = load_env_file(env_file)
    host = settings.get("STUDYHUB_SMTP_HOST", "")
    from_email = settings.get("STUDYHUB_SMTP_FROM_EMAIL", "")
    if not host or not from_email or not recipients:
        raise RuntimeError("SMTP host, sender, and alert recipients are required")
    port = int(settings.get("STUDYHUB_SMTP_PORT", "587"))
    timeout = int(settings.get("STUDYHUB_SMTP_TIMEOUT_SECONDS", "15"))
    use_ssl = _env_bool(settings, "STUDYHUB_SMTP_USE_SSL", False)
    starttls = _env_bool(settings, "STUDYHUB_SMTP_STARTTLS", True)
    username = settings.get("STUDYHUB_SMTP_USERNAME", "")
    password = settings.get("STUDYHUB_SMTP_PASSWORD", "")

    message = EmailMessage()
    message["Subject"] = subject
    message["From"] = from_email
    message["To"] = ", ".join(recipients)
    message.set_content(body)
    context = ssl.create_default_context()
    if use_ssl:
        with smtplib.SMTP_SSL(host, port, timeout=timeout, context=context) as server:
            if username:
                server.login(username, password)
            server.send_message(message)
        return
    with smtplib.SMTP(host, port, timeout=timeout) as server:
        if starttls:
            server.starttls(context=context)
        if username:
            server.login(username, password)
        server.send_message(message)


def read_json(path: str | None) -> dict[str, object]:
    if not path:
        return {}
    try:
        loaded = json.loads(Path(path).read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return {}
    return loaded if isinstance(loaded, dict) else {}


def write_json(path: str | None, payload: dict[str, object]) -> None:
    if not path:
        return
    target = Path(path)
    target.parent.mkdir(parents=True, exist_ok=True)
    temporary = target.with_suffix(f"{target.suffix}.tmp")
    temporary.write_text(json.dumps(payload, ensure_ascii=True, indent=2) + "\n", encoding="utf-8")
    temporary.replace(target)


def _parse_time(value: object) -> datetime | None:
    if not isinstance(value, str):
        return None
    try:
        return datetime.fromisoformat(value)
    except ValueError:
        return None


def _alert_fingerprint(codes: set[str]) -> str | None:
    if not codes:
        return None
    canonical = "|".join(sorted(codes))
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()[:12]


def _alert_cooldown_seconds(args: argparse.Namespace, codes: set[str]) -> int:
    if codes and codes.issubset(CERTIFICATE_ALERT_CODES):
        return args.certificate_alert_cooldown_seconds
    return args.alert_cooldown_seconds


def notify(
    *,
    args: argparse.Namespace,
    now: datetime,
    alerts: dict[str, str],
    payload: dict[str, object],
) -> dict[str, object]:
    state = read_json(args.alert_state_file)
    previous_codes = {str(code) for code in state.get("activeAlertCodes", [])}
    current_codes = set(alerts)
    alert_fingerprint = _alert_fingerprint(current_codes)
    observed_codes = {str(code) for code in state.get("observedAlertCodes", [])}
    observed_runs = int(state.get("observedAlertRuns", 0) or 0)
    healthy_runs = int(state.get("healthyRuns", 0) or 0)
    last_attempt = _parse_time(state.get("lastAttemptAt"))
    raw_fingerprint_times = state.get("lastSentByFingerprint", {})
    fingerprint_times = raw_fingerprint_times if isinstance(raw_fingerprint_times, dict) else {}
    fingerprint_last_sent = _parse_time(fingerprint_times.get(alert_fingerprint)) if alert_fingerprint else None
    notification_type: str | None = None
    last_attempt_failed = state.get("lastAttemptFailed") is True
    retry_elapsed = (
        not last_attempt_failed
        or last_attempt is None
        or (now - last_attempt).total_seconds() >= args.alert_retry_seconds
    )

    if current_codes:
        healthy_runs = 0
        if current_codes == observed_codes:
            observed_runs += 1
        else:
            observed_codes = current_codes
            observed_runs = 1
        if observed_runs >= args.alert_confirm_runs:
            cooldown_seconds = _alert_cooldown_seconds(args, current_codes)
            cooldown_elapsed = (
                fingerprint_last_sent is None
                or (now - fingerprint_last_sent).total_seconds() >= cooldown_seconds
            )
            if retry_elapsed and cooldown_elapsed:
                notification_type = "alert"
    elif previous_codes:
        observed_codes = set()
        observed_runs = 0
        healthy_runs += 1
        if healthy_runs >= args.recovery_confirm_runs and retry_elapsed:
            notification_type = "recovery"
    else:
        observed_codes = set()
        observed_runs = 0
        healthy_runs = 0

    if current_codes and observed_runs < args.alert_confirm_runs:
        notification: dict[str, object] = {
            "status": "pending_confirmation",
            "observedRuns": observed_runs,
            "requiredRuns": args.alert_confirm_runs,
        }
    elif not current_codes and previous_codes and healthy_runs < args.recovery_confirm_runs:
        notification = {
            "status": "pending_recovery",
            "healthyRuns": healthy_runs,
            "requiredRuns": args.recovery_confirm_runs,
        }
    else:
        notification = {"status": "deduplicated" if current_codes else "idle"}
    if notification_type is not None:
        state["lastAttemptAt"] = now.isoformat()
        hostname = socket.gethostname()
        if notification_type == "alert":
            subject = f"[StudyHub] Runtime alert on {hostname}"
            summary = "\n".join(f"- {code}: {value}" for code, value in sorted(alerts.items()))
            body = (
                "StudyHub runtime monitoring detected an abnormal condition.\n\n"
                f"Checked at: {now.isoformat()}\nHost: {hostname}\n\nAlerts:\n{summary}\n\n"
                f"Confirmed checks: {observed_runs}\n\n"
                f"Status snapshot:\n{json.dumps(payload, ensure_ascii=False, indent=2)}\n"
            )
        else:
            subject = f"[StudyHub] Runtime recovered on {hostname}"
            body = (
                "StudyHub runtime monitoring has recovered.\n\n"
                f"Checked at: {now.isoformat()}\nHost: {hostname}\n"
                f"Cleared alerts: {', '.join(sorted(previous_codes))}\n"
            )
        try:
            send_email(env_file=args.env_file, recipients=args.alert_email, subject=subject, body=body)
        except Exception as exc:
            state["lastAttemptFailed"] = True
            notification = {"status": "failed", "type": notification_type, "error": type(exc).__name__}
        else:
            state["lastAttemptFailed"] = False
            state["lastSentAt"] = now.isoformat()
            if notification_type == "alert":
                state["activeAlertCodes"] = sorted(current_codes)
                if alert_fingerprint is not None:
                    fingerprint_times[alert_fingerprint] = now.isoformat()
            else:
                state["activeAlertCodes"] = []
                healthy_runs = 0
            notification = {"status": "sent", "type": notification_type, "recipients": len(args.alert_email)}

    fingerprint_cutoff = now - timedelta(days=30)
    state["lastSentByFingerprint"] = {
        str(fingerprint): str(sent_at)
        for fingerprint, sent_at in fingerprint_times.items()
        if (_parse_time(sent_at) or now) >= fingerprint_cutoff
    }
    state["currentAlertFingerprint"] = alert_fingerprint
    state["observedAlertCodes"] = sorted(observed_codes)
    state["observedAlertRuns"] = observed_runs
    state["healthyRuns"] = healthy_runs
    write_json(args.alert_state_file, state)
    return notification


def classify(counts, match, line):
    path = match["path"].split("?")[0]
    status = int(match["status"])
    rest = line[match.end():]
    size = re.match(r"\d{1,20}\b", rest)
    if size:
        counts["originBytes"] += int(size[0])
    if status == 401 and "login" in path:
        counts["loginFailures"] += 1
    if path.startswith("/api/"):
        timing = re.search(r" upstream_time=([0-9]+(?:\.[0-9]+)?) ", rest)
        if timing and float(timing[1]) >= 1:
            counts["slowApi"] += 1
            if float(timing[1]) >= 10:
                counts["verySlowApi"] += 1
            for group in ("materials", "auth", "orders", "bot-speech", "payments"):
                if path.split("/", 3)[2] == group:
                    counts["slow:" + group] += 1
                    break


def daily(args, now):
    if not args.history_dir:
        return
    folder = Path(args.history_dir) / "daily"
    day = now.date() - timedelta(days=1)
    target = folder / (day.isoformat() + ".json")
    if target.exists():
        return
    counts = Counter()
    prefix = day.strftime("%d/%b/%Y:")
    for suffix in ("", ".1", ".2.gz"):
        source = Path(str(args.access_log) + suffix)
        if not source.is_file():
            continue
        with (gzip.open if suffix.endswith("gz") else open)(source, "rt", errors="replace") as fp:
            for line in fp:
                match = ACCESS_PATTERN.match(line)
                if match and match["timestamp"].startswith(prefix):
                    counts["requests"] += 1
                    counts["status" + match["status"]] += 1
                    classify(counts, match, line)
    write_json(str(target), {"day": day.isoformat(), **counts})
    for old in folder.glob("????-??-??.json"):
        if old.stem <= (day - timedelta(days=args.history_retention_days)).isoformat():
            old.unlink(missing_ok=True)


def storage_usage(previous, now, env_file):
    last = previous.get("storage") or {}
    if now.timestamp() < last.get("nextCheck", 0):
        return last
    query = """
from app.core.config import get_settings
import oss2
s = get_settings()
b = oss2.Bucket(oss2.Auth(s.oss_access_key_id, s.oss_access_key_secret),
                s.oss_endpoint, s.oss_bucket, connect_timeout=3)
r = b.get_bucket_stat()
print(r.storage_size_in_bytes, r.object_count)
"""
    try:
        props = subprocess.check_output(
            ["systemctl", "show", "studyhub-backend.service", "-p", "User", "-p", "WorkingDirectory"],
            timeout=3, text=True)
        service = dict(line.split("=", 1) for line in props.splitlines() if "=" in line)
        backend = Path(service.get("WorkingDirectory", ""))
        user = service.get("User")
        if not backend.is_absolute() or not user or user in ("root", "0"):
            raise ValueError("Missing unprivileged backend service")
        private = Path(env_file).resolve()
        result = subprocess.run(
            ["/usr/sbin/runuser", "-u", user, "--", str(backend.parent / ".venv/bin/python"), "-c", query],
            env={"PATH": "/usr/bin:/bin", "STUDYHUB_ENVIRONMENT": private.name.removeprefix(".env."),
                 "STUDYHUB_PRIVATE_DIR_PATH": str(private.parent)},
            cwd=backend, timeout=10, capture_output=True, text=True, check=True)
        size, objects = map(int, result.stdout.split())
        day = now.date().isoformat()
        base = last["baseline"] if last.get("day") == day else size
        return dict(day=day, baseline=base, bytes=size, objects=objects, growth=size-base,
                    nextCheck=now.timestamp()+3600, available=True)
    except (OSError, ValueError, subprocess.SubprocessError):
        return dict(last, available=False, nextCheck=now.timestamp()+120,
                    failures=last.get("failures", 0)+1)


def database_usage(database_url):
    try:
        schema = unquote(urlsplit(database_url).path.lstrip("/"))
    except ValueError:
        return {}
    if not re.fullmatch(r"[A-Za-z0-9_-]{1,64}", schema):
        return {}
    sql = ("SELECT @@max_connections, (SELECT variable_value FROM performance_schema.global_status "
           "WHERE variable_name='Threads_connected'), SUM(data_length+index_length) "
           f"FROM information_schema.tables WHERE table_schema='{schema}'")
    try:
        result = subprocess.run(["/usr/bin/mysql", "--no-defaults", "--protocol=socket", "-NBe", sql],
                                timeout=3, capture_output=True, check=True, text=True)
        maximum, used, size = map(int, result.stdout.split())
        return dict(maxConnections=maximum, connections=used, tableBytes=size)
    except (OSError, ValueError, subprocess.SubprocessError):
        return {}


def collect_traffic(args: argparse.Namespace, now: datetime) -> dict[str, int]:
    counts = Counter(originBytes=0, loginFailures=0, slowApi=0, verySlowApi=0)
    cutoff = now - timedelta(seconds=args.window_seconds)
    per_minute: Counter[str] = Counter()
    per_ip_minute: Counter[tuple[str, str]] = Counter()
    statuses: Counter[int] = Counter()
    rate_limited = 0
    parsed_requests = 0
    for line in tail_lines(Path(args.access_log), args.tail_lines):
        match = ACCESS_PATTERN.match(line)
        if not match:
            continue
        try:
            timestamp = datetime.strptime(match.group("timestamp"), "%d/%b/%Y:%H:%M:%S %z")
        except ValueError:
            continue
        if timestamp < cutoff:
            continue
        minute = timestamp.strftime("%Y-%m-%dT%H:%M")
        status = int(match.group("status"))
        ip = match.group("ip")
        parsed_requests += 1
        classify(counts, match, line)
        per_minute[minute] += 1
        per_ip_minute[(ip, minute)] += 1
        statuses[status] += 1
        if status == 429 or "limit_req=REJECTED" in line or "limit_conn=REJECTED" in line:
            rate_limited += 1
    return {
        "requests": parsed_requests,
        **counts,
        "peakRequestsPerMinute": max(per_minute.values(), default=0),
        "peakRequestsPerIpMinute": max(per_ip_minute.values(), default=0),
        "rateLimited": rate_limited,
        "serverErrors": sum(count for status, count in statuses.items() if status >= 500),
    }


def main() -> int:
    args = parse_args()
    args.alert_email = resolve_alert_recipients(env_file=args.env_file, explicit=args.alert_email)
    now = datetime.now().astimezone()
    if args.test_notification:
        send_email(
            env_file=args.env_file,
            recipients=args.alert_email,
            subject=f"[StudyHub] Monitoring notification test on {socket.gethostname()}",
            body=f"StudyHub monitoring email delivery is working.\nChecked at: {now.isoformat()}\n",
        )
        print(json.dumps({"notification": "sent", "recipients": len(args.alert_email)}))
        return 0

    traffic = collect_traffic(args, now)
    connections = active_connections()
    memory_mb = available_memory_mb()
    load_one = os.getloadavg()[0]
    cpu = cpu_percent()
    filesystems = [filesystem_usage(path) for path in (args.filesystem or ["/"])]
    filesystems = [item for item in filesystems if item is not None]
    services = {name: service_is_active(name) for name in args.service}
    probes = {url: probe_url(url) for url in args.probe_url}
    application_metrics = collect_application_metrics(args.metrics_url)
    certificate_days = certificate_days_remaining(args.certificate_file) if args.certificate_file else None
    alerts: dict[str, str] = {}
    try:
        daily(args, now)
    except (OSError, EOFError):
        alerts["daily_report"] = "failed"
    settings = load_env_file(args.env_file)
    database_url = settings.get("STUDYHUB_DATABASE_URL", "")
    mysql = database_url.startswith(("mysql:", "mysql+"))
    database = database_usage(database_url) if mysql else {}
    if mysql and not database:
        alerts["mysql_metrics"] = "unavailable"
    elif database and database["connections"] >= database["maxConnections"] * .8:
        alerts["mysql_connections"] = str(database["connections"])
    for key, limit in (("slowApi", 5), ("verySlowApi", 1), ("loginFailures", 30),
                       ("originBytes", 512 * 1024**2)):
        if traffic[key] >= limit:
            alerts[key] = str(traffic[key])
    previous = read_json(args.status_file)
    storage = storage_usage(previous, now, args.env_file) if args.env_file and settings.get("STUDYHUB_OSS_BUCKET") else {}
    if storage.get("failures", 0) >= 3:
        alerts["oss_metrics"] = "unavailable"
    if storage.get("growth", 0) >= 512 * 1024**2:
        alerts["oss_growth_bytes"] = str(storage["growth"])
    if storage.get("bytes", 0) >= 5 * 1024**3:
        alerts["oss_bytes"] = str(storage["bytes"])
    last = previous.get("application") or {}
    until = previous.get("paymentAlertUntil", 0)
    if "paymentRejected" in application_metrics:
        baseline = last.get("paymentRejected", 0) if last.get("processStartTimeSeconds") == application_metrics.get("processStartTimeSeconds") else 0
        if application_metrics["paymentRejected"] > baseline:
            until = now.timestamp() + 300
    if until > now.timestamp():
        alerts["payment_callback_rejected"] = "recent"

    if traffic["peakRequestsPerMinute"] >= args.requests_per_minute:
        alerts["requests_per_minute"] = str(traffic["peakRequestsPerMinute"])
    if traffic["peakRequestsPerIpMinute"] >= args.requests_per_ip_minute:
        alerts["requests_per_ip_minute"] = str(traffic["peakRequestsPerIpMinute"])
    if traffic["rateLimited"] >= args.rate_limited:
        alerts["rate_limited"] = str(traffic["rateLimited"])
    if traffic["serverErrors"] >= args.server_errors:
        alerts["server_errors"] = str(traffic["serverErrors"])
    if connections is None:
        alerts["nginx_status_unavailable"] = "unknown"
    elif connections >= args.active_connections:
        alerts["active_connections"] = str(connections)
    if memory_mb is not None and memory_mb <= args.available_memory_mb:
        alerts["available_memory_mb"] = str(memory_mb)
    if load_one >= args.load_one:
        alerts["load_one"] = f"{load_one:.2f}"
    if cpu is not None and cpu >= args.cpu_percent:
        alerts["cpu_percent"] = f"{cpu:.2f}"
    for item in filesystems:
        path = str(item["path"])
        if float(item["diskUsedPercent"]) >= args.disk_used_percent:
            alerts[f"disk_used_percent:{path}"] = str(item["diskUsedPercent"])
        if float(item["inodeUsedPercent"]) >= args.inode_used_percent:
            alerts[f"inode_used_percent:{path}"] = str(item["inodeUsedPercent"])
    for name, active in services.items():
        if not active:
            alerts[f"service_inactive:{name}"] = "inactive"
    for url, error in probes.items():
        if error is not None:
            alerts[f"probe_failed:{url}"] = error
    if args.certificate_file:
        if certificate_days is None:
            alerts["certificate_probe_failed"] = args.certificate_file
        elif certificate_days <= args.certificate_expiry_days:
            alerts["certificate_days_remaining"] = str(certificate_days)

    payload: dict[str, object] = {
        "checkedAt": now.isoformat(),
        "windowSeconds": args.window_seconds,
        **traffic,
        "activeConnections": connections,
        "availableMemoryMb": memory_mb,
        "loadOne": round(load_one, 2),
        "cpuPercent": cpu,
        "filesystems": filesystems,
        "services": services,
        "probes": probes,
        "certificateDaysRemaining": certificate_days,
        "alerts": [f"{code}={value}" for code, value in sorted(alerts.items())],
        "alertFingerprint": _alert_fingerprint(set(alerts)),
        "application": application_metrics,
        "database": database,
        "storage": storage,
        "paymentAlertUntil": until,
    }
    payload["notification"] = notify(args=args, now=now, alerts=alerts, payload=payload)
    write_json(args.status_file, payload)
    append_history(
        args.history_dir,
        now=now,
        retention_days=args.history_retention_days,
        payload=payload,
    )
    prefix = "SECURITY_ALERT" if alerts else "security_monitor_ok"
    print(f"{prefix} {json.dumps(payload, ensure_ascii=True, separators=(',', ':'))}")
    return 2 if alerts and args.fail_on_alert else 0


if __name__ == "__main__":
    sys.exit(main())
