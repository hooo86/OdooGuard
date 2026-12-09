"""Copies de second niveau vers les NAS (192.168.8.30, 192.168.3.19...).

Les dépôts primaires (pgBackRest, restic) sont sur le disque local
d'OdooGuard. Chaque heure, ils sont recopiés (incrémentalement) sur chaque destination :

* dépôt pgBackRest : ``rsync`` du répertoire (un dépôt pgBackRest est un simple
  arbre de fichiers immuables + fichiers ``*.info`` ; la copie, faite sous
  verrou après la sauvegarde, est elle-même un dépôt valide, restaurable avec
  ``--repo1-path`` sans OdooGuard) ;
* dépôt restic : ``restic copy`` (dédupliqué, chiffré).

Avant toute copie : point de montage actif, test d'écriture réel avec relecture
(erreurs d'E/S déjà constatées sur le NAS principal), espace libre. Après :
contrôle que la destination liste bien la dernière sauvegarde.
"""

from __future__ import annotations

import hashlib
import json
import logging
import os
import time

from odooguard.config import Config, Destination
from odooguard.files import Restic
from odooguard.pg import PgBackRest
from odooguard.util import OdooGuardError, check_free_space, io_probe, run, run_streaming

log = logging.getLogger("odooguard")


def preflight(dest: Destination) -> dict:
    if dest.share and dest.mountpoint and not os.path.ismount(dest.mountpoint):
        # NAS géré depuis le tableau de bord : on tente de le remonter (coupure
        # réseau, redémarrage du NAS) avant de conclure à son absence.
        from odooguard import nas
        try:
            nas.ensure_mounted(dest)
        except OdooGuardError as exc:
            log.warning("remontage de %s impossible : %s", dest.name, exc)
    if dest.mountpoint and not os.path.ismount(dest.mountpoint):
        raise OdooGuardError(
            f"destination {dest.name} : {dest.mountpoint} n'est pas monté (NAS absent ?)", "mount")
    if not os.path.isdir(dest.path):
        raise OdooGuardError(f"destination {dest.name} : répertoire {dest.path} absent", "mount")
    check_free_space(dest.path, dest.min_free_gb, f"destination {dest.name}")
    probe = io_probe(dest.path)
    return {"probe_seconds": round(probe, 3)}


def copy_pgbackrest(cfg: Config, dest: Destination, progress=None, verify: bool = True) -> dict:
    """rsync du dépôt pgBackRest vers le NAS, puis (verify) contrôle de la dernière sauvegarde.

    Appelée deux fois par la copie : une passe principale SANS verrou (longue : les
    sauvegardes continuent pendant ce temps), puis une passe finale courte SOUS le verrou
    « db », qui rattrape les derniers changements et vérifie une copie cohérente.
    """
    target = os.path.join(dest.path, "pgbackrest")
    os.makedirs(target, exist_ok=True)
    from odooguard.files import RSYNC_ENV, rsync_progress_cb, rsync_transfer_size
    src = cfg.repo_path.rstrip("/") + "/"
    # Certains NAS (SMB) ne conservent pas la date de modification fixée par rsync : la
    # date sur le NAS est celle de la copie. Comparer taille ET date renverrait alors tout
    # le dépôt à chaque passage. Or les fichiers de données de pgBackRest ne changent
    # jamais une fois écrits : comparaison sur la taille (--size-only), sans fixer de date.
    # Les seuls fichiers réécrits (index backup.info / archive.info et leurs .copy, petits)
    # sont recopiés à part, comparés sur leur contenu (--checksum).
    # --delete-after : les sauvegardes expirées localement sont retirées de la copie
    # seulement une fois tout le reste transféré. Pas d'ACL/propriétaire (CIFS).
    index = ["--include=*/", "--include=*.info", "--include=*.info.copy", "--exclude=*"]
    cmd = ["rsync", "-r", "--size-only", "--delete-after", "--exclude=*.info", "--exclude=*.info.copy",
           "--stats", "--info=progress2", "--no-inc-recursive", "--timeout=900", src, target + "/"]
    cmd_index = ["rsync", "-r", "--checksum", "--timeout=900", *index, src, target + "/"]
    total = None
    if progress is not None:
        progress.update(phase=f"analyse des changements à copier vers {dest.name}")
        total = rsync_transfer_size(cmd)
        progress.update(phase=f"copie du dépôt base vers {dest.name}")
        if total == 0:
            progress.update(percent=100.0, force=True)
    import time as _time
    t0 = _time.monotonic()
    res = run_streaming(cmd, rsync_progress_cb(progress, total), env=RSYNC_ENV, timeout=6 * 3600)
    seconds = _time.monotonic() - t0
    from odooguard.files import _rsync_stats
    st = _rsync_stats(res.stdout)
    transfer = {"bytes": st.get("total transferred file size", 0),
                "files": st.get("number of regular files transferred", 0), "seconds": round(seconds, 1)}
    run(cmd_index, env=RSYNC_ENV, timeout=1800)
    if not verify:
        return {"label": None, "rsync": res.stdout[-600:], "transfer": transfer}
    # Contrôle : la copie doit être lisible par pgBackRest et contenir la même
    # dernière sauvegarde que le dépôt local.
    local = PgBackRest(cfg).info().last()
    remote = PgBackRest(cfg).info(repo_path=target).last()
    if not local or not remote or local.label != remote.label:
        raise OdooGuardError(
            f"destination {dest.name} : la copie pgBackRest ne contient pas la dernière "
            f"sauvegarde ({local.label if local else '-'})", "io")
    return {"label": remote.label, "rsync": res.stdout[-600:], "transfer": transfer}


