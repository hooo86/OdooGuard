"""Exécution des travaux demandés depuis le tableau de bord.

Le service web est cloisonné (systemd : lecture seule sur les dépôts, aucune
élévation) : il ne fait qu'ENREGISTRER une demande dans la table ``jobs``.
Le service ``odooguard-jobs`` (ce module) la prend en charge, RE-VALIDE les
droits et les paramètres, puis l'exécute avec exactement le même code que la
ligne de commande (mêmes confirmations, mêmes verrous, même audit).
Le journal de chaque travail est écrit dans ``<state_dir>/jobs/<id>.log`` et
affiché en direct dans l'assistant.

Rôles (fichier des comptes web) :
  lecteur    consultation uniquement
  operateur  copies de restauration SANS écrasement (nouveau nom, VM de test), test de restauration
  admin      en plus : remplacement d'une base existante, y compris en production
"""

from __future__ import annotations

import datetime as dt
import json
import logging
import os
import re
import signal
import time

from odooguard.audit import Auditor
from odooguard.config import Config
from odooguard.history import History
from odooguard.restore import Restorer, validate_db_name
from odooguard.util import OdooGuardError, file_lock

log = logging.getLogger("odooguard")

ROLES = ("lecteur", "operateur", "admin")

ADMIN_JOBS = ("schedule", "notify-save", "notify-test", "telegram-discover", "user-save", "user-delete",
              "monitoring-save", "databases-save", "nas-enable",
              "testvm-save", "testvm-test", "testvm-default", "testvm-delete", "thresholds-save",
              "restoretest-ignore",
              "retention-save", "externals-save", "odooevents-save", "group-save", "group-delete", "group-test",
              "certificate-save", "cloudflare-save", "webcert-renew", "webcert-test", "webcert-token",
              "webcert-obtain")
RECOVERY_JOBS = ("recovery-scan", "recovery-mount", "recovery-umount", "recovery-analyse", "recovery-start")

# Sauvegardes lançables depuis le tableau de bord -> service systemd (le même que
# celui des planifications : mêmes verrous, alertes OnFailure, journaux, progression).
BACKUP_UNITS = {
    "db-full": ("odooguard-backup-db@full.service", "base : sauvegarde complète"),
    "db-diff": ("odooguard-backup-db@diff.service", "base : sauvegarde différentielle"),
    "db-incr": ("odooguard-backup-db@incr.service", "base : sauvegarde incrémentale"),
    "files": ("odooguard-backup-files.service", "fichiers (filestore, modules, configuration)"),
    "copy": ("odooguard-copy.service", "copie vers les NAS"),
    "self": ("odooguard-self-backup.service", "OdooGuard lui-même (configuration, historique)"),
}


def start_backup(what: str) -> dict:
    """Démarre le service de sauvegarde demandé (sans attendre sa fin)."""
    if what not in BACKUP_UNITS:
        raise OdooGuardError(f"sauvegarde inconnue : {what}", "usage")
    unit, label = BACKUP_UNITS[what]
    from odooguard.util import run
    state = run(["systemctl", "is-active", unit], check=False).stdout.strip()
    if state in ("active", "activating"):
        raise OdooGuardError(f"{label} : déjà en cours", "usage")
    res = run(["sudo", "-n", "/usr/bin/systemctl", "start", "--no-block", unit], check=False)
    if res.returncode != 0:
        raise OdooGuardError(f"démarrage de {unit} impossible : {(res.stderr or res.stdout).strip()[-300:]}",
                             "command")
    return {"unit": unit, "message": f"{label} lancée (service {unit}) : suivre la progression "
                                     "dans « Sauvegardes »"}
ROLE_RANK = {r: i for i, r in enumerate(ROLES)}

# Travaux de commande, exécutés tout de suite par le service même pendant un travail long
CONTROL_JOBS = ("task-stop",)
# Services qu'un opérateur peut arrêter depuis le tableau de bord (systemctl stop : le service
# et tout ce qu'il a lancé, rsync, restic, pgBackRest ; l'exécution est notée « interrompue »).
STOPPABLE_UNIT = re.compile(r"^odooguard-(backup-db@(full|diff|incr)|backup-files|copy|self-backup|"
                            r"verify@(quick|full)|maintenance|restore-test)\.service$")
