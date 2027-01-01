"""Write aggregate relay health JSON for /.well-known/velta-relay-health.

Exposes only coarse aggregate status ("ok" or "degraded") and timestamp —
never account addresses, queue IDs, per-user stats, or raw logs.
"""

import json
import os
import subprocess
import tempfile
import time
from argparse import ArgumentParser
from pathlib import Path

from chatmaild.config import read_config

DEFAULT_OUTPUT_PATH = "/var/www/html/.well-known/velta-relay-health"
DEFAULT_DEFERRED_DIR = "/var/spool/postfix/deferred"
DEFAULT_MAX_DEFERRED_COUNT = 50
DEFAULT_MAX_DEFERRED_AGE_SECONDS = 30 * 60
DEFAULT_MIN_FREE_DISK_BYTES = 500 * 1024 * 1024
DEFAULT_MIN_FREE_DISK_PCT = 5.0
DEFAULT_MIN_FREE_INODES_PCT = 5.0

POSTFIX_UNITS = ("postfix.service",)
DOVECOT_UNITS = ("dovecot.service",)
DOVEAUTH_UNITS = ("doveauth.service",)
FILTERMAIL_UNITS = (
    "filtermail.service",
    "filtermail-incoming.service",
    "filtermail-transport.service",
)


def check_postfix_queue(
    deferred_dir=DEFAULT_DEFERRED_DIR,
    now=None,
    max_count=DEFAULT_MAX_DEFERRED_COUNT,
    max_age_seconds=DEFAULT_MAX_DEFERRED_AGE_SECONDS,
):
    """Return 'degraded' if Postfix deferred queue count or oldest age exceeds thresholds."""
    if now is None:
        now = time.time()
    path = Path(deferred_dir)
    if not path.is_dir():
        # A missing/unreadable deferred spool dir is anomalous, not healthy.
        return "degraded"

    def _raise_walk_error(exc):
        raise exc

    count = 0
    oldest_age = 0.0
    try:
        for root, _dirs, files in os.walk(path, onerror=_raise_walk_error):
            for name in files:
                file_path = os.path.join(root, name)
                try:
                    st = os.stat(file_path)
                except FileNotFoundError:
                    # Queue file moved/delivered between readdir and stat.
                    continue
                count += 1
                age = max(0.0, now - st.st_mtime)
                if age > oldest_age:
                    oldest_age = age
                if count >= max_count or oldest_age >= max_age_seconds:
                    return "degraded"
    except OSError:
        return "degraded"

    return "ok"


def _systemd_unit_is_active(unit):
    try:
        proc = subprocess.run(
            ["systemctl", "is-active", "--quiet", unit],
            check=False,
            timeout=5,
        )
        return proc.returncode == 0
    except (OSError, subprocess.SubprocessError):
        return False


def check_systemd_units(units, is_active=None):
    """Return 'ok' iff every systemd unit in units is active."""
    checker = is_active or _systemd_unit_is_active
    for unit in units:
        if not checker(unit):
            return "degraded"
    return "ok"


def check_disk(
    path="/",
    min_free_bytes=DEFAULT_MIN_FREE_DISK_BYTES,
    min_free_pct=DEFAULT_MIN_FREE_DISK_PCT,
    min_free_inodes_pct=DEFAULT_MIN_FREE_INODES_PCT,
    statvfs_fn=None,
):
    """Return 'degraded' if free disk space or free inodes drop below thresholds."""
    if statvfs_fn is None:
        statvfs_fn = os.statvfs
    target = Path(path)
    if not target.is_dir():
        # A missing mailboxes dir (e.g. unmounted/broken volume) is anomalous,
        # not a reason to check the root filesystem and report "ok".
        return "degraded"
    try:
        st = statvfs_fn(str(target))
    except OSError:
        return "degraded"

    free_bytes = st.f_bavail * st.f_frsize
    total_bytes = st.f_blocks * st.f_frsize
    if free_bytes < min_free_bytes:
        return "degraded"
    if total_bytes > 0 and (free_bytes / total_bytes) * 100.0 < min_free_pct:
        return "degraded"
    if st.f_files > 0 and (st.f_favail / st.f_files) * 100.0 < min_free_inodes_pct:
        return "degraded"
    return "ok"


