"""Sauvegarde d'OdooGuard lui-même et reprise d'une installation neuve (restic réel)."""

import json
import os
import shutil

import pytest

from odooguard import config as config_mod
from odooguard import selfbackup
from odooguard.files import Restic
from odooguard.history import History
from odooguard.util import OdooGuardError, Result
from odooguard.util import run as real_run

pytestmark = pytest.mark.skipif(shutil.which("restic") is None, reason="restic absent")
ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


def make_install(base, secret="secret-restic-commun"):
    """Installation OdooGuard dans ``base`` (configuration dans base/etc/odooguard)."""
    text = open(os.path.join(ROOT, "conf", "odooguard.conf.example"), encoding="utf-8").read()
    for old in ("/srv/odooguard", "/var/lib/odooguard-public", "/var/lib/odooguard", "/var/log/odooguard",
                "/run/odooguard", "/mnt/nas-odoo", "/mnt/nas-backups", "/etc/odooguard"):
        text = text.replace(old, str(base) + old)
    etc = base / "etc" / "odooguard"
    (etc / "ssh").mkdir(parents=True)
    (etc / "odooguard.conf").write_text(text, encoding="utf-8")
    (etc / "restic.pass").write_text(secret)
    os.chmod(etc / "odooguard.conf", 0o600)
    c = config_mod.load(str(etc / "odooguard.conf"))
    for d in (c.repo_path, c.mirror_dir, c.staging_dir, c.state_dir, c.restic_repo, c.lock_dir):
        os.makedirs(d, exist_ok=True)
    return c


@pytest.fixture
def old(tmp_path):
    c = make_install(tmp_path / "ancien")
    etc = os.path.dirname(c.path)
    open(os.path.join(etc, "pgbackrest-cipher.pass"), "w").write("PHRASE-PGBR")
    open(os.path.join(etc, "smtp.pass"), "w").write("smtp-secret")
    open(os.path.join(etc, "ssh", "id_agent"), "w").write("CLE-PRIVEE")
    h = History(c.history_db)
    rid = h.start("files", "snapshot")
    h.finish(rid, "success", message="historique d'avant")
    Restic(c).exec("init")
    return c


def test_self_backup_excludes_restic_pass_and_is_separate(old):
    r = selfbackup.self_backup(old)
    assert r["label"] and "restic.pass" in r["message"]
    assert not os.path.exists(selfbackup.stage_dir(old))  # copie en clair effacée
    assert Restic(old).snapshots() == []  # n'apparaît pas parmi les sauvegardes de fichiers
    snaps = selfbackup.self_snapshots(Restic(old))
    assert len(snaps) == 1 and selfbackup.SELF_TAG in snaps[0]["tags"]
    out = Restic(old).exec("ls", snaps[0]["id"]).stdout
    assert "pgbackrest-cipher.pass" in out and "id_agent" in out and "history" in out
    assert "restic.pass" not in out.replace("pgbackrest", "")


def test_detect_recognizes_nas_copy(old, tmp_path):
    nas = tmp_path / "nas" / "odooguard"
    (nas / "pgbackrest" / "backup" / "lnhc").mkdir(parents=True)
    (nas / "pgbackrest" / "backup" / "lnhc" / "backup.info").write_text("[backrest]")
    shutil.copytree(old.restic_repo, nas / "restic")
    (nas / "MANIFEST.json").write_text(json.dumps({"date": "2026-12-01T03:15:00"}))
    info = selfbackup.detect(str(tmp_path / "nas"))
    assert info["base"] == str(nas) and info["stanzas"] == ["lnhc"] and info["kind"] == "copie NAS"
    with pytest.raises(OdooGuardError, match="aucune sauvegarde"):
        selfbackup.detect(str(tmp_path / "ancien" / "etc"))


def test_recover_new_install_from_nas(old, tmp_path, monkeypatch):
    selfbackup.self_backup(old)
    nas = tmp_path / "nas" / "odooguard"
    (nas / "pgbackrest" / "backup" / "lnhc").mkdir(parents=True)
    (nas / "pgbackrest" / "backup" / "lnhc" / "backup.info").write_text("[backrest]")
    shutil.copytree(old.restic_repo, nas / "restic")
    new = make_install(tmp_path / "neuf")  # même restic.pass (pli scellé), nouvelle config vierge
    pgconf = tmp_path / "neuf" / "pgbackrest.conf"
    pgconf.write_text("[global]\nrepo1-cipher-pass=NOUVELLE-PHRASE-INUTILE\n")
    monkeypatch.setattr(selfbackup, "PGBACKREST_CONFS", str(tmp_path / "neuf" / "*.conf"))
    monkeypatch.setattr(selfbackup, "SERVICE_HOME", str(tmp_path / "neuf" / "home"))
    monkeypatch.setattr(selfbackup, "AUDIT_LOG", str(tmp_path / "neuf" / "audit.log"))
    calls = []

    def fake_run(cmd, **kw):
        if cmd[0] in ("systemctl", "timedatectl", "chown"):
            calls.append(cmd[0])
            return Result(0, "", "", 0)
        return real_run(cmd, **kw)
    monkeypatch.setattr(selfbackup, "run", fake_run)
    info = selfbackup.detect(str(tmp_path / "nas"))
    dry = selfbackup.recover(new, info, dry_run=True)
    assert dry["source"]["files"] > 3 and not os.path.exists(os.path.join(os.path.dirname(new.path), "smtp.pass"))
    rep = selfbackup.recover(new, info)
    etc = os.path.dirname(new.path)
    assert open(os.path.join(etc, "smtp.pass")).read() == "smtp-secret"
    assert open(os.path.join(etc, "ssh", "id_agent")).read() == "CLE-PRIVEE"
    assert open(os.path.join(etc, "restic.pass")).read() == "secret-restic-commun"
    assert "repo1-cipher-pass=PHRASE-PGBR" in pgconf.read_text()
    assert any(f.startswith("odooguard.avant-reprise-") for f in os.listdir(os.path.dirname(etc)))
    # historique de l'ancienne installation, dépôts recopiés
    new2 = config_mod.load(new.path)
    assert History(new2.history_db).last("files")["message"] == "historique d'avant"
    assert os.path.isfile(os.path.join(new2.repo_path, "backup", "lnhc", "backup.info"))
    assert len(selfbackup.self_snapshots(Restic(new2))) == 1
    assert "systemctl" in calls and any("dépôt restic" in s for s in rep["steps"])


def test_recover_wrong_secret(old, tmp_path):
    selfbackup.self_backup(old)
    new = make_install(tmp_path / "neuf", secret="pas-le-bon")
    with pytest.raises(OdooGuardError, match="restic.pass"):
        selfbackup.recover(new, {"restic": old.restic_repo, "base": "x"}, dry_run=True)


def test_scan_finds_backups_automatically(old, tmp_path):
    for name in ("nas1", "usb"):
        d = tmp_path / "mnt" / name / ("odooguard" if name == "nas1" else "OdooGuard")
        shutil.copytree(old.restic_repo, d / "restic")
    (tmp_path / "mnt" / "vide").mkdir()
    found = selfbackup.scan((str(tmp_path / "mnt" / "*"),))
    assert {os.path.basename(f["base"]) for f in found} == {"odooguard", "OdooGuard"}
    assert all(f["restic"] for f in found)