JOBS_UNIT = "odooguard-jobs.service"


class JobCancelled(KeyboardInterrupt):
    """Arrêt d'un travail demandé depuis le tableau de bord (traité comme une interruption)."""


def stop_task(history: History, pid: int, by: str) -> dict:
    """Arrête la tâche exécutée par le processus ``pid`` (sauvegarde, copie, travail…)."""
    from odooguard.progress import read_all
    from odooguard.util import pid_alive, unit_of_pid
    known = {r.get("pid") for r in history.running_runs()} | {p.get("pid") for p in read_all(_state_dir[0])}
    if not pid or pid not in known:
        raise OdooGuardError("tâche introuvable ou déjà terminée", "usage")
    if not pid_alive(pid):
        raise OdooGuardError("la tâche est déjà terminée", "usage")
    unit = unit_of_pid(pid)
    if unit == JOBS_UNIT:
        job = history.job_by_pid(pid)
        if not job:
            raise OdooGuardError("travail introuvable", "usage")
        history.job_request_cancel(job["id"], by)
        return {"message": f"arrêt du travail n°{job['id']} ({job['kind']}) demandé", "job": job["id"]}
    if STOPPABLE_UNIT.match(unit or ""):
        from odooguard.util import run
        res = run(["sudo", "-n", "/usr/bin/systemctl", "stop", "--no-block", unit], check=False)
        if res.returncode != 0:
            raise OdooGuardError(f"arrêt de {unit} impossible : {(res.stderr or res.stdout).strip()[-300:]}",
                                 "command")
        return {"message": f"arrêt demandé : {unit} (l'exécution sera notée « interrompue »)", "unit": unit}
    if unit:
        raise OdooGuardError(f"{unit} ne peut pas être arrêté depuis le tableau de bord", "usage")
    try:  # lancée à la main (sans systemd) par le compte odooguard
        os.kill(pid, signal.SIGTERM)
    except PermissionError:
        raise OdooGuardError("tâche lancée par un autre compte (root ?) : l'arrêter sur le serveur", "usage") from None
    return {"message": f"signal d'arrêt envoyé au processus {pid}"}


_state_dir = [""]


def can(role: str, needed: str) -> bool:
    return ROLE_RANK.get(role, -1) >= ROLE_RANK[needed]


