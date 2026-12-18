"""Surveillance au-delà des sauvegardes : espace disque, services, sécurité d'Odoo.

Appelé toutes les 5 minutes par ``odooguard status --record --check`` (même
passage que l'état des sauvegardes), donc mêmes alertes sans rafale (``Alerter``).

* **Stockage** : OdooGuard (système, dépôts, zone de restauration), chaque NAS monté,
  serveur Odoo (système, PostgreSQL, filestore, journaux) via l'agent.
  Seuils en pourcentage d'occupation : [monitoring] disk_warn_pct / disk_crit_pct.
* **Services** : services OdooGuard importants (local, systemctl) et, sur le serveur
  Odoo, Odoo, PostgreSQL, serveur web, cron et ssh (liste établie par l'agent).
* **Certificat HTTPS d'Odoo** : expiration, nom, redirection du port 8069,
  renouvellement automatique (module ``certcheck``).
* **Sécurité Odoo** : connexions réussies et échouées lues dans le journal d'Odoo
  (lignes « Login failed / Login successful », niveau de journal info), et comptes
  créés, supprimés, archivés ou réactivés (comparaison avec le relevé précédent).

L'agent ne fait que LIRE (verbe « monitor ») ; la position de lecture du journal
est conservée côté OdooGuard (table kv), pas sur le serveur Odoo.
"""

from __future__ import annotations

import json
import logging
import os
import subprocess
import time

from odooguard.config import Config
from odooguard.history import History
from odooguard.util import OdooGuardError

log = logging.getLogger("odooguard")

GROUP = "monitor"  # composants affichés dans les encarts dédiés, pas dans le tableau des sauvegardes
ODOO_HOST = "odoo"
LOCAL_HOST = "odooguard"
HOST_FR = {ODOO_HOST: "Serveur Odoo", LOCAL_HOST: "OdooGuard", "nas": "NAS"}
ACCOUNT_FR = {"user_created": "compte créé", "user_deleted": "compte supprimé",
              "user_archived": "compte archivé (désactivé)", "user_reactivated": "compte réactivé",
              "user_renamed": "identifiant modifié"}


def _comp(name: str, level: str, label: str, message: str, **kw) -> dict:
    return {"name": name, "level": level, "label": label, "message": message, "group": GROUP, **kw}


def disk_level(cfg: Config, pct: float) -> str:
    m = cfg.monitoring
    return "critical" if pct >= m.disk_crit_pct else ("warning" if pct >= m.disk_warn_pct else "ok")


def disk_entry(cfg: Config, host: str, label: str, mount: str, total: int, free: int,
               used: int | None = None, **extra) -> dict:
    used = total - free if used is None else used
    pct = round(100.0 * used / total, 1) if total else 0.0
    return {"host": host, "label": label, "mount": mount, "total": total, "free": free,
            "used": used, "pct": pct, "level": disk_level(cfg, pct), **extra}


# ------------------------------------------------------------------ OdooGuard (local)
def local_disks(cfg: Config) -> list[dict]:
    out, seen = [], set()
    for label, path in (("système", "/"), ("dépôts de sauvegarde", cfg.repo_path),
                        ("zone de restauration", cfg.staging_dir), ("état", cfg.state_dir)):
        try:
            dev = os.stat(path).st_dev
            st = os.statvfs(path)
        except OSError:
            continue
        if dev in seen:
            continue
        seen.add(dev)
        mnt = os.path.realpath(path)
        while not os.path.ismount(mnt):
            mnt = os.path.dirname(mnt)
        out.append(disk_entry(cfg, LOCAL_HOST, label, mnt, st.f_blocks * st.f_frsize,
                              st.f_bavail * st.f_frsize,
                              (st.f_blocks - st.f_bfree) * st.f_frsize))
    return out