def build_health_report(
    *,
    now=None,
    deferred_dir=DEFAULT_DEFERRED_DIR,
    max_deferred_count=DEFAULT_MAX_DEFERRED_COUNT,
    max_deferred_age_seconds=DEFAULT_MAX_DEFERRED_AGE_SECONDS,
    disk_path="/",
    min_free_disk_bytes=DEFAULT_MIN_FREE_DISK_BYTES,
    min_free_disk_pct=DEFAULT_MIN_FREE_DISK_PCT,
    min_free_inodes_pct=DEFAULT_MIN_FREE_INODES_PCT,
    is_active=None,
    statvfs_fn=None,
):
    """Build the aggregate health payload matching the Velta v1 schema."""
    ts = int(time.time() if now is None else now)
    checks = {
        "postfix_queue": check_postfix_queue(
            deferred_dir=deferred_dir,
            now=ts,
            max_count=max_deferred_count,
            max_age_seconds=max_deferred_age_seconds,
        ),
        "postfix": check_systemd_units(POSTFIX_UNITS, is_active=is_active),
        "dovecot": check_systemd_units(DOVECOT_UNITS, is_active=is_active),
        "doveauth": check_systemd_units(DOVEAUTH_UNITS, is_active=is_active),
        "filtermail": check_systemd_units(FILTERMAIL_UNITS, is_active=is_active),
        "disk": check_disk(
            path=disk_path,
            min_free_bytes=min_free_disk_bytes,
            min_free_pct=min_free_disk_pct,
            min_free_inodes_pct=min_free_inodes_pct,
            statvfs_fn=statvfs_fn,
        ),
    }
    status = "degraded" if any(val != "ok" for val in checks.values()) else "ok"
    return {
        "v": 1,
        "status": status,
        "updated_at": ts,
        "checks": checks,
    }


def write_health_atomic(output_path, report):
    """Atomically write the health JSON so nginx never serves partial content."""
    dest = Path(output_path)
    dest.parent.mkdir(parents=True, exist_ok=True)
    payload = json.dumps(report, separators=(",", ":")) + "\n"
    fd, tmp_path = tempfile.mkstemp(
        dir=str(dest.parent), prefix=".velta-relay-health.", suffix=".tmp"
    )
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            fh.write(payload)
            fh.flush()
            os.fsync(fh.fileno())
        os.chmod(tmp_path, 0o644)
        os.replace(tmp_path, dest)
    except Exception:
        try:
            os.unlink(tmp_path)
        except OSError:
            pass
        raise


def main(argv=None):
    parser = ArgumentParser(
        description="Write aggregate relay health JSON for /.well-known/velta-relay-health"
    )
    parser.add_argument(
        "config_path",
        nargs="?",
        default="/usr/local/lib/chatmaild/chatmail.ini",
        help="Path to chatmail.ini",
    )
    parser.add_argument(
        "--output",
        default=DEFAULT_OUTPUT_PATH,
        help=f"Output path (default: {DEFAULT_OUTPUT_PATH})",
    )
    parser.add_argument(
        "--deferred-dir",
        default=DEFAULT_DEFERRED_DIR,
        help=f"Postfix deferred queue dir (default: {DEFAULT_DEFERRED_DIR})",
    )
    parser.add_argument(
        "--max-deferred-count",
        type=int,
        default=DEFAULT_MAX_DEFERRED_COUNT,
    )
    parser.add_argument(
        "--max-deferred-age",
        type=int,
        default=DEFAULT_MAX_DEFERRED_AGE_SECONDS,
    )
    args = parser.parse_args(argv)

    disk_path = "/"
    if args.config_path and Path(args.config_path).exists():
        config = read_config(args.config_path)
        disk_path = str(config.mailboxes_dir)

    report = build_health_report(
        deferred_dir=args.deferred_dir,
        max_deferred_count=args.max_deferred_count,
        max_deferred_age_seconds=args.max_deferred_age,
        disk_path=disk_path,
    )
    write_health_atomic(args.output, report)