def validate_restore_params(cfg: Config, role: str, p: dict) -> dict:
    """Contrôle complet d'une demande de restauration (web ET worker)."""
    db = validate_db_name(str(p.get("db", "")))
    if db not in cfg.databases:
        raise OdooGuardError(f"base source inconnue : {db}", "usage")
    as_name = validate_db_name(str(p.get("as_name") or db))
    target = cfg.target(str(p.get("target", "")))
    when = p.get("when")
    if when:
        when = dt.datetime.fromisoformat(when)
        if when.tzinfo is None:
            when = when.astimezone()
        if when > dt.datetime.now(dt.timezone.utc):
            raise OdooGuardError("l'instant demandé est dans le futur", "usage")
    # mode : copy (nouveau nom, neutralisée) | replace (même nom, sur place) |
    #        promote (restaurée à côté, contrôlée, puis mise en production)
    mode = str(p.get("mode") or ("replace" if p.get("replace") else "copy"))
    if mode not in ("copy", "replace", "promote"):
        raise OdooGuardError(f"mode de restauration inconnu : {mode}", "usage")
    promote = mode == "promote"
    replace = mode == "replace"
    # Écraser la base de destination si elle existe (l'ancienne est renommée, jamais supprimée)
    overwrite = bool(p.get("overwrite")) or replace or promote
    if not can(role, "operateur"):
        raise OdooGuardError("droits insuffisants (rôle opérateur requis)", "usage")
    if (replace or promote) and not can(role, "admin"):
        raise OdooGuardError("remplacer ou mettre en production une base exige le rôle admin", "usage")
    if overwrite and target.is_production and not can(role, "admin"):
        raise OdooGuardError("écraser une base sur le serveur de production exige le rôle admin", "usage")
    if promote:
        if not target.is_production:
            raise OdooGuardError("« mettre en production » ne vise que le serveur de production", "usage")
        as_name = db
    if target.is_production and as_name == db and mode == "copy":
        raise OdooGuardError("restaurer sous le même nom en production remplace la base : "
                             "choisir « remplacer » ou « mettre en production » (rôle admin)", "usage")
    neutralize = p.get("neutralize", "auto")
    if neutralize not in ("auto", "yes", "no"):
        raise OdooGuardError("neutralisation : auto, yes ou no", "usage")
    if neutralize == "no" and not (target.is_production and as_name == db):
        # Une copie non neutralisée enverrait des courriels réels aux clients.
        raise OdooGuardError("une copie (autre nom ou VM de test) est toujours neutralisée", "usage")
    confirm = p.get("confirm") or None
    # Retaper le nom : tout ce qui touche la production ; une copie écrasée ailleurs : case cochée suffit
    needs_confirm = replace or promote or (overwrite and target.is_production)
    if needs_confirm and confirm != as_name:
        raise OdooGuardError(f"confirmation : retaper exactement « {as_name} »", "usage")
    return {"db": db, "as_name": as_name, "target": target.name, "when": when, "mode": mode,
            "replace": replace, "promote": promote, "overwrite": overwrite, "needs_confirm": needs_confirm,
            "neutralize": False if promote else {"auto": None, "yes": True, "no": False}[neutralize],
            "with_filestore": bool(p.get("with_filestore", True)), "confirm": confirm if needs_confirm else as_name}


class _JobLog(logging.Handler):
    def __init__(self, path: str):
        super().__init__(logging.INFO)
        self.fh = open(path, "a", encoding="utf-8")
        self.setFormatter(logging.Formatter("%(asctime)s %(levelname)s %(message)s", "%H:%M:%S"))

    def emit(self, record):
        self.fh.write(self.format(record) + "\n")
        self.fh.flush()

    def close(self):
        self.fh.close()
        super().close()