def nas_disks(cfg: Config, history: History) -> list[dict]:
    out = []
    for dest in cfg.destinations.values():
        if not dest.enabled:
            continue
        if dest.mountpoint and not os.path.ismount(dest.mountpoint):
            continue  # NAS absent : déjà signalé par le composant nas:<nom>
        try:
            st = os.statvfs(dest.path)
        except OSError:
            continue
        last = history.last(f"copy:{dest.name}", status="success")
        out.append(disk_entry(cfg, "nas", dest.name, dest.share or dest.path,
                              st.f_blocks * st.f_frsize, st.f_bavail * st.f_frsize,
                              (st.f_blocks - st.f_bfree) * st.f_frsize,
                              odooguard_bytes=last.get("size_bytes") if last else None))
    return out


def unit_state(unit: str) -> dict:
    try:
        r = subprocess.run(["systemctl", "show", unit, "-p",
                            "Id,LoadState,ActiveState,SubState,ActiveEnterTimestamp,NRestarts,Description"],
                           capture_output=True, text=True, timeout=20)
        s = dict(line.split("=", 1) for line in r.stdout.splitlines() if "=" in line)
    except (OSError, subprocess.TimeoutExpired) as exc:
        s = {"ActiveState": "unknown", "Description": str(exc)}
    return {"unit": unit, "description": s.get("Description", ""), "load": s.get("LoadState"),
            "active": s.get("ActiveState"), "sub": s.get("SubState"),
            "since": s.get("ActiveEnterTimestamp", ""), "restarts": s.get("NRestarts")}


def drop_unwatched(services: list[dict]) -> list[dict]:
    """apache2 n'est pas surveillé (Odoo est servi par nginx) : écarté même si un agent
    ancien le remonte. Pour le surveiller quand même : MONITOR_SERVICES dans l'agent."""
    return [s for s in services if s.get("unit") != "apache2.service"]


def service_level(svc: dict) -> str:
    if svc.get("active") in ("active", "reloading"):
        return "ok"
    if svc.get("active") == "activating":
        return "warning"
    return "critical"


# ------------------------------------------------------------------ sécurité Odoo
def process_auth(cfg: Config, history: History, auth: dict) -> int:
    events = [{"ts": e["ts"], "kind": "login_ok" if e.get("ok") else "login_failed",
               "db": e.get("db"), "login": e.get("login"), "ip": e.get("ip")}
              for e in auth.get("events") or []]
    n = history.security_add(events)
    history.kv_put("odoo_auth_cursor", auth.get("cursor") or "-")
    history.kv_put("odoo_auth_source", auth.get("source") or "")
    return n


def diff_users(db: str, before: dict | None, users: list[dict], now: float) -> list[dict]:
    """Événements de comptes entre deux relevés (aucun au tout premier relevé)."""
    if before is None:
        return []
    cur = {str(u["id"]): u for u in users}
    events = []
    for uid, u in cur.items():
        old = before.get(uid)
        if old is None:
            events.append({"ts": u.get("created") or now, "kind": "user_created", "db": db,
                           "login": u.get("login"), "actor": u.get("created_by"),
                           "detail": f"{u.get('name') or ''}{' (portail)' if u.get('share') else ''}"})
            continue
        if old.get("active") and not u.get("active"):
            events.append({"ts": u.get("written") or now, "kind": "user_archived", "db": db,
                           "login": u.get("login"), "actor": u.get("written_by"), "detail": u.get("name")})
        elif not old.get("active") and u.get("active"):
            events.append({"ts": u.get("written") or now, "kind": "user_reactivated", "db": db,
                           "login": u.get("login"), "actor": u.get("written_by"), "detail": u.get("name")})
        if old.get("login") != u.get("login"):
            events.append({"ts": u.get("written") or now, "kind": "user_renamed", "db": db,
                           "login": u.get("login"), "actor": u.get("written_by"),
                           "detail": f"ancien identifiant : {old.get('login')}"})
    for uid, old in before.items():
        if uid not in cur:
            events.append({"ts": now, "kind": "user_deleted", "db": db, "login": old.get("login"),
                           "detail": f"{old.get('name') or ''} (constaté au relevé)"})
    return events


def process_users(cfg: Config, history: History, users_by_db: dict, now: float) -> list[dict]:
    all_events = []
    for db, users in (users_by_db or {}).items():
        if users is None:
            continue  # base absente
        key = f"odoo_users:{db}"
        before = history.kv_get(key)
        events = diff_users(db, before, users, now)
        history.kv_put(key, {str(u["id"]): {k: u.get(k) for k in (
            "login", "name", "active", "share", "created", "created_by", "written", "written_by",
            "last_login")} for u in users})
        all_events += events
    history.security_add(all_events)
    return all_events


