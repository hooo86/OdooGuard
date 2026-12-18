"""Sauvegarde d'OdooGuard lui-même, et reprise d'une nouvelle installation.

**Sauvegarde** (``odooguard self-backup``, quotidienne) : tout ce qu'il faut pour
qu'une installation neuve reprenne EXACTEMENT là où l'ancienne s'est arrêtée,
rangé dans un instantané restic marqué ``odooguard-self`` (chiffré par
``restic.pass``, recopié sur chaque NAS avec les autres instantanés) :

* ``/etc/odooguard`` : configuration, phrase pgBackRest, mot de passe de
  réplication, secrets SMTP / Telegram / NAS, comptes du tableau de bord,
  certificat HTTPS, clés SSH (server01 et la VM de test continuent de les
  reconnaître : rien à réautoriser) — tout SAUF ``restic.pass``, qui reste sous
  pli scellé (c'est la clé de lecture) ;
* l'historique (base SQLite, copie cohérente), les rapports de test ;
* ``known_hosts`` et la configuration SSH du compte de service ;
* la planification (fichiers complémentaires des minuteurs) et le fuseau horaire ;
* le journal d'audit.

**Reprise** (``odooguard recover --from <emplacement>``, en root, sur une
installation neuve) : reconnaît l'emplacement (copie NAS, disque, dépôt local),
vérifie ``restic.pass``, restaure tout ce qui précède, injecte la phrase pgBackRest
dans la configuration de pgBackRest et recopie les dépôts. Seul secret à fournir :
``restic.pass``.
"""

from __future__ import annotations

import datetime as dt
import glob
import json
import logging
import os
import shutil
import socket
import sqlite3
import subprocess
import time

from odooguard.config import Config
from odooguard.util import OdooGuardError, run

log = logging.getLogger("odooguard")

SELF_TAG = "odooguard-self"
STAGE_NAME = "autosauvegarde"
META = "odooguard-autosauvegarde.json"
EXCLUDED = ("restic.pass",)  # clé de lecture : jamais dans la sauvegarde qu'elle déchiffre
KEEP = {"daily": "30", "weekly": "12", "monthly": "12"}
TIMER_DROPINS = "/etc/systemd/system/odooguard-*.timer.d"
SERVICE_HOME = "/var/lib/odooguard"
AUDIT_LOG = "/var/log/odooguard/audit.log"
PGBACKREST_CONFS = "/etc/pgbackrest/*.conf"


def stage_dir(cfg: Config) -> str:
    return os.path.join(cfg.state_dir, STAGE_NAME)


def _copy(src: str, root: str, files: list[str]) -> None:
    """Copie ``src`` (fichier ou dossier) sous ``root`` en gardant son chemin absolu."""
    if not os.path.exists(src):
        return
    dest = os.path.join(root, src.lstrip("/"))
    if os.path.isdir(src):
        for dirpath, dirnames, filenames in os.walk(src):
            rel = os.path.relpath(dirpath, src)
            out = os.path.normpath(os.path.join(dest, rel))
            os.makedirs(out, exist_ok=True)
            for f in filenames:
                if f in EXCLUDED and os.path.normpath(dirpath) == os.path.normpath(src):
                    continue
                p = os.path.join(dirpath, f)
                try:
                    shutil.copy2(p, os.path.join(out, f))
                    files.append(p)
                except OSError as exc:
                    log.warning("autosauvegarde : %s illisible (%s)", p, exc)
    else:
        os.makedirs(os.path.dirname(dest), exist_ok=True)
        shutil.copy2(src, dest)
        files.append(src)


def collect(cfg: Config, root: str) -> dict:
    """Rassemble sous ``root`` tout ce qui constitue l'installation OdooGuard."""
    if os.path.isdir(root):
        shutil.rmtree(root)
    os.makedirs(root, mode=0o700)
    files: list[str] = []
    etc = os.path.dirname(cfg.path)
    _copy(etc, root, files)
    # Historique : copie cohérente même pendant une écriture (API de sauvegarde SQLite)
    hist_out = os.path.join(root, cfg.history_db.lstrip("/"))
    os.makedirs(os.path.dirname(hist_out), exist_ok=True)
    src = sqlite3.connect(f"file:{cfg.history_db}?mode=ro", uri=True)
    dst = sqlite3.connect(hist_out)
    with dst:
        src.backup(dst)
    src.close()
    dst.close()
    files.append(cfg.history_db)
    _copy(os.path.join(cfg.state_dir, "reports"), root, files)
    for f in ("known_hosts", "config"):
        _copy(os.path.join(SERVICE_HOME, ".ssh", f), root, files)
    for d in glob.glob(TIMER_DROPINS):
        _copy(d, root, files)
    _copy(AUDIT_LOG, root, files)
    from odooguard.schedule import current_timezone
    build = ""
    try:
        build = open(os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "BUILD"),
                     encoding="utf-8").read().strip()
    except OSError:
        pass
    meta = {"date": dt.datetime.now(dt.timezone.utc).isoformat(timespec="seconds"),
            "hostname": socket.gethostname(), "version": build, "timezone": current_timezone(),
            "config": cfg.path, "history_db": cfg.history_db, "state_dir": cfg.state_dir,
            "repo_path": cfg.repo_path, "restic_repo": cfg.restic_repo,
            "files": len(files), "excluded": list(EXCLUDED)}
    with open(os.path.join(root, META), "w", encoding="utf-8") as fh:
        json.dump(meta, fh, indent=2, ensure_ascii=False)
    return meta


