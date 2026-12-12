import datetime as dt

import pytest

from odooguard import files
from odooguard.util import OdooGuardError


class FakeRestic(files.Restic):
    def __init__(self, cfg, snaps):
        super().__init__(cfg)
        self._snaps = snaps

    def snapshots(self):
        return self._snaps


SNAPS = [
    {"id": "a" * 64, "short_id": "aaaaaaaa", "time": "2026-11-22T13:50:02.1+01:00"},
    {"id": "b" * 64, "short_id": "bbbbbbbb", "time": "2026-11-22T14:20:03.5+01:00"},
    {"id": "c" * 64, "short_id": "cccccccc", "time": "2026-11-22T14:50:01Z"},
]


def test_snapshot_at_picks_latest_before(cfg):
    r = FakeRestic(cfg, SNAPS)
    t = dt.datetime.fromisoformat("2026-11-22T14:30:00+01:00")
    assert r.snapshot_at(t)["short_id"] == "bbbbbbbb"


def test_snapshot_at_none_before(cfg):
    r = FakeRestic(cfg, SNAPS)
    with pytest.raises(OdooGuardError):
        r.snapshot_at(dt.datetime.fromisoformat("2026-11-01T00:00:00+01:00"))


def test_mirror_path(cfg):
    assert files.mirror_path(cfg, "/etc/odoo").endswith("/mirror/etc/odoo")


def test_rsync_stats():
    out = """
Number of files: 1,234 (reg: 1,000, dir: 234)
Number of regular files transferred: 12
Total file size: 35,123,456 bytes
Total transferred file size: 1,024 bytes
"""
    s = files._rsync_stats(out)
    assert s["number of files"] == 1234
    assert s["number of regular files transferred"] == 12
    assert s["total file size"] == 35123456


def test_pull_mirror_continues_after_missing_source(cfg, monkeypatch):
    """Une source absente (chemin des modules erroné) n'empêche pas les autres."""
    from odooguard import files
    from odooguard.util import CommandError, Result
    cfg.file_sources = ["/var/lib/odoo/filestore", "/opt/odoo/custom-addons", "/etc/odoo"]
    seen = []

    def fake(cmd, cb, **kw):
        src = cmd[-2]
        seen.append(src)
        if "custom-addons" in src:
            raise CommandError(cmd, 23, "rsync: [Receiver] write error: Broken pipe (32)\n"
                                        "Number of files: 0\nTotal file size: 0 bytes")
        return Result(0, "Number of files: 3\nTotal file size: 1,024 bytes\n", "", 0)
    monkeypatch.setattr(files, "run_streaming", fake)
    monkeypatch.setattr(files.Agent, "rsync_source", lambda self, p: "root@h:" + p)
    monkeypatch.setattr(files.Agent, "rsync_ssh", lambda self: "ssh")
    stats = files.pull_mirror(cfg)
    assert len(seen) == 3
    failed = files.failed_sources(stats)
    assert list(failed) == ["/opt/odoo/custom-addons"] and "addons_path" in failed["/opt/odoo/custom-addons"]
    assert stats["/etc/odoo"]["total file size"] == 1024


def test_snapshot_figures_from_history(cfg):
    from odooguard import files
    from odooguard.history import History
    h = History(cfg.history_db)
    rid = h.start("files", "snapshot")
    h.finish(rid, "success", size=60 * 1024**3, added=12 * 1024**2, label="da7ac69a")
    rid = h.start("files", "snapshot")
    h.finish(rid, "failed", size=59 * 1024**3, added=58 * 1024**3, label="4e7f6bff", message="partiel")
    snaps = [{"short_id": "da7ac69a", "time": "2026-11-25T10:14:10.123456789+01:00"},
             {"short_id": "4e7f6bff", "time": "2026-11-25T08:48:34.5Z"},
             {"short_id": "ffffffff", "time": "?", "summary": {"total_bytes_processed": 5, "data_added": 0}}]
    out = files.snapshot_figures(h, snaps)
    assert out[0]["size"] == 60 * 1024**3 and out[0]["added"] == 12 * 1024**2
    assert out[0]["ts"] == 1795598050.0  # 10:14:10+01:00 = 09:14:10 UTC
    assert out[1]["added"] == 58 * 1024**3 and out[1]["ts"] == 1795596514.0
    assert out[2]["size"] == 5 and out[2]["added"] == 0 and out[2]["ts"] is None


def test_restic_time():
    from odooguard.files import restic_time
    assert restic_time("2026-11-25T08:48:34.123456789Z") == restic_time("2026-11-25T09:48:34+01:00")
    assert restic_time("n'importe quoi") is None