def notify_accounts(cfg: Config, history: History, events: list[dict]) -> None:
    if not events or not cfg.monitoring.notify_accounts:
        return
    from odooguard import notify
    lines = [f"- {ACCOUNT_FR.get(e['kind'], e['kind'])} : {e.get('login')} (base {e.get('db')}"
             + (f", par {e['actor']}" if e.get("actor") else "") + ")"
             + (f" - {e['detail']}" if e.get("detail") else "") for e in events]
    notify.dispatch(cfg, "warning", f"comptes Odoo : {len(events)} changement(s)",
                    "\n".join(lines) + "\n\nDétail : tableau de bord, page « Sécurité Odoo ».",
                    key="odoo-accounts", history=history, category="comptes")


def security_component(cfg: Config, history: History, now: float) -> dict:
    m = cfg.monitoring
    since = now - m.failed_logins_window * 60
    n = history.security_count(since, "login_failed")
    level = "ok"
    if n >= m.failed_logins_warn * 3:
        level = "critical"
    elif n >= m.failed_logins_warn:
        level = "warning"
    msg = f"{n} connexion(s) Odoo échouée(s) en {m.failed_logins_window} min"
    if level != "ok":
        top = history.security_top_ips(since, limit=3)
        msg += " (seuil " + str(m.failed_logins_warn) + ") : " + ", ".join(
            f"{t['ip']} ×{t['n']}" for t in top) + " - tentative d'intrusion possible"
    return _comp("securite:odoo", level, "Connexions Odoo échouées", msg, failed_window=n)


LOGINS_PREFIX = "connexions:ip:"
MAX_IP_ALERTS = 20


def _who(logins: dict, n: int = 4) -> str:
    top = sorted(logins.items(), key=lambda x: -x[1])
    text = ", ".join(f"{k} ×{v}" for k, v in top[:n])
    return text + (f" et {len(top) - n} autre(s)" if len(top) > n else "")


def logins_components(cfg: Config, history: History, now: float) -> list[dict]:
    """Connexions échouées sur 24 h, une alerte PAR ADRESSE IP au-delà du seuil (Odoo et
    tableau de bord OdooGuard réunis) : la notification ne cite que l'adresse en cause.
    Catégorie « connexions », distincte de l'alerte « intrusion » sur 15 min."""
    m = cfg.monitoring
    day = now - 86400
    odoo = {e["ip"]: e for e in history.security_failures_by_ip(day)} if m.security else {}
    web = {e["ip"]: e for e in history.web_login_failures(day)}
    totals = {ip: (odoo.get(ip, {}).get("n", 0), web.get(ip, {}).get("n", 0)) for ip in set(odoo) | set(web)}
    over = sorted((ip for ip, (a, b) in totals.items() if a + b >= m.failed_logins_day),
                  key=lambda ip: -sum(totals[ip]))[:MAX_IP_ALERTS]
    # Adresses déjà en alerte et repassées sous le seuil : composant « ok » (alerte résolue)
    active = [al["key"][len(LOGINS_PREFIX):] for al in history.alerts_active()
              if al["key"].startswith(LOGINS_PREFIX)]
    comps = []
    for ip in over + [ip for ip in active if ip not in over]:
        n_odoo, n_web = totals.get(ip, (0, 0))
        total = n_odoo + n_web
        level = "warning" if ip in over else "ok"
        msg = f"{ip} : {total} connexion(s) échouée(s) en 24 h"
        src = [f"Odoo {n_odoo}" if n_odoo else "", f"OdooGuard {n_web}" if n_web else ""]
        msg += f" ({', '.join(x for x in src if x) or 'aucune'} ; seuil {m.failed_logins_day} par adresse)"
        if level != "ok":
            logins = {**odoo.get(ip, {}).get("logins", {})}
            for k, v in web.get(ip, {}).get("logins", {}).items():
                logins[f"{k} (OdooGuard)"] = v
            last = max(odoo.get(ip, {}).get("last", 0), web.get(ip, {}).get("last", 0))
            msg += f" - comptes visés : {_who(logins)}"
            if last:
                msg += f" ; dernier échec à {time.strftime('%H:%M', time.localtime(last))}"
            msg += ". Détail : pages « Sécurité Odoo » et « Audit »."
        comps.append(_comp(LOGINS_PREFIX + ip, level, f"Connexions échouées depuis {ip} (24 h)", msg,
                           failed_odoo=n_odoo, failed_web=n_web, ip=ip))
    # Ancienne alerte globale (toutes adresses confondues) : close une fois
    old = history.alert_get("connexions:24h")
    if old and old["resolved_at"] is None:
        comps.append(_comp("connexions:24h", "ok", "Connexions échouées (24 h)",
                           "remplacée par une alerte par adresse IP"))
    return comps