def self_backup(cfg: Config) -> dict:
    """Instantané restic ``odooguard-self`` de l'installation (configuration, historique…)."""
    from odooguard.files import Restic
    root = stage_dir(cfg)
    meta = collect(cfg, root)
    restic = Restic(cfg)
    res = restic.exec("backup", "--json", "--host", socket.gethostname(), "--tag", SELF_TAG, root,
                      timeout=1800)
    summary = {}
    for line in res.stdout.splitlines():
        try:
            msg = json.loads(line)
        except json.JSONDecodeError:
            continue
        if msg.get("message_type") == "summary":
            summary = msg
    if not summary.get("snapshot_id"):
        raise OdooGuardError("autosauvegarde : aucun instantané créé", "command")
    shutil.rmtree(root, ignore_errors=True)  # copie en clair des secrets : effacée aussitôt
    return {"label": summary["snapshot_id"][:8], "size": summary.get("total_bytes_processed"),
            "added": summary.get("data_added"),
            "message": f"OdooGuard sauvegardé ({meta['files']} fichiers : configuration, secrets "
                       f"sauf restic.pass, historique, clés SSH, planification)"}


def forget(restic) -> None:
    args = ["forget", "--tag", SELF_TAG, "--group-by", "host,tags", "--prune"]
    for k, v in KEEP.items():
        args += [f"--keep-{k}", v]
    restic.exec(*args, timeout=3600)


def self_snapshots(restic) -> list[dict]:
    res = restic.exec("--no-lock", "snapshots", "--json", "--tag", SELF_TAG, timeout=600)
    snaps = json.loads(res.stdout or "[]")
    snaps.sort(key=lambda s: s["time"])
    return snaps


# ------------------------------------------------------------------ reconnaissance d'un emplacement
def detect(location: str) -> dict:
    """Reconnaît une sauvegarde OdooGuard à ``location`` (copie NAS, disque, dépôt local).

    Cherche ``restic/`` et ``pgbackrest/`` dans ``location``, ``location/odooguard`` et
    ``location/OdooGuard`` (et les dépôts locaux ``/srv/odooguard``)."""
    if not os.path.isdir(location):
        raise OdooGuardError(f"emplacement introuvable : {location}", "usage")
    for base in (location, os.path.join(location, "odooguard"), os.path.join(location, "OdooGuard")):
        restic_dir = os.path.join(base, "restic")
        pgbr_dir = os.path.join(base, "pgbackrest")
        has_restic = os.path.isfile(os.path.join(restic_dir, "config"))
        has_pgbr = os.path.isdir(os.path.join(pgbr_dir, "backup"))
        if not (has_restic or has_pgbr):
            continue
        info = {"base": base, "restic": restic_dir if has_restic else "",
                "pgbackrest": pgbr_dir if has_pgbr else "", "stanzas": [], "manifest": None}
        if has_pgbr:
            info["stanzas"] = sorted(d for d in os.listdir(os.path.join(pgbr_dir, "backup"))
                                     if os.path.isfile(os.path.join(pgbr_dir, "backup", d, "backup.info")))
        for name in ("MANIFEST.json", "DERNIERE_COPIE.txt"):
            p = os.path.join(base, name)
            if os.path.isfile(p):
                try:
                    info["manifest"] = (json.load(open(p, encoding="utf-8")) if name.endswith(".json")
                                        else {"texte": open(p, encoding="utf-8").read().strip()[:300]})
                except (OSError, ValueError):
                    pass
                break
        info["kind"] = ("disque hors ligne" if os.path.isfile(os.path.join(base, "DERNIERE_COPIE.txt"))
                        else "copie NAS" if info["manifest"] else "dépôt OdooGuard")
        return info
    raise OdooGuardError(f"aucune sauvegarde OdooGuard reconnue dans {location} "
                         "(dossiers restic/ et pgbackrest/ attendus)", "usage")


