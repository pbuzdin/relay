import json
import os
from types import SimpleNamespace

import chatmaild.health as health
from chatmaild.health import (
    DOVECOT_UNITS,
    FILTERMAIL_UNITS,
    build_health_report,
    check_disk,
    check_postfix_queue,
    check_systemd_units,
    write_health_atomic,
)


def _statvfs(*, free_bytes, total_bytes, free_inodes=100_000, total_inodes=200_000):
    frsize = 4096
    return SimpleNamespace(
        f_frsize=frsize,
        f_bavail=free_bytes // frsize,
        f_blocks=total_bytes // frsize,
        f_favail=free_inodes,
        f_files=total_inodes,
    )


def test_postfix_queue_missing_dir_degraded_and_small_ok(tmp_path):
    assert check_postfix_queue(tmp_path / "nonexistent", now=10_000) == "degraded"

    deferred = tmp_path / "deferred"
    sub = deferred / "A"
    sub.mkdir(parents=True)
    for i in range(5):
        p = sub / f"msg{i}"
        p.write_text("x")
        os.utime(p, (9_900, 9_900))

    assert (
        check_postfix_queue(deferred, now=10_000, max_count=50, max_age_seconds=1800)
        == "ok"
    )


def test_postfix_queue_degraded_on_count(tmp_path):
    deferred = tmp_path / "deferred" / "0"
    deferred.mkdir(parents=True)
    for i in range(5):
        p = deferred / f"msg{i}"
        p.write_text("x")
        os.utime(p, (9_950, 9_950))

    assert (
        check_postfix_queue(
            tmp_path / "deferred", now=10_000, max_count=5, max_age_seconds=1800
        )
        == "degraded"
    )


def test_postfix_queue_degraded_on_age(tmp_path):
    deferred = tmp_path / "deferred" / "F"
    deferred.mkdir(parents=True)
    old_file = deferred / "oldmsg"
    old_file.write_text("x")
    os.utime(old_file, (8_000, 8_000))

    assert (
        check_postfix_queue(
            tmp_path / "deferred", now=10_000, max_count=50, max_age_seconds=1800
        )
        == "degraded"
    )


def test_postfix_queue_walk_error_is_degraded(tmp_path, monkeypatch):
    def fake_walk(_path, onerror=None):
        onerror(OSError("permission denied"))
        return iter(())

    monkeypatch.setattr(health.os, "walk", fake_walk)
    assert check_postfix_queue(tmp_path, now=10_000) == "degraded"


def test_systemd_units():
    active = set(DOVECOT_UNITS) | set(FILTERMAIL_UNITS)
    assert check_systemd_units(DOVECOT_UNITS, is_active=active.__contains__) == "ok"
    assert check_systemd_units(FILTERMAIL_UNITS, is_active=active.__contains__) == "ok"

    active.remove("filtermail-incoming.service")
    assert (
        check_systemd_units(FILTERMAIL_UNITS, is_active=active.__contains__)
        == "degraded"
    )


def test_disk_thresholds(tmp_path):
    gb = 1024 * 1024 * 1024
    assert (
        check_disk(
            tmp_path,
            statvfs_fn=lambda _p: _statvfs(free_bytes=10 * gb, total_bytes=100 * gb),
        )
        == "ok"
    )
    assert (
        check_disk(
            tmp_path,
            statvfs_fn=lambda _p: _statvfs(
                free_bytes=400 * 1024 * 1024, total_bytes=2 * gb
            ),
        )
        == "degraded"
    )
    assert (
        check_disk(
            tmp_path,
            statvfs_fn=lambda _p: _statvfs(free_bytes=4 * gb, total_bytes=100 * gb),
        )
        == "degraded"
    )
    assert (
        check_disk(
            tmp_path,
            statvfs_fn=lambda _p: _statvfs(
                free_bytes=50 * gb,
                total_bytes=100 * gb,
                free_inodes=400,
                total_inodes=100_000,
            ),
        )
        == "degraded"
    )


def test_disk_missing_mailboxes_dir_is_degraded(tmp_path):
    missing = tmp_path / "mailboxes-not-mounted"
    assert (
        check_disk(
            missing,
            statvfs_fn=lambda _p: _statvfs(free_bytes=50 * 1024**3, total_bytes=100 * 1024**3),
        )
        == "degraded"
    )


def test_build_health_report_schema_and_atomic_write(tmp_path):
    gb = 1024 * 1024 * 1024
    (tmp_path / "deferred").mkdir()
    report = build_health_report(
        now=1766930400,
        deferred_dir=tmp_path / "deferred",
        disk_path=tmp_path,
        is_active=lambda _u: True,
        statvfs_fn=lambda _p: _statvfs(free_bytes=20 * gb, total_bytes=100 * gb),
    )
    assert report == {
        "v": 1,
        "status": "ok",
        "updated_at": 1766930400,
        "checks": {
            "postfix_queue": "ok",
            "postfix": "ok",
            "dovecot": "ok",
            "doveauth": "ok",
            "filtermail": "ok",
            "disk": "ok",
        },
    }

    degraded = build_health_report(
        now=1766930400,
        deferred_dir=tmp_path / "deferred",
        disk_path=tmp_path,
        is_active=lambda u: u != "dovecot.service",
        statvfs_fn=lambda _p: _statvfs(free_bytes=20 * gb, total_bytes=100 * gb),
    )
    assert degraded["status"] == "degraded"
    assert degraded["checks"]["dovecot"] == "degraded"

    # Postfix service down with an empty queue must not report ok.
    no_postfix = build_health_report(
        now=1766930400,
        deferred_dir=tmp_path / "deferred",
        disk_path=tmp_path,
        is_active=lambda u: u != "postfix.service",
        statvfs_fn=lambda _p: _statvfs(free_bytes=20 * gb, total_bytes=100 * gb),
    )
    assert no_postfix["status"] == "degraded"
    assert no_postfix["checks"]["postfix"] == "degraded"
    assert no_postfix["checks"]["postfix_queue"] == "ok"

    no_auth = build_health_report(
        now=1766930400,
        deferred_dir=tmp_path / "deferred",
        disk_path=tmp_path,
        is_active=lambda u: u != "doveauth.service",
        statvfs_fn=lambda _p: _statvfs(free_bytes=20 * gb, total_bytes=100 * gb),
    )
    assert no_auth["status"] == "degraded"
    assert no_auth["checks"]["doveauth"] == "degraded"

    out = tmp_path / ".well-known" / "velta-relay-health"
    write_health_atomic(out, report)
    assert out.exists()
    assert (out.stat().st_mode & 0o777) == 0o644
    assert json.loads(out.read_text(encoding="utf-8")) == report
    assert list(out.parent.iterdir()) == [out]