# ------------------------------------------------------------------ point d'entrée
def presence_summary(history: History, presence: dict, now: float) -> dict:
    """Utilisateurs Odoo connectés (relevé de l'agent, par base) : totaux, liste, pic du jour."""
    bases = {db: p for db, p in (presence or {}).items() if isinstance(p, dict)}
    if not bases:
        return {}
    online = sum(int(p.get("online") or 0) for p in bases.values())
    away = sum(int(p.get("away") or 0) for p in bases.values())
    users = [{**u, "db": db} for db, p in bases.items() for u in (p.get("users") or [])][:60]
    day = time.strftime("%Y-%m-%d", time.localtime(now))
    peak = history.kv_get("odoo_presence_peak") or {}
    if peak.get("day") != day or online + away > int(peak.get("n") or 0):  # nouveau jour ou nouveau pic
        peak = {"day": day, "n": online + away, "at": now}
        history.kv_put("odoo_presence_peak", peak)
    sources = {p.get("source") or "bus" for p in bases.values()}
    probe = {db: ("files-missing" if p.get("files") == "absent" and p["probe"] != "absent" else p["probe"])
             for db, p in bases.items() if p.get("probe")}
    return {"online": online, "away": away, "connected": online + away, "users": users,
            "source": sources.pop() if len(sources) == 1 else "mixte", "probe": probe,
            "logins_24h": sum(int(p.get("logins_24h") or 0) for p in bases.values()),
            "databases": sorted(bases), "peak": peak.get("n", 0), "peak_at": peak.get("at"),
            "measured_at": now}


PRESENCE_KV = "odoo_presence_live"  # dernier relevé léger (minuteur odooguard-presence, toutes les 30 s)


PROBE_MODULE = "odooguard_presence"
PROBE_STATES = {
    "installed": ("ok", "installé et actif dans Odoo"),
    "uninstalled": ("warning", "présent sur le serveur mais pas installé dans Odoo : Applications, "
                               "« OdooGuard - présence des utilisateurs », Activer"),
    "absent": ("warning", "absent de la liste des applications d'Odoo : copier le dossier "
                          "odoo/odooguard_presence dans un dossier de modules d'Odoo puis mettre à jour "
                          "la liste des applications"),
}


def probe_components(presence: dict) -> list[dict]:
    """Un composant par base : le module de la sonde est-il installé dans Odoo ?"""
    comps = []
    for db, p in sorted((presence or {}).items()):
        if not isinstance(p, dict) or not p.get("probe"):
            continue  # base injoignable ou agent trop ancien : rien à dire
        state = str(p["probe"])
        level, text = PROBE_STATES.get(state, ("warning", f"installation ou désinstallation inachevée "
                                                          f"(état Odoo « {state} »)"))
        if p.get("files") == "absent" and state != "absent":
            level, text = "critical", ("fichiers supprimés du serveur Odoo (dossier introuvable dans "
                                       "addons_path) alors que le module est connu d'Odoo : les remettre "
                                       "en place depuis le dépôt d'OdooGuard")
        comps.append(_comp(f"surveillance:sonde:{db}", level, f"Sonde de présence Odoo ({db})",
                           f"module {PROBE_MODULE} {text}"))
    return comps


