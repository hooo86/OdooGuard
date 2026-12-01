"""Page Reprise : programme d'aide root, travaux, page web, reprise « dépôts seulement »."""

import importlib.machinery
import importlib.util
import json
import os
import re
import shutil

import pytest

from odooguard import recovery, selfbackup
from odooguard.history import History
from odooguard.util import OdooGuardError, Result
from odooguard.util import run as real_run

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


def load_helper():
    path = os.path.join(ROOT, "server", "odooguard-recover-helper")
    loader = importlib.machinery.SourceFileLoader("recover_helper", path)
    spec = importlib.util.spec_from_loader("recover_helper", loader)
    mod = importlib.util.module_from_spec(spec)
    loader.exec_module(mod)
    return mod


LSBLK = {"blockdevices": [
    {"name": "sda", "type": "disk", "size": 107374182400, "model": "Virtual disk", "tran": "sas", "rm": False,
     "hotplug": False, "mountpoints": [None], "children": [
         {"name": "sda1", "type": "part", "fstype": "ext4", "mountpoints": ["/"], "size": 1}]},
    {"name": "sdb", "type": "disk", "size": 2000398934016, "model": "Expansion HDD", "tran": "usb", "rm": False,
     "hotplug": True, "mountpoints": [None], "children": [
         {"name": "sdb1", "type": "part", "fstype": "ntfs", "label": "ODOOGUARD-A", "mountpoints": [None],
          "size": 2000397795328}]},
    {"name": "sr0", "type": "rom", "mountpoints": [None]}]}


def run_helper(mod, capsys, *args):
    with pytest.raises(SystemExit):
        mod.main(list(args))
    return json.loads(capsys.readouterr().out.strip().splitlines()[-1])


@pytest.fixture
def helper_mod(monkeypatch):
    mod = load_helper()
    monkeypatch.setattr(mod.os, "geteuid", lambda: 0)
    monkeypatch.setattr(mod, "blockdevices", lambda: LSBLK["blockdevices"])
    return mod


def test_helper_lists_external_disks_only(helper_mod, capsys):
    res = run_helper(helper_mod, capsys, "disks")
    assert [d["name"] for d in res["disks"]] == ["sdb"]  # disque système (/) exclu
    p = res["disks"][0]["partitions"][0]
    assert p["name"] == "sdb1" and p["mountable"] and p["label"] == "ODOOGUARD-A" and res["disks"][0]["removable"]


def test_helper_refuses_system_disk_and_bad_names(helper_mod, capsys):
    assert "système" in run_helper(helper_mod, capsys, "mount", "sda1")["error"]
    assert "invalide" in run_helper(helper_mod, capsys, "mount", "../sdb1")["error"]
    assert "invalide" in run_helper(helper_mod, capsys, "umount", "sdb1;reboot")["error"]


def test_helper_refuses_locations_outside_mounts(helper_mod, capsys):
    assert "refusé" in run_helper(helper_mod, capsys, "analyse", "/etc")["error"]
    assert "refusé" in run_helper(helper_mod, capsys, "start", "full", "/root")["error"]
    assert "mode invalide" in run_helper(helper_mod, capsys, "start", "tout", "/mnt")["error"]
    assert "usage" in run_helper(helper_mod, capsys, "rm", "-rf")["error"]


def test_helper_requires_root(capsys, monkeypatch):
    mod = load_helper()
    monkeypatch.setattr(mod.os, "geteuid", lambda: 1000)
    assert "root" in run_helper(mod, capsys, "disks")["error"]