def restic_for(cfg: Config, dest: Destination) -> Restic:
    return Restic(cfg, repo=os.path.join(dest.path, "restic"),
                  password_file=dest.restic_password_file or cfg.restic_password_file)


def copy_restic(cfg: Config, dest: Destination) -> dict:
    local = Restic(cfg)
    remote = restic_for(cfg, dest)
    if not os.path.exists(os.path.join(remote.repo, "config")):
        remote.init(copy_from=local)
    local.copy_to(remote)
    last_local = (local.snapshots() or [{}])[-1].get("id")
    remote_ids = {s["id"] for s in remote.snapshots()}
    if last_local and last_local not in remote_ids:
        # restic copy conserve les identifiants d'origine dans « original »
        originals = {s.get("original") for s in remote.snapshots()}
        if last_local not in originals:
            raise OdooGuardError(f"destination {dest.name} : dernier instantané restic absent", "io")
    return {"snapshots": len(remote_ids)}


# ------------------------------------------------------------------ historique long de la base (NAS)
# La copie pgBackRest du NAS est un miroir du dépôt local : elle suit sa rétention (les
# sauvegardes expirées sur OdooGuard en sont retirées). Pour garder la base PLUS longtemps
# sur le NAS, un état de cette copie (vérifiée, cohérente) est enregistré une fois par jour
# dans le dépôt restic du NAS, sous une étiquette à part. Les fichiers de pgBackRest ne
# changent jamais une fois écrits : restic les déduplique, chaque état ne coûte que les
# nouvelles sauvegardes. Chaque état est un dépôt pgBackRest complet, restaurable sans
# OdooGuard (restic restore, puis pgbackrest --repo1-path=...), jusqu'à n'importe quel instant
# de la fenêtre de rétention d'OdooGuard qui précède sa date.
ARCHIVE_TAG = "odooguard-pgarchive"
ARCHIVE_HOST = "odooguard"
ARCHIVE_EVERY = 20 * 3600  # un état par jour suffit (rétention par semaine et par mois)


def nas_history_enabled(cfg: Config) -> bool:
    return bool(cfg.nas_db_weeks or cfg.nas_db_months)


def archive_snapshots(restic: Restic) -> list[dict]:
    res = restic.exec("--no-lock", "snapshots", "--json", "--tag", ARCHIVE_TAG, timeout=600)
    snaps = json.loads(res.stdout or "[]")
    snaps.sort(key=lambda s: s["time"])
    return snaps