def refresh_presence(cfg: Config, history: History) -> dict:
    """Relevé léger des seuls utilisateurs connectés (verbe « presence » de l'agent)."""
    from odooguard.remote import Agent
    now = time.time()
    remote = Agent(cfg.source).call_json("presence", *cfg.databases, timeout=20)
    if not remote.get("version"):
        raise OdooGuardError("réponse vide de l'agent", "command")
    summary = presence_summary(history, remote.get("presence") or {}, now)
    history.kv_put(PRESENCE_KV, summary)
    return summary


def live_presence(history: History, pres: dict | None) -> dict | None:
    """Le plus récent du relevé toutes les 30 s et de celui du contrôle d'état (5 min)."""
    live = history.kv_get(PRESENCE_KV) or {}
    if live and float(live.get("measured_at") or 0) > float((pres or {}).get("measured_at") or 0):
        return live
    return pres


def collect(cfg: Config, history: History, *, query_source: bool = True,
            previous: dict | None = None) -> tuple[list[dict], dict]:
    """Retourne (composants pour l'alerte, données pour le tableau de bord)."""
    now = time.time()
    if not query_source and previous and previous.get("monitor"):
        # Rafraîchissement local (après une action sur un NAS...) : on garde le dernier relevé
        comps = [c for c in previous.get("components", []) if c.get("group") == GROUP]
        return comps, previous["monitor"]
    comps: list[dict] = []
    data: dict = {"collected_at": now, "storage": [], "services": [], "failed_units": {},
                  "security": {}, "remote_error": None,
                  "thresholds": {"warn": f"{cfg.monitoring.disk_warn_pct:g}",
                                 "crit": f"{cfg.monitoring.disk_crit_pct:g}"}}

    data["storage"] += local_disks(cfg)
    data["storage"] += nas_disks(cfg, history)
    for svc in cfg.monitoring.services_local:
        s = unit_state(svc)
        s.update(host=LOCAL_HOST, level=service_level(s))
        data["services"].append(s)

    remote = None
    if query_source:
        from odooguard.remote import Agent
        cursor = history.kv_get("odoo_auth_cursor", "-") or "-"
        dbs = cfg.databases  # comptes (sécurité) et utilisateurs connectés
        try:
            remote = Agent(cfg.source).call_json("monitor", cursor, *dbs, timeout=180)
            if not remote.get("version"):
                raise OdooGuardError("réponse vide", "command")
        except Exception as exc:  # noqa: BLE001 - la surveillance ne doit jamais bloquer l'état
            text = str(exc)
            if "verbe inconnu" in text:
                text = "agent du serveur Odoo trop ancien : le mettre à jour (verbe « monitor »)"
            data["remote_error"] = text[:400]
            comps.append(_comp("surveillance:odoo", "warning", "Surveillance du serveur Odoo",
                               f"relevé impossible : {text[:300]}"))
    if remote:
        comps.append(_comp("surveillance:odoo", "ok", "Surveillance du serveur Odoo", "relevé effectué"))
        for d in remote.get("disks", []):
            data["storage"].append(disk_entry(cfg, ODOO_HOST, d.get("label", ""), d["mount"],
                                              d["total"], d["free"], d.get("used")))
        remote_svcs = drop_unwatched(remote.get("services", []))
        for s in remote_svcs:
            s.update(host=ODOO_HOST, level=service_level(s))
            data["services"].append(s)
        data["failed_units"][ODOO_HOST] = remote.get("failed_units", [])
        data["db_sizes"] = remote.get("db_sizes") or {}
        try:
            data["presence"] = presence_summary(history, remote.get("presence") or {}, now)
            comps += probe_components(remote.get("presence") or {})
        except Exception as exc:  # noqa: BLE001 - ne jamais bloquer l'état
            log.warning("utilisateurs connectés : %s", exc)
        if cfg.monitoring.security:
            try:
                process_auth(cfg, history, remote.get("auth") or {})
                acc = process_users(cfg, history, remote.get("users") or {}, now)
                notify_accounts(cfg, history, acc)
            except Exception as exc:  # noqa: BLE001
                log.warning("sécurité Odoo : %s", exc)
        history.security_purge(now - cfg.monitoring.keep_days * 86400)
        if cfg.odoo_events.enabled:
            from odooguard import odooevents
            try:
                act = odooevents.collect(cfg, history, now)
                data["activity"] = act
                level = "warning" if act["errors"] else "ok"
                comps.append(_comp("surveillance:activite", level, "Activité Odoo (modules, paie, factures...)",
                                   (f"{act['events']} événement(s)" if not act["errors"] else
                                    "relevé partiel : " + " ; ".join(act["errors"])[:280])))
            except Exception as exc:  # noqa: BLE001 - ne jamais bloquer l'état
                data["activity"] = {"error": str(exc)[:400]}
                comps.append(_comp("surveillance:activite", "warning", "Activité Odoo (modules, paie, factures...)",
                                   f"relevé impossible : {str(exc)[:300]}"))
    elif previous and previous.get("monitor"):
        # Serveur Odoo injoignable : on garde son dernier relevé (marqué comme ancien)
        old = previous["monitor"]
        for d in old.get("storage", []):
            if d.get("host") == ODOO_HOST:
                data["storage"].append({**d, "stale": True})
        for s in old.get("services", []):
            if s.get("host") == ODOO_HOST:
                data["services"].append({**s, "stale": True})
        data["db_sizes"] = old.get("db_sizes") or {}
        if old.get("presence"):
            data["presence"] = {**old["presence"], "stale": True}

    for d in data["storage"]:
        if d.get("stale"):
            continue
        name = f"stockage:{d['host']}:{d['label'] if d['host'] == 'nas' else d['mount']}"
        host = HOST_FR.get(d["host"], d["host"])
        comps.append(_comp(name, d["level"], f"Espace disque {host} - {d['label']} ({d['mount']})",
                           f"{d['pct']:.0f} % occupé, {d['free'] / 1024 ** 3:.0f} Gio libres "
                           f"(seuils {cfg.monitoring.disk_warn_pct:g} % / {cfg.monitoring.disk_crit_pct:g} %)"))
    for s in data["services"]:
        if s.get("stale"):
            continue
        host = HOST_FR.get(s["host"], s["host"])
        state = s.get("active") or "inconnu"
        msg = f"{state} ({s.get('sub') or '-'})"
        if s.get("load") == "not-found":
            msg = "service introuvable sur ce serveur (nom à vérifier dans les réglages)"
        comps.append(_comp(f"service:{s['host']}:{s['unit']}", s["level"],
                           f"Service {s['unit']} ({host})", msg))
    if cfg.certificate.enabled:
        from odooguard import certcheck
        try:
            comp, data["certificate"] = certcheck.collect(cfg, history, now)
            comps.append(comp)
        except Exception as exc:  # noqa: BLE001 - ne jamais bloquer l'état
            log.warning("certificat : %s", exc)
            comps.append(_comp(certcheck.COMPONENT, "warning", certcheck.LABEL, f"contrôle impossible : {exc}"[:300]))
    from odooguard import certcheck as _cc
    try:
        own = _cc.self_cert(cfg, now, history, auto_test=True)
    except Exception as exc:  # noqa: BLE001 - ne jamais bloquer l'état
        own = (_comp(_cc.SELF_COMPONENT, "warning", _cc.SELF_LABEL, f"contrôle impossible : {exc}"[:300]), {})
    if own:
        comps.append(own[0])
        data["certificate_self"] = own[1]
    if cfg.monitoring.failed_logins_day > 0:
        comps += logins_components(cfg, history, now)
    if cfg.monitoring.security:
        comps.append(security_component(cfg, history, now))
        day = now - 86400
        data["security"] = {"failed_24h": history.security_count(day, "login_failed"),
                            "ok_24h": history.security_count(day, "login_ok"),
                            "source": history.kv_get("odoo_auth_source", "")}
    return comps, data


def read_previous(cfg: Config) -> dict | None:
    try:
        with open(cfg.status_file, encoding="utf-8") as fh:
            return json.load(fh)
    except (OSError, ValueError):
        return None