def test_restic_waits_for_lock_except_read_only(cfg, monkeypatch):
    from odooguard import files
    from odooguard.util import Result
    seen = []
    monkeypatch.setattr(files, "run", lambda cmd, **k: seen.append(cmd) or Result(0, "[]", "", 0))
    r = files.Restic(cfg)
    r.check(read_data_subset="1/4")
    r.snapshots()
    r.copy_to(files.Restic(cfg, repo="/autre"))
    assert seen[0][1:3] == ["--retry-lock", "30m"] and "check" in seen[0]
    assert "--retry-lock" not in seen[1] and "--no-lock" in seen[1]  # lecture seule : sans attente
    assert seen[2][1:4] == ["--retry-lock", "30m", "copy"]


def test_verify_holds_files_lock_and_rotates_subset(cfg, monkeypatch):
    """La vérification restic prend le verrou « fichiers » : une sauvegarde des fichiers attend."""
    import argparse
    from odooguard import cli, files
    from odooguard.util import LockBusy, file_lock
    seen = {}

    def fake_check(self, read_data_subset=None, on_progress=None):
        seen["subset"] = read_data_subset
        if on_progress:
            on_progress(0.5, "3 / 6 paquets relus")
            import glob as _g
            import json as _j
            seen["card"] = [_j.load(open(f)) for f in _g.glob(f"{cfg.state_dir}/progress/verify*.json")]
        with pytest.raises(LockBusy):
            with file_lock(cfg.lock_dir, "files", wait=0):
                pass
        return None
    monkeypatch.setattr(files.Restic, "check", fake_check)
    monkeypatch.setattr(cli.PgBackRest, "check", lambda self: True)
    monkeypatch.setattr(cli.PgBackRest, "verify", lambda self, repo_path=None: None)
    cfg.destinations.clear()

    class Ctx:
        pass
    ctx = Ctx()
    ctx.cfg = cfg
    ctx.args = argparse.Namespace(level="full", dest=None, json=False)
    from odooguard.history import History
    from odooguard.audit import Auditor
    ctx.history = History(cfg.history_db)
    ctx.auditor = Auditor(ctx.history, cfg.audit_log)
    monkeypatch.setattr(cli.notify, "send", lambda *a, **k: None)
    cli.cmd_verify(ctx)
    assert seen["subset"] in ("1/4", "2/4", "3/4", "4/4")
    card = seen["card"][0]
    assert card["label"] == "Vérification complète des dépôts" and "3 / 6 paquets relus" in card["phase"]
    assert card["phase"].startswith("3/3 relecture du dépôt de fichiers") and card["percent"] == 50.0
    ref = ctx.history.kv_get("verify_timings:full")
    assert {"pg_check_s", "pg_verify_s", "restic_s"} <= set(ref)  # référence de la prochaine fois


def test_restic_check_progress_parsing(cfg, monkeypatch):
    from odooguard import files
    from odooguard.util import Result
    lines = ["load indexes", "[0:00] 100.00%  1 / 1 snapshots", "read group #1 of 12 data packs",
             "[0:03] 25.00%  3 / 12 packs", "[0:09] 75.00%  9 / 12 packs"]

    def fake_stream(cmd, on_line, env=None, **k):
        assert env["RESTIC_PROGRESS_FPS"] == "0.2" and "--read-data-subset=2/4" in cmd
        for ln in lines:
            on_line(ln)
        return Result(0, "", "", 0)
    monkeypatch.setattr(files, "run_streaming", fake_stream)
    got = []
    files.Restic(cfg).check(read_data_subset="2/4", on_progress=lambda f, d: got.append((f, d)))
    assert got == [(0.25, "3 / 12 paquets relus"), (0.75, "9 / 12 paquets relus")]


def test_queued_status_in_history(cfg):
    """Sauvegarde bloquée par un verrou : exécution « en file d'attente », remplacée au démarrage."""
    import threading
    from odooguard import cli
    from odooguard.history import History
    from odooguard.util import file_lock
    h = History(cfg.history_db)
    release = threading.Event()
    holding = threading.Event()

    def holder():
        with file_lock(cfg.lock_dir, "files", holder="vérification des dépôts (restic)"):
            holding.set()
            release.wait(10)
    th = threading.Thread(target=holder)
    th.start()
    holding.wait(5)
    seen = {}

    def waiter():
        with cli.queued_lock(cfg, "files", wait=30, holder="sauvegarde des fichiers", component="files",
                             label="Fichiers", history=h, run=("files", "snapshot")):
            seen["after"] = [r["status"] for r in h.running_runs()]
    tw = threading.Thread(target=waiter)
    tw.start()
    import time as _t
    for _ in range(50):
        if h.running_runs():
            break
        _t.sleep(0.1)
    q = h.running_runs()[0]
    assert q["status"] == "queued" and "vérification des dépôts" in q["message"]
    assert h.search(status="queued")[1] == 1
    release.set()
    tw.join(10)
    th.join(10)
    assert seen["after"] == [] and h.search(status="queued")[1] == 0  # remplacée par l'exécution réelle