def run_job(cfg: Config, history: History, job: dict) -> None:
    jobs_dir = os.path.join(cfg.state_dir, "jobs")
    os.makedirs(jobs_dir, exist_ok=True)
    log_path = os.path.join(jobs_dir, f"{job['id']}.log")
    history.job_update(job["id"], log_path=log_path)
    handler = _JobLog(log_path)
    lg = logging.getLogger("odooguard")
    lg.addHandler(handler)
    previous_level = lg.level
    if lg.getEffectiveLevel() > logging.INFO:
        lg.setLevel(logging.INFO)  # le journal du travail doit tout montrer
    os.environ["ODOOGUARD_ACTOR"] = job["user"]
    auditor = Auditor(history, cfg.audit_log)
    params = json.loads(job["params"])
    try:
        log.info("travail n°%s (%s) demandé par %s", job["id"], job["kind"], job["user"])
        if job["kind"] == "restore-db":
            v = validate_restore_params(cfg, job["role"], params)
            log.info("restauration de %s -> %s sur %s, instant : %s", v["db"], v["as_name"],
                     v["target"], v["when"] or "dernier état")
            with file_lock(cfg.lock_dir, "restore", wait=0):
                run_id = history.start("restore", "db")
                try:
                    target = cfg.target(v["target"])
                    if not target.is_production and v["target"] in cfg.targets:
                        # VM de test : modules au même instant que la base (sinon colonnes manquantes
                        # quand un module a été mis à jour depuis l'instant restauré)
                        from odooguard import testvm
                        try:
                            testvm.push_modules(cfg, auditor, target, v["when"])
                        except Exception as exc:  # noqa: BLE001 - la restauration est tentée malgré tout
                            log.warning("modules non recopiés sur %s : %s", target.name, str(exc)[:300])
                    result = Restorer(cfg, auditor).restore_db(
                        db=v["db"], as_name=v["as_name"], when=v["when"], target_name=v["target"],
                        neutralize=v["neutralize"], with_filestore=v["with_filestore"],
                        force=v["overwrite"], confirm=v["confirm"], promote=v["promote"])
                except Exception as exc:
                    history.finish(run_id, "failed", message=str(exc), category=getattr(exc, "category", "error"))
                    raise
                history.finish(run_id, "success", message=f"{v['db']} -> {v['as_name']} ({v['target']})",
                               details=result)
        elif job["kind"] in ADMIN_JOBS:
            # Réglages (planification, notifications, comptes) : rôle admin, configuration relue
            if not can(job["role"], "admin"):
                raise OdooGuardError("droits insuffisants (rôle admin requis)", "usage")
            from odooguard import config as config_mod
            from odooguard import schedule, settings
            fresh = config_mod.load(cfg.path)
            kind = job["kind"]
            if kind == "schedule":
                result = schedule.job_schedule(params)
            elif kind == "notify-save":
                result = settings.job_notify_save(fresh, params)
            elif kind == "notify-test":
                result = settings.job_notify_test(fresh, history, str(params.get("channel") or ""))
            elif kind == "telegram-discover":
                result = settings.job_telegram_discover(fresh, params)
            elif kind == "odooevents-save":
                result = settings.job_odoo_events_save(fresh, params)
            elif kind == "group-save":
                result = settings.job_group_save(fresh, params)
            elif kind == "group-delete":
                result = settings.job_group_delete(fresh, params)
            elif kind == "group-test":
                result = settings.job_group_test(fresh, history, params)
            elif kind == "externals-save":
                result = settings.job_externals_save(fresh, params)
            elif kind == "retention-save":
                result = settings.job_retention_save(fresh, params)
            elif kind == "thresholds-save":
                result = settings.job_thresholds_save(fresh, params)
            elif kind == "testvm-save":
                result = settings.job_testvm_save(fresh, params)
            elif kind == "testvm-test":
                result = settings.job_testvm_test(fresh, str(params.get("vm") or "") or None)
            elif kind == "restoretest-ignore":
                result = settings.job_restoretest_ignore(fresh, params)
            elif kind == "testvm-default":
                result = settings.job_testvm_default(fresh, params)
            elif kind == "testvm-delete":
                result = settings.job_testvm_delete(fresh, params)
            elif kind == "nas-enable":
                result = settings.job_nas_enable(fresh, params)
            elif kind == "databases-save":
                result = settings.job_databases_save(fresh, params)
            elif kind == "monitoring-save":
                result = settings.job_monitoring_save(fresh, params)
            elif kind == "certificate-save":
                result = settings.job_certificate_save(fresh, params)
            elif kind == "cloudflare-save":
                result = settings.job_cloudflare_save(fresh, params)
            elif kind == "user-save":
                result = settings.job_user_save(fresh, params, job["user"])
            else:
                result = settings.job_user_delete(fresh, params, job["user"])
            log.info("%s", result.get("message", ""))
            if kind not in ("notify-test", "telegram-discover", "testvm-test", "group-test"):  # tests : sans audit
                safe = {k: v for k, v in params.items() if not k.endswith("_token") and k != "confirm"}
                auditor.record(kind, str(params.get("timer") or params.get("name") or "notifications"),
                               "success", **safe)
        elif job["kind"] == "password-self":
            # Changement de son propre mot de passe (page « Mon profil ») : tout rôle, son compte seulement
            from odooguard import config as config_mod
            from odooguard import settings
            result = settings.job_password_self(config_mod.load(cfg.path), params, job["user"])
            log.info("%s", result["message"])
            auditor.record("password-self", job["user"], "success")
        elif job["kind"] in ("webcert-renew", "webcert-test", "webcert-token", "webcert-obtain"):
            # Certificat Let's Encrypt du tableau de bord OdooGuard lui-même
            if not can(job["role"], "admin"):
                raise OdooGuardError("droits insuffisants (rôle admin requis)", "usage")
            from odooguard import certcheck, settings
            from odooguard import config as config_mod
            fresh = config_mod.load(cfg.path)
            kind = job["kind"]
            if kind == "webcert-renew":
                result = certcheck.self_renew(fresh, history, force=bool(params.get("force")))
            elif kind == "webcert-test":
                result = certcheck.self_test(fresh, history)
            elif kind == "webcert-token":
                result = certcheck.self_token(fresh, history, settings.take_secret(fresh, params.get("token_token")))
            else:
                result = certcheck.self_obtain(fresh, history, str(params.get("domain") or ""),
                                               settings.take_secret(fresh, params.get("token_token")))
            log.info("%s", result.get("message"))
            try:
                from odooguard import monitor
                from odooguard import status as status_mod
                own = certcheck.self_cert(fresh, history=history)
                prev = monitor.read_previous(fresh) or {}
                if own and prev.get("monitor") is not None:
                    prev["monitor"]["certificate_self"] = own[1]
                    prev["components"] = [c for c in prev.get("components", []) if c.get("name") != own[0]["name"]]
                    prev["components"].append(own[0])
                    status_mod.record(fresh, history, prev)
            except Exception as exc:  # noqa: BLE001 - l'état est de toute façon relu dans 5 min
                log.warning("actualisation du certificat d'OdooGuard : %s", exc)
        elif job["kind"] in ("cert-renew", "cert-csr", "cert-install", "cert-test", "cert-dns-cloudflare"):
            # Certificat HTTPS d'Odoo : renouvellement, demande (CSR), certificat collé (page Surveillance)
            if not can(job["role"], "admin"):
                raise OdooGuardError("droits insuffisants (rôle admin requis)", "usage")
            from odooguard import certcheck
            from odooguard import config as config_mod
            from odooguard import settings
            fresh = config_mod.load(cfg.path)
            if job["kind"] == "cert-csr":
                res = certcheck.request_csr(fresh, history)
                auditor.record("cert-csr", fresh.source.host, "success", names=res.get("names"))
                res["ok"] = True
            elif job["kind"] == "cert-test":
                res = certcheck.test_renew(fresh, history)
                auditor.record("cert-test", fresh.source.host, "success" if res.get("ok") else "failure",
                               message=str(res.get("message"))[:300])
                res = {**res, "ok": True}  # l'essai a eu lieu : son verdict est affiché, pas une erreur du travail
            elif job["kind"] == "cert-dns-cloudflare":
                res = certcheck.dns_cloudflare(fresh, history, settings.take_secret(fresh, params.get("token_token")))
            elif job["kind"] == "cert-install":
                key = settings.take_secret(fresh, params.get("key_token")) if params.get("key_token") else ""
                cert, key = settings.validate_cert_paste(str(params.get("cert") or ""), key)
                res = certcheck.install_manual(fresh, history, cert, key)
            else:
                res = certcheck.renew(fresh, history, force=bool(params.get("force")),
                                      days=fresh.certificate.renew_days)
            if not res.get("ok"):
                raise OdooGuardError(f"renouvellement impossible : {res.get('message')}", "command")
            result = {**res, "message": res.get("message") or "fait"}
            log.info("%s", result["message"])
            try:
                from odooguard import monitor
                from odooguard import status as status_mod
                comp, data = certcheck.collect(fresh, history, renew=False)
                prev = monitor.read_previous(fresh) or {}
                if prev.get("monitor") is not None:
                    prev["monitor"]["certificate"] = data
                    prev["components"] = [c for c in prev.get("components", []) if c.get("name") != comp["name"]]
                    prev["components"].append(comp)
                    status_mod.record(fresh, history, prev)
            except Exception as exc:  # noqa: BLE001 - l'état est de toute façon relu dans 5 min
                log.warning("actualisation du certificat : %s", exc)
        elif job["kind"] == "backup-start":
            if not can(job["role"], "operateur"):
                raise OdooGuardError("droits insuffisants (rôle opérateur requis)", "usage")
            result = start_backup(str(params.get("what", "")))
            log.info("%s", result["message"])
            auditor.record("backup-start", result["unit"], "success")
        elif job["kind"] in ("nas-apply", "nas-test", "nas-remove"):
            from odooguard import config as config_mod
            from odooguard import nas
            needed = "operateur" if job["kind"] == "nas-test" else "admin"
            if not can(job["role"], needed):
                raise OdooGuardError(f"droits insuffisants (rôle {needed} requis)", "usage")
            fresh = config_mod.load(cfg.path)  # la configuration a pu changer depuis le démarrage
            nas_action = {"nas-apply": nas.job_apply,
                          "nas-test": lambda c, p: nas.job_test(c, p, history),
                          "nas-remove": nas.job_remove}[job["kind"]]
            run_id = history.start(f"nas:{params.get('name', '?')}", job["kind"])
            try:
                result = nas_action(fresh, params)
            except Exception as exc:
                history.finish(run_id, "failed", message=str(exc), category=getattr(exc, "category", "error"))
                raise
            history.finish(run_id, "success", message=result.get("message", ""), details=result)
            log.info("%s", result.get("message", ""))
            if job["kind"] != "nas-test":
                auditor.record(job["kind"], f"nas:{params.get('name')}", "success",
                               **{k: v for k, v in params.items() if k not in ("secret_token",)})
            try:
                nas.refresh_status(fresh, history)
            except Exception as exc:  # noqa: BLE001
                log.warning("actualisation de l'état : %s", exc)
        elif job["kind"] in RECOVERY_JOBS:
            if not can(job["role"], "admin"):
                raise OdooGuardError("droits insuffisants (rôle admin requis)", "usage")
            from odooguard import recovery
            kind = job["kind"]
            if kind == "recovery-scan":
                result = recovery.job_scan(history)
            elif kind in ("recovery-mount", "recovery-umount"):
                result = recovery.job_mount(history, params, mount=kind == "recovery-mount")
            elif kind == "recovery-analyse":
                result = recovery.job_analyse(cfg, history, params)
            else:
                result = recovery.job_start(cfg, history, params)
            log.info("%s", result["message"])
            auditor.record(kind, str(params.get("location") or params.get("name") or "disques"), "success",
                           **{k: v for k, v in params.items() if not k.endswith("_token")})
        elif job["kind"] == "task-stop":
            if not can(job["role"], "operateur"):
                raise OdooGuardError("droits insuffisants (rôle opérateur requis)", "usage")
            result = stop_task(history, int(params.get("pid") or 0), job["user"])
            log.info("%s", result["message"])
            auditor.record("task-stop", result.get("unit") or str(params.get("label") or params.get("pid")),
                           "success", pid=params.get("pid"))
        elif job["kind"] in ("testvm-copies", "testvm-drop"):
            if not can(job["role"], "operateur"):
                raise OdooGuardError("droits insuffisants (rôle opérateur requis)", "usage")
            from odooguard import testvm
            from odooguard import config as config_mod
            fresh = config_mod.load(cfg.path)
            vm = str(params.get("vm") or "") or None
            if job["kind"] == "testvm-copies":
                result = testvm.list_copies(fresh, history, vm)
            else:
                names = [str(n) for n in (params.get("names") or [])][:200]
                result = testvm.drop_copies(fresh, history, names, vm)
                auditor.record("testvm-drop", vm or fresh.restore_test.target, "success", bases=result["dropped"])
            log.info("%s", result["message"])
        elif job["kind"] == "testvm-neutralize":
            if not can(job["role"], "operateur"):
                raise OdooGuardError("droits insuffisants (rôle opérateur requis)", "usage")
            from odooguard import testvm
            from odooguard import config as config_mod
            fresh = config_mod.load(cfg.path)
            vm = str(params.get("vm") or "") or None
            result = testvm.neutralize_copy(fresh, history, str(params.get("db") or ""), vm)
            log.info("%s", result["message"])
            auditor.record("testvm-neutralize", f"{vm or fresh.restore_test.target}:{result['db']}", "success",
                           reversible=result["reversible"])
        elif job["kind"] == "db-drop-unused":
            if not can(job["role"], "admin"):
                raise OdooGuardError("droits insuffisants (rôle admin requis)", "usage")
            from odooguard import dbadmin
            from odooguard import config as config_mod
            fresh = config_mod.load(cfg.path)
            db = str(params.get("db") or "")
            with file_lock(fresh.lock_dir, "restore", wait=0, holder="suppression d'une base inutile"):
                result = dbadmin.drop_unused(fresh, db, str(params.get("confirm") or ""))
            log.info("%s", result["message"])
            auditor.record("db-drop-unused", f"{fresh.source.host}:{db}", "success",
                           bytes=result["bytes"], filestore=result["filestore"], backup=result["backup"])
        elif job["kind"] == "testvm-switchover":
            if not can(job["role"], "admin"):
                raise OdooGuardError("droits insuffisants (rôle admin requis)", "usage")
            from odooguard import testvm
            from odooguard import config as config_mod
            fresh = config_mod.load(cfg.path)
            db = str(params.get("db") or "")
            if params.get("confirm") != db:
                raise OdooGuardError("confirmation absente : saisir le nom exact de la base", "usage")
            with file_lock(fresh.lock_dir, "restore", wait=0, holder="bascule de la production"):
                run_id = history.start("switchover", "manuel")
                try:
                    result = testvm.switchover(
                        fresh, history, db, str(params.get("vm") or "") or None,
                        rename_to=str(params.get("rename_to") or ""), stop_source=bool(params.get("stop_source")),
                        base_url=str(params.get("base_url") or ""), legacy=bool(params.get("legacy")),
                        actor=job["user"])
                except Exception as exc:
                    history.finish(run_id, "failed", message=str(exc)[:500],
                                   category=getattr(exc, "category", "error"))
                    raise
                history.finish(run_id, "success", message=result["message"], details=result)
            for step in result["steps"]:
                log.info("- %s", step)
            auditor.record("testvm-switchover", f"{result['vm']}:{result['db']}", "success",
                           **{k: v for k, v in params.items() if k != "confirm"})
        elif job["kind"] == "testvm-prepare":
            if not can(job["role"], "admin"):
                raise OdooGuardError("droits insuffisants (rôle admin requis)", "usage")
            from odooguard import settings, testvm
            from odooguard import config as config_mod
            fresh = config_mod.load(cfg.path)
            # Mots de passe : fichiers temporaires à usage unique, lus puis effacés ici
            password = settings.take_secret(fresh, params.get("password_token"))
            root_password = settings.take_secret(fresh, params.get("root_password_token"))
            with file_lock(fresh.lock_dir, "restore", wait=0, holder="préparation de la VM de test"):
                run_id = history.start("testvm-prepare", "manuel")
                try:
                    vm = str(params.get("vm") or "") or None
                    if params.get("ssh_user"):
                        testvm.bootstrap(fresh, str(params["ssh_user"]), password, root_password, target_name=vm)
                    password = root_password = ""
                    result = testvm.prepare(fresh, auditor, fallback=bool(params.get("fallback")), target_name=vm)
                except Exception as exc:
                    history.finish(run_id, "failed", message=str(exc)[:500],
                                   category=getattr(exc, "category", "error"))
                    raise
                history.finish(run_id, "success", message=result["message"], details=result)
            log.info("%s", result["message"])
            auditor.record("testvm-prepare", str(params.get("vm") or fresh.restore_test.target), "success",
                           ssh_user=params.get("ssh_user") or "", fallback=bool(params.get("fallback")))
        elif job["kind"] == "restore-test":
            if not can(job["role"], "operateur"):
                raise OdooGuardError("droits insuffisants (rôle opérateur requis)", "usage")
            from odooguard.restoretest import RestoreTester
            with file_lock(cfg.lock_dir, "restore", wait=0):
                run_id = history.start("restore-test", "manuel")
                from odooguard import config as config_mod
                report = RestoreTester(config_mod.load(cfg.path), auditor, history).run(
                    databases=params.get("databases"), target=str(params.get("target") or "") or None)
                history.finish(run_id, "failed" if report["level"] == "critical" else "success",
                               category="restore-test" if report["level"] == "critical" else None,
                               message=f"test {report['level']}", details=report)
                result = report
        else:
            raise OdooGuardError(f"type de travail inconnu : {job['kind']}", "usage")
        log.info("travail terminé avec succès")
        history.job_update(job["id"], status="success", ended_at=time.time(),
                           result=json.dumps(result, ensure_ascii=False, default=str))
    except KeyboardInterrupt:
        who = (history.job_get(job["id"]) or {}).get("cancel_requested") or "arrêt du service"
        log.warning("travail arrêté (%s)", who)
        history.job_update(job["id"], status="cancelled", ended_at=time.time(), error=f"arrêté par {who}")
    except Exception as exc:  # noqa: BLE001
        log.error("échec : %s", exc)
        history.job_update(job["id"], status="failed", ended_at=time.time(), error=str(exc)[:4000])
    finally:
        os.environ.pop("ODOOGUARD_ACTOR", None)
        lg.setLevel(previous_level)
        lg.removeHandler(handler)
        handler.close()