SCAN_PATTERNS = ("/mnt/odooguard/*", "/mnt/*", "/media/*", "/media/*/*", "/run/media/*/*", "/srv/odooguard")


def scan(patterns=SCAN_PATTERNS) -> list[dict]:
    """Cherche automatiquement des sauvegardes OdooGuard sur les emplacements montés
    (NAS, disques USB, dépôt local). Les plus récentes d'abord."""
    seen, found = set(), []
    for pat in patterns:
        for loc in sorted(glob.glob(pat)):
            if not os.path.isdir(loc):
                continue
            try:
                info = detect(loc)
            except (OdooGuardError, OSError):
                continue
            if info["base"] in seen:
                continue
            seen.add(info["base"])
            stamp = 0.0
            for name in ("restic/index", "restic/snapshots", "pgbackrest/backup"):
                p = os.path.join(info["base"], name)
                if os.path.exists(p):
                    stamp = max(stamp, max((os.path.getmtime(os.path.join(p, f)) for f in os.listdir(p)),
                                           default=os.path.getmtime(p)))
            info["mtime"] = stamp
            found.append(info)
    found.sort(key=lambda i: i["mtime"], reverse=True)
    return found


def mount_smb(share: str, user: str, password: str, domain: str = "") -> str:
    """Monte un partage SMB en LECTURE SEULE pour la reprise (root)."""
    mp = "/mnt/odooguard-reprise"
    os.makedirs(mp, exist_ok=True)
    if os.path.ismount(mp):
        return mp
    cred = f"/run/odooguard-reprise-{os.getpid()}.cred"
    fd = os.open(cred, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    with os.fdopen(fd, "w") as fh:
        fh.write(f"username={user}\npassword={password}\n" + (f"domain={domain}\n" if domain else ""))
    try:
        res = run(["mount", "-t", "cifs", share, mp, "-o", f"ro,credentials={cred},vers=3.0"], check=False)
    finally:
        os.remove(cred)
    if res.returncode != 0:
        raise OdooGuardError(f"montage de {share} impossible : {(res.stderr or res.stdout).strip()[-300:]}", "mount")
    return mp


# ------------------------------------------------------------------ reprise
def _chown_tree(path: str, user: str = "odooguard") -> None:
    run(["chown", "-R", f"{user}:{user}", path], check=False)


def _say(msg: str) -> None:
    """Étape de la reprise : journal (affiché en direct dans le tableau de bord)."""
    log.info("%s", msg)
    print(f"[{time.strftime('%H:%M:%S')}] {msg}", flush=True)


def install_secret(src: str, dest: str, ts: str) -> None:
    """Remplace un secret (restic.pass, phrase pgBackRest) ; l'ancien est gardé à côté."""
    if os.path.exists(dest):
        if open(dest, encoding="utf-8").read().strip() == open(src, encoding="utf-8").read().strip():
            return
        shutil.copy2(dest, f"{dest}.avant-reprise-{ts}")
    os.makedirs(os.path.dirname(dest), exist_ok=True)
    shutil.copyfile(src, dest)
    os.chmod(dest, 0o600)
    _chown_tree(dest)


def inject_cipher(cipher_file: str) -> int:
    """Phrase pgBackRest réinjectée dans /etc/pgbackrest/*.conf ; renvoie le nombre de fichiers."""
    cipher = open(cipher_file, encoding="utf-8").read().strip()
    n = 0
    for conf in glob.glob(PGBACKREST_CONFS):
        text = open(conf, encoding="utf-8").read()
        if "repo1-cipher-pass=" in text:
            lines = [f"repo1-cipher-pass={cipher}" if l.startswith("repo1-cipher-pass=") else l
                     for l in text.splitlines()]
            with open(conf, "w", encoding="utf-8") as fh:
                fh.write("\n".join(lines) + "\n")
            n += 1
    return n


SERVICES = ["odooguard-web.service", "odooguard-jobs.service", "odooguard-walreceiver.service",
            "odooguard-walingest.service"]


def stop_services() -> list[str]:
    run(["systemctl", "stop", *SERVICES], check=False)
    units = run(["systemctl", "list-units", "--plain", "--no-legend", "odooguard-*.timer"], check=False).stdout
    timers = [l.split()[0] for l in units.splitlines() if l.strip() and not l.startswith("odooguard-reprise")]
    if timers:
        run(["systemctl", "stop", *timers], check=False)
    return timers


def start_services(timers: list[str]) -> None:
    run(["systemctl", "daemon-reload"], check=False)
    if timers:
        run(["systemctl", "start", *timers], check=False)
    run(["systemctl", "start", *reversed(SERVICES)], check=False)


def copy_repositories(info: dict, cfg: Config, report: dict) -> None:
    for kind, dst in (("pgbackrest", cfg.repo_path), ("restic", cfg.restic_repo)):
        if info.get(kind) and os.path.realpath(info[kind]) != os.path.realpath(dst):
            os.makedirs(dst, exist_ok=True)
            _say(f"recopie du dépôt {kind} : {info[kind]} -> {dst} (peut durer longtemps)")
            res = run(["rsync", "-a", "--no-owner", "--no-group", "--chmod=Du=rwx,Dg=rx,Do=,Fu=rw,Fg=r,Fo=",
                       info[kind].rstrip("/") + "/", dst.rstrip("/") + "/"], check=False, timeout=None)
            if res.returncode not in (0, 24):
                raise OdooGuardError(f"recopie du dépôt {kind} en échec : {res.stderr[-300:]}", "io")
            _chown_tree(dst)
            report["steps"].append(f"dépôt {kind} recopié dans {dst}")
            _say(f"dépôt {kind} recopié")


def recover_repos(cfg: Config, info: dict, *, cipher_file: str | None = None) -> dict:
    """Reprise SANS sauvegarde d'OdooGuard : seuls les dépôts (bases et fichiers) sont
    recopiés ; la configuration de cette installation est gardée. Il faut alors que
    restic.pass et la phrase pgBackRest soient ceux de l'ancienne installation."""
    if os.geteuid() != 0:
        raise OdooGuardError("la reprise se lance en root", "usage")
    ts = time.strftime("%Y%m%d-%H%M%S")
    report = {"mode": "dépôts seulement", "steps": []}
    timers = stop_services()
    try:
        if cipher_file:
            install_secret(cipher_file, os.path.join(os.path.dirname(cfg.path), "pgbackrest-cipher.pass"), ts)
            n = inject_cipher(cipher_file)
            report["steps"].append(f"phrase pgBackRest installée ({n} fichier(s) de configuration)")
        copy_repositories(info, cfg, report)
    finally:
        start_services(timers)
    report["steps"].append("services et minuteurs relancés")
    return report


def recover(cfg: Config, info: dict, *, snapshot: str = "latest", copy_repos: bool = True,
            dry_run: bool = False, password_file: str | None = None) -> dict:
    """Restaure l'installation depuis l'emplacement reconnu ``info`` (root)."""
    from odooguard.files import Restic
    if os.geteuid() != 0 and not dry_run:
        raise OdooGuardError("la reprise se lance en root (sudo odooguard recover …)", "usage")
    password_file = password_file or cfg.restic_password_file
    if not os.path.isfile(password_file):
        raise OdooGuardError(f"{password_file} absent : y copier restic.pass (pli scellé)", "usage")
    if not info.get("restic"):
        raise OdooGuardError("pas de dépôt restic à cet emplacement : configuration d'OdooGuard introuvable", "usage")
    src = Restic(cfg, repo=info["restic"], password_file=password_file)
    try:
        snaps = self_snapshots(src)
    except OdooGuardError as exc:
        if "wrong password" in str(exc) or "no key found" in str(exc):
            raise OdooGuardError("restic.pass ne correspond pas à ce dépôt (mauvais secret)", "usage") from None
        raise
    if not snaps:
        raise OdooGuardError("aucune sauvegarde d'OdooGuard (instantané « odooguard-self ») dans ce dépôt : "
                             "elle n'existe que depuis l'activation de l'autosauvegarde", "usage")
    snap = snaps[-1] if snapshot == "latest" else next(
        (s for s in snaps if s["id"].startswith(snapshot) or s.get("short_id") == snapshot), None)
    if snap is None:
        raise OdooGuardError(f"instantané {snapshot} introuvable", "usage")
    work = os.path.join(os.path.dirname(cfg.state_dir.rstrip("/")) or "/var/lib", "odooguard-reprise")
    shutil.rmtree(work, ignore_errors=True)
    os.makedirs(work, mode=0o700)
    src.exec("restore", snap["id"], "--target", work, timeout=3600)
    found = glob.glob(os.path.join(work, "**", STAGE_NAME, META), recursive=True)
    if not found:
        raise OdooGuardError("instantané sans métadonnées d'autosauvegarde", "command")
    root = os.path.dirname(found[0])
    meta = json.load(open(found[0], encoding="utf-8"))
    report = {"snapshot": snap["short_id"], "date": snap["time"], "source": meta, "steps": []}
    if dry_run:
        shutil.rmtree(work, ignore_errors=True)
        return report
    ts = time.strftime("%Y%m%d-%H%M%S")
    _say(f"sauvegarde d'OdooGuard du {snap['time'][:19]} ({meta.get('hostname')}) : restauration")
    timers = stop_services()
    if password_file != cfg.restic_password_file:
        install_secret(password_file, cfg.restic_password_file, ts)
        report["steps"].append("restic.pass installé")

    # 1. /etc/odooguard (l'actuel est gardé à côté ; restic.pass actuel conservé)
    etc_src = os.path.join(root, os.path.dirname(meta["config"]).lstrip("/"))
    etc_dst = os.path.dirname(cfg.path)
    if os.path.isdir(etc_dst):
        shutil.copytree(etc_dst, f"{etc_dst}.avant-reprise-{ts}", symlinks=True)
    for dirpath, _, filenames in os.walk(etc_src):
        out = os.path.join(etc_dst, os.path.relpath(dirpath, etc_src))
        os.makedirs(out, exist_ok=True)
        for f in filenames:
            shutil.copy2(os.path.join(dirpath, f), os.path.join(out, f))
    _chown_tree(etc_dst)
    os.chmod(etc_dst, 0o700)
    report["steps"].append(f"configuration et secrets restaurés dans {etc_dst} (ancienne : {etc_dst}.avant-reprise-{ts})")

    # 2. phrase pgBackRest injectée dans la configuration de pgBackRest
    cipher_file = os.path.join(etc_dst, "pgbackrest-cipher.pass")
    if os.path.isfile(cipher_file):
        inject_cipher(cipher_file)
        report["steps"].append("phrase de chiffrement pgBackRest réinjectée dans /etc/pgbackrest")
    _say("configuration et secrets restaurés")

    # 3. historique, rapports, known_hosts, planification, audit
    from odooguard import config as config_mod
    new_cfg = config_mod.load(cfg.path)
    for rel_src, dst in ((meta["history_db"], new_cfg.history_db),):
        p = os.path.join(root, rel_src.lstrip("/"))
        if os.path.isfile(p):
            os.makedirs(os.path.dirname(dst), exist_ok=True)
            if os.path.exists(dst):
                shutil.move(dst, f"{dst}.avant-reprise-{ts}")
            shutil.copy2(p, dst)
            _chown_tree(dst)
            report["steps"].append(f"historique restauré ({dst})")
    rep_src = os.path.join(root, os.path.join(meta["state_dir"], "reports").lstrip("/"))
    if os.path.isdir(rep_src):
        shutil.copytree(rep_src, os.path.join(new_cfg.state_dir, "reports"), dirs_exist_ok=True)
        _chown_tree(os.path.join(new_cfg.state_dir, "reports"))
    ssh_src = os.path.join(root, SERVICE_HOME.lstrip("/"), ".ssh")
    if os.path.isdir(ssh_src):
        os.makedirs(os.path.join(SERVICE_HOME, ".ssh"), mode=0o700, exist_ok=True)
        for f in os.listdir(ssh_src):
            shutil.copy2(os.path.join(ssh_src, f), os.path.join(SERVICE_HOME, ".ssh", f))
        _chown_tree(os.path.join(SERVICE_HOME, ".ssh"))
        report["steps"].append("empreintes SSH connues (known_hosts) restaurées")
    dropins = glob.glob(os.path.join(root, TIMER_DROPINS.lstrip("/")))
    for d in dropins:
        dst = os.path.join("/etc/systemd/system", os.path.basename(d))
        shutil.copytree(d, dst, dirs_exist_ok=True)
    if dropins:
        report["steps"].append(f"planification restaurée ({len(dropins)} minuteur(s))")
    audit_src = os.path.join(root, AUDIT_LOG.lstrip("/"))
    if os.path.isfile(audit_src):
        shutil.copy2(audit_src, f"{AUDIT_LOG}.avant-reprise-{ts}")
        report["steps"].append(f"ancien journal d'audit : {AUDIT_LOG}.avant-reprise-{ts}")
    if meta.get("timezone"):
        run(["timedatectl", "set-timezone", meta["timezone"]], check=False)

    _say("historique, empreintes SSH et planification restaurés")
    # 4. dépôts recopiés (historique complet des sauvegardes)
    try:
        if copy_repos:
            copy_repositories(info, new_cfg, report)
    finally:
        shutil.rmtree(work, ignore_errors=True)
        start_services(timers)
    report["steps"].append("services et minuteurs relancés")
    return report
