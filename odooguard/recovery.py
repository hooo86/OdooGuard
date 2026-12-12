"""Page « Reprise » du tableau de bord : récupérer les sauvegardes d'une installation
précédente depuis un disque externe (USB) ou un NAS, sur une installation neuve.

Le tableau de bord est cloisonné (aucune élévation) : chaque action est un travail
exécuté par ``odooguard-jobs``, qui appelle ``odooguard-recover-helper`` en root
(sudo, liste blanche). Les résultats sont gardés dans la table ``kv`` et affichés
par la page ; le journal de la reprise elle-même est lu dans
``/var/log/odooguard/reprise.log``.
"""

from __future__ import annotations

import json
import logging
import os
import re
import time

from odooguard.util import OdooGuardError, run

log = logging.getLogger("odooguard")

HELPER = "/usr/local/sbin/odooguard-recover-helper"
LOG = "/var/log/odooguard/reprise.log"
KV_SCAN = "recovery:scan"
KV_ANALYSE = "recovery:analyse"
NAME_RE = re.compile(r"^[a-z0-9]{2,16}$")


def helper(*args: str, stdin: str = "", timeout: float = 600) -> dict:
    res = run(["sudo", "-n", HELPER, *args], input=stdin, check=False, timeout=timeout)
    lines = [ln for ln in res.stdout.splitlines() if ln.startswith("{")]
    data = json.loads(lines[-1]) if lines else {}
    if res.returncode != 0 or not data.get("ok"):
        msg = data.get("error") or (res.stderr or res.stdout).strip()[-500:]
        raise OdooGuardError(f"reprise : {msg}", "command")
    return data


def job_scan(history) -> dict:
    """Disques branchés + sauvegardes OdooGuard reconnues sur les emplacements montés."""
    disks = helper("disks").get("disks", [])
    backups = helper("scan").get("backups", [])
    history.kv_put(KV_SCAN, {"ts": time.time(), "disks": disks, "backups": backups})
    for d in disks:
        log.info("disque %s %s (%s) : %s", d["name"], d.get("model") or "", d.get("tran") or "?",
                 ", ".join(f"{p['name']} {p['fstype'] or '?'} {p['label']}".strip() for p in d["partitions"]) or "-")
    for b in backups:
        log.info("sauvegarde reconnue : %s (%s)", b["base"], b["kind"])
    return {"message": f"{len(disks)} disque(s) externe(s), {len(backups)} sauvegarde(s) reconnue(s)"}


def job_mount(history, params: dict, mount: bool) -> dict:
    name = str(params.get("name", ""))
    if not NAME_RE.match(name):
        raise OdooGuardError("partition invalide", "usage")
    if mount:
        res = helper("mount", name)
        msg = f"{name} monté en lecture seule sur {res['mountpoint']} ({res.get('fstype')})"
    else:
        helper("umount", name)
        msg = f"{name} démonté : le disque peut être débranché"
    log.info("%s", msg)
    job_scan(history)
    return {"message": msg}


def job_analyse(cfg, history, params: dict) -> dict:
    from odooguard import settings
    location = str(params.get("location", ""))
    secret = settings.take_secret(cfg, params.get("restic_pass_token"))
    res = helper("analyse", location, stdin=secret)
    res.pop("ok", None)
    res.update(location=location, ts=time.time(), secret_given=bool(secret))
    history.kv_put(KV_ANALYSE, res)
    info = res.get("info") or {}
    log.info("emplacement : %s (%s)", info.get("base"), info.get("kind"))
    log.info("bases (pgBackRest) : %s", ", ".join(info.get("stanzas") or []) or "absentes")
    if res.get("error"):
        log.warning("%s", res["error"])
    if res.get("restic_ok"):
        log.info("fichiers : %d instantané(s) ; sauvegardes d'OdooGuard : %d", res.get("files_snapshots", 0),
                 len(res.get("self") or []))
    if res.get("self"):
        last = res["self"][-1]
        msg = (f"sauvegarde reconnue : OdooGuard du {last['time'][:16].replace('T', ' ')} ({last['host']}) "
               "— reprise complète possible")
    elif res.get("restic_ok") or info.get("stanzas"):
        msg = "sauvegarde reconnue sans sauvegarde d'OdooGuard : reprise des dépôts seulement"
    else:
        msg = res.get("error") or "rien de reconnu"
    return {"message": msg}


def job_start(cfg, history, params: dict) -> dict:
    from odooguard import settings
    mode = str(params.get("mode", ""))
    location = str(params.get("location", ""))
    secrets = {"restic_pass": settings.take_secret(cfg, params.get("restic_pass_token")),
               "cipher_pass": settings.take_secret(cfg, params.get("cipher_pass_token"))}
    analysed = history.kv_get(KV_ANALYSE) or {}
    if analysed.get("location") != location:
        raise OdooGuardError("analyser d'abord cet emplacement", "usage")
    if mode == "full" and not analysed.get("self"):
        raise OdooGuardError("pas de sauvegarde d'OdooGuard à cet emplacement : choisir « dépôts seulement »", "usage")
    helper("start", mode, location, stdin=json.dumps(secrets))
    msg = (f"reprise lancée depuis {location} ({'complète' if mode == 'full' else 'dépôts seulement'}) : "
           "le tableau de bord s'arrête quelques instants puis revient ; suivre l'avancement dans Reprise")
    log.info("%s", msg)
    return {"message": msg}


def read_log(limit: int = 200) -> list[str]:
    try:
        with open(LOG, encoding="utf-8", errors="replace") as fh:
            return fh.readlines()[-limit:]
    except OSError:
        return []


def log_state(lines: list[str]) -> str:
    text = "".join(lines[-30:])
    if not lines:
        return "none"
    if "Reprise terminée" in text or "Reprise des dépôts terminée" in text:
        return "done"
    if "ERREUR" in text or "Traceback" in text:
        return "failed"
    if os.path.exists(LOG) and time.time() - os.path.getmtime(LOG) > 6 * 3600:
        return "stale"
    return "running"
