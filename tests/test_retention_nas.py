"""Rétention propre aux NAS : réglages, historique long de la base (vrai restic)."""
import os

import pytest

from odooguard import config as config_mod
from odooguard import dest as dest_mod
from odooguard import settings
from odooguard.util import OdooGuardError
from tests.conftest import have

BASE = {"retention_full": "4", "retention_diff": "7", "keep_hourly": "48", "keep_daily": "14",
        "keep_weekly": "8", "keep_monthly": "12"}


def test_nas_defaults_follow_odooguard(cfg):
    assert cfg.restic_keep_nas == cfg.restic_keep
    assert (cfg.nas_db_weeks, cfg.nas_db_months) == (0, 0)
    assert not dest_mod.nas_history_enabled(cfg)


def test_nas_retention_roundtrip(cfg):
    v = settings.validate_retention(dict(BASE))  # champs NAS vides = comme OdooGuard
    assert v["nas_keep_daily"] == 14 and v["nas_db_weeks"] == 0
    with pytest.raises(OdooGuardError, match="au moins autant"):
        settings.validate_retention({**BASE, "nas_keep_daily": "7"})
    with pytest.raises(OdooGuardError):
        settings.validate_retention({**BASE, "nas_db_months": "-1"})
    r = settings.job_retention_save(cfg, {**BASE, "nas_keep_daily": "30", "nas_keep_weekly": "26",
                                          "nas_keep_monthly": "36", "nas_db_weeks": "12",
                                          "nas_db_months": "24"})
    assert "historique de la base 12 semaine(s) et 24 mois" in r["message"]
    c = config_mod.load(cfg.path)
    assert c.restic_keep == {"hourly": "48", "daily": "14", "weekly": "8", "monthly": "12"}
    assert c.restic_keep_nas == {"hourly": "48", "daily": "30", "weekly": "26", "monthly": "36"}
    assert (c.nas_db_weeks, c.nas_db_months) == (12, 24)


def test_nas_keep_never_below_local(cfg):
    # Valeur NAS inférieure écrite à la main : relevée au niveau d'OdooGuard
    settings.write_section(cfg.path, "retention_nas", {"keep_daily": "3"})
    c = config_mod.load(cfg.path)
    assert c.restic_keep_nas["daily"] == c.restic_keep["daily"]


@pytest.mark.skipif(not have("restic"), reason="restic absent")
def test_nas_history_archive_forget(cfg, tmp_path):
    pw = tmp_path / "restic.pass"
    pw.write_text("secret-de-test\n")
    cfg.restic_password_file = str(pw)
    d = cfg.destinations["nas1"]
    d.path = str(tmp_path / "nas")
    repo = os.path.join(d.path, "pgbackrest", "backup", "main")
    os.makedirs(repo)
    with open(os.path.join(repo, "backup.info"), "w") as fh:
        fh.write("[backrest]\nbackrest-format=5\n")
    remote = dest_mod.restic_for(cfg, d)
    remote.init()

    # Désactivé : rien n'est enregistré
    assert dest_mod.archive_pgbackrest(cfg, d) == {}
    cfg.nas_db_weeks, cfg.nas_db_months = 4, 6
    r = dest_mod.archive_pgbackrest(cfg, d)
    assert r["history"] == 1
    # Un seul état par jour
    assert dest_mod.archive_pgbackrest(cfg, d)["history"] == 1
    import time
    os.makedirs(os.path.join(repo, "20261209-010000F"))
    with open(os.path.join(repo, "20261209-010000F", "backup.manifest"), "w") as fh:
        fh.write("x" * 100)
    assert dest_mod.archive_pgbackrest(cfg, d, now=time.time() + 21 * 3600)["history"] == 2
    snaps = dest_mod.archive_snapshots(remote)
    assert len(snaps) == 2 and all(dest_mod.ARCHIVE_TAG in s["tags"] for s in snaps)
    # Étiquette à part : n'apparaît pas parmi les instantanés de fichiers restaurables
    assert remote.snapshots() == []

    # Extraction d'un état (même commande que « odooguard nas-history --extract »)
    out = tmp_path / "extrait"
    src = os.path.join(d.path, "pgbackrest")
    remote.exec("restore", f"{snaps[-1]['id']}:{src}", "--target", str(out))
    assert (out / "backup" / "main" / "20261209-010000F" / "backup.manifest").exists()

    # Rétention : un par semaine (restic garde aussi le plus ancien tant que les semaines
    # demandées ne sont pas toutes remplies) -> l'état intermédiaire de la semaine part
    with open(os.path.join(repo, "backup.info"), "a") as fh:
        fh.write("[backup:current]\n")
    assert dest_mod.archive_pgbackrest(cfg, d, now=time.time() + 42 * 3600)["history"] == 3
    middle = dest_mod.archive_snapshots(remote)[1]["id"]
    dest_mod.forget_archives(cfg, remote)
    left = [s["id"] for s in dest_mod.archive_snapshots(remote)]
    assert len(left) == 2 and middle not in left
    # Historique désactivé : états retirés
    cfg.nas_db_weeks = cfg.nas_db_months = 0
    dest_mod.forget_archives(cfg, remote)
    assert dest_mod.archive_snapshots(remote) == []