def test_jobs_scan_and_analyse(cfg, monkeypatch):
    h = History(cfg.history_db)
    calls = []

    def fake(*args, stdin="", timeout=600):
        calls.append((args, stdin))
        if args[0] == "disks":
            return {"ok": True, "disks": [{"name": "sdb", "model": "HDD", "tran": "usb", "partitions": []}]}
        if args[0] == "scan":
            return {"ok": True, "backups": [{"base": "/mnt/odooguard-reprise/sdb1/OdooGuard", "kind": "disque hors ligne"}]}
        if args[0] == "analyse":
            return {"ok": True, "info": {"base": args[1], "kind": "disque hors ligne", "stanzas": ["lnhc"]},
                    "restic_ok": True, "files_snapshots": 12, "error": "",
                    "self": [{"id": "abc", "time": "2026-11-30T02:47:00Z", "host": "vm-odooguard"}]}
        if args[0] == "start":
            return {"ok": True}
        raise AssertionError(args)
    monkeypatch.setattr(recovery, "helper", fake)
    assert "1 disque" in recovery.job_scan(h)["message"]
    assert h.kv_get(recovery.KV_SCAN)["backups"][0]["kind"] == "disque hors ligne"
    from odooguard import settings
    tok = settings.stash_secret(cfg, "le-restic-pass")
    loc = "/mnt/odooguard-reprise/sdb1/OdooGuard"
    msg = recovery.job_analyse(cfg, h, {"location": loc, "restic_pass_token": tok})["message"]
    assert "reprise complète possible" in msg and calls[-1][1] == "le-restic-pass"
    with pytest.raises(OdooGuardError, match="analyser d'abord"):
        recovery.job_start(cfg, h, {"location": "/mnt/autre", "mode": "full"})
    tok2 = settings.stash_secret(cfg, "le-restic-pass")
    recovery.job_start(cfg, h, {"location": loc, "mode": "full", "restic_pass_token": tok2})
    args, stdin = calls[-1]
    assert args == ("start", "full", loc) and json.loads(stdin)["restic_pass"] == "le-restic-pass"
    assert not os.listdir(settings._secrets_dir(cfg))


def test_log_state(tmp_path, monkeypatch):
    monkeypatch.setattr(recovery, "LOG", str(tmp_path / "reprise.log"))
    assert recovery.log_state(recovery.read_log()) == "none"
    (tmp_path / "reprise.log").write_text("reprise demandée\n[10:00:01] recopie du dépôt restic\n")
    assert recovery.log_state(recovery.read_log()) == "running"
    with open(tmp_path / "reprise.log", "a") as fh:
        fh.write("Reprise terminée. Vérifier : sudo odooguard list all\n")
    assert recovery.log_state(recovery.read_log()) == "done"
    (tmp_path / "reprise.log").write_text("ERREUR [usage] : restic.pass ne correspond pas\n")
    assert recovery.log_state(recovery.read_log()) == "failed"


@pytest.mark.skipif(shutil.which("restic") is None or os.geteuid() != 0, reason="restic ou root absent")
def test_recover_repos_only(cfg, tmp_path, monkeypatch):
    disk = tmp_path / "disque" / "OdooGuard"
    (disk / "pgbackrest" / "backup" / "lnhc").mkdir(parents=True)
    (disk / "pgbackrest" / "backup" / "lnhc" / "backup.info").write_text("[backrest]")
    (disk / "restic").mkdir()
    (disk / "restic" / "config").write_text("x")
    cipher = tmp_path / "cipher"
    cipher.write_text("ANCIENNE-PHRASE")
    pgconf = tmp_path / "pgbackrest.conf"
    pgconf.write_text("[global]\nrepo1-cipher-pass=AUTRE\n")
    monkeypatch.setattr(selfbackup, "PGBACKREST_CONFS", str(tmp_path / "*.conf"))
    monkeypatch.setattr(selfbackup, "run", lambda cmd, **kw: Result(0, "", "", 0)
                        if cmd[0] in ("systemctl", "chown") else real_run(cmd, **kw))
    info = selfbackup.detect(str(tmp_path / "disque"))
    assert info["kind"] == "dépôt OdooGuard"
    rep = selfbackup.recover_repos(cfg, info, cipher_file=str(cipher))
    assert os.path.isfile(os.path.join(cfg.repo_path, "backup", "lnhc", "backup.info"))
    assert os.path.isfile(os.path.join(cfg.restic_repo, "config"))
    assert "repo1-cipher-pass=ANCIENNE-PHRASE" in pgconf.read_text()
    assert open(os.path.join(os.path.dirname(cfg.path), "pgbackrest-cipher.pass")).read() == "ANCIENNE-PHRASE"
    assert any("relancés" in s for s in rep["steps"])