def _child_main(cfg: Config, history: History, job: dict) -> None:
    """Processus d'un travail : groupe de processus à lui (arrêt de tout ce qu'il lance)."""
    os.setsid()

    def on_term(_signum, _frame):
        raise JobCancelled()
    signal.signal(signal.SIGTERM, on_term)
    signal.signal(signal.SIGINT, on_term)
    try:
        run_job(cfg, history, job)
    finally:
        os._exit(0)


def worker(cfg: Config, history: History, interval: float = 3.0, once: bool = False) -> None:
    """Exécute les travaux. Chaque travail tourne dans un processus enfant : le service reste
    disponible pour traiter un arrêt (travail « task-stop » ou demande d'arrêt du travail)."""
    _state_dir[0] = cfg.state_dir
    n = history.jobs_fail_stale()
    if n:
        log.warning("%d travail(aux) interrompu(s) marqué(s) en échec", n)
    if once:  # tests, exécution directe : dans ce processus
        while True:
            job = history.job_claim()
            if not job:
                return
            run_job(cfg, history, job)
    child = None  # {"pid", "job", "term_at"}
    while True:
        if child:
            done, status = os.waitpid(child["pid"], os.WNOHANG)
            if done:
                row = history.job_get(child["job"]) or {}
                if row.get("status") == "running":  # tué sans avoir pu conclure
                    who = row.get("cancel_requested")
                    history.job_update(child["job"], status="cancelled" if who else "failed", ended_at=time.time(),
                                       error=f"arrêté par {who}" if who else "processus du travail terminé brutalement")
                child = None
                continue
            row = history.job_get(child["job"]) or {}
            if row.get("cancel_requested") and not child["term_at"]:
                log.info("arrêt du travail n°%s demandé par %s", child["job"], row["cancel_requested"])
                _kill_group(child["pid"], signal.SIGTERM)
                child["term_at"] = time.monotonic()
            elif child["term_at"] and time.monotonic() - child["term_at"] > 30:
                _kill_group(child["pid"], signal.SIGKILL)
            ctrl = history.job_claim(kinds=CONTROL_JOBS)
            if ctrl:
                run_job(cfg, history, ctrl)
                continue
            time.sleep(1)
            continue
        job = history.job_claim()
        if not job:
            time.sleep(interval)
            continue
        if job["kind"] in CONTROL_JOBS:
            run_job(cfg, history, job)
            continue
        pid = os.fork()
        if pid == 0:
            _child_main(cfg, history, job)
        history.job_update(job["id"], pid=pid)
        child = {"pid": pid, "job": job["id"], "term_at": 0.0}


def _kill_group(pid: int, sig: int) -> None:
    try:
        os.killpg(pid, sig)
    except ProcessLookupError:
        pass
    except PermissionError:
        try:
            os.kill(pid, sig)
        except ProcessLookupError:
            pass