def archive_pgbackrest(cfg: Config, dest: Destination, now: float | None = None) -> dict:
    """Enregistre (au plus une fois par jour) l'état de la copie pgBackRest du NAS."""
    if not nas_history_enabled(cfg):
        return {}
    remote = restic_for(cfg, dest)
    snaps = archive_snapshots(remote)
    now = time.time() if now is None else now
    if snaps:
        import datetime as dt
        last = dt.datetime.fromisoformat(snaps[-1]["time"].replace("Z", "+00:00")).timestamp()
        if now - last < ARCHIVE_EVERY:
            return {"history": len(snaps)}
    target = os.path.join(dest.path, "pgbackrest")
    # Partage SMB : numéros d'inode et ctime instables ; la taille et la date suffisent
    # (fichiers de pgBackRest jamais réécrits, sauf les petits index *.info).
    res = remote.exec("backup", "--json", "--host", ARCHIVE_HOST, "--tag", ARCHIVE_TAG,
                      "--ignore-inode", "--ignore-ctime", target, timeout=12 * 3600)
    summary = {}
    for line in res.stdout.splitlines():
        try:
            msg = json.loads(line)
        except json.JSONDecodeError:
            continue
        if msg.get("message_type") == "summary":
            summary = msg
    if not summary.get("snapshot_id"):
        raise OdooGuardError(f"destination {dest.name} : historique de la base non enregistré", "io")
    return {"history": len(snaps) + 1, "history_added": summary.get("data_added")}


def forget_archives(cfg: Config, restic: Restic) -> None:
    """Rétention de l'historique long de la base sur un NAS (sans prune : fait ensuite)."""
    if nas_history_enabled(cfg):
        args = ["forget", "--tag", ARCHIVE_TAG, "--group-by", "host,tags"]
        if cfg.nas_db_weeks:
            args += ["--keep-weekly", str(cfg.nas_db_weeks)]
        if cfg.nas_db_months:
            args += ["--keep-monthly", str(cfg.nas_db_months)]
        restic.exec(*args, timeout=3600)
        return
    # Historique long désactivé : les états enregistrés sont retirés.
    ids = [s["id"] for s in archive_snapshots(restic)]
    if ids:
        restic.exec("forget", *ids, timeout=3600)


MANIFEST = "MANIFEST.json"
MANIFEST_FILES = "MANIFEST.files.tsv"


def _atomic_write(path: str, data: bytes) -> None:
    tmp = path + ".tmp"
    with open(tmp, "wb") as fh:
        fh.write(data)
        fh.flush()
        os.fsync(fh.fileno())
    os.replace(tmp, path)


def write_manifest(cfg: Config, dest: Destination, pg_label: str, restic_snapshots: int) -> dict:
    """Écrit la liste des fichiers (chemin, taille) d'une copie NAS VÉRIFIÉE.

    Utilisé par la copie hors ligne vers G:\\ (deploy/windows/Copy-OdooGuardOffline.ps1) :
    elle copie l'arborescence puis contrôle que CHAQUE fichier listé est présent
    sur G:\\ avec la même taille. Une copie interrompue, ou faite pendant
    qu'OdooGuard modifiait le NAS, est ainsi détectée au lieu d'être prise pour
    une copie valide. Écrit seulement après la vérification de la copie NAS.

    Deux fichiers (Windows PowerShell 5.1 ne lit pas les JSON de plus de 2 Mo) :
    * ``MANIFEST.files.tsv`` : une ligne « chemin<TAB>taille » par fichier ;
    * ``MANIFEST.json`` : en-tête (date, dernière sauvegarde, totaux, SHA-256 du TSV),
      écrit en dernier : il ne désigne jamais un TSV incomplet.
    """
    rows = []
    total = 0
    for sub in ("pgbackrest", "restic"):
        root = os.path.join(dest.path, sub)
        for dirpath, dirnames, filenames in os.walk(root):
            dirnames[:] = [d for d in dirnames if d != "locks"]  # verrous restic : transitoires
            for f in filenames:
                if f.endswith(".tmp"):
                    continue
                full = os.path.join(dirpath, f)
                size = os.path.getsize(full)
                rows.append((os.path.relpath(full, dest.path).replace(os.sep, "/"), size))
                total += size
    rows.sort()
    tsv = "".join(f"{p}\t{n}\n" for p, n in rows).encode("utf-8")
    _atomic_write(os.path.join(dest.path, MANIFEST_FILES), tsv)
    header = {"format": 1, "site": cfg.site, "destination": dest.name,
              "generated_at": int(time.time()),
              "generated_at_iso": time.strftime("%Y-%m-%dT%H:%M:%S%z"),
              "pgbackrest_last_backup": pg_label, "restic_snapshots": restic_snapshots,
              "file_count": len(rows), "total_bytes": total,
              "files_sha256": hashlib.sha256(tsv).hexdigest()}
    _atomic_write(os.path.join(dest.path, MANIFEST),
                  json.dumps(header, indent=2, ensure_ascii=False).encode("utf-8"))
    return {"file_count": len(rows), "total_bytes": total}
