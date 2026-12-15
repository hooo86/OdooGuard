"""Application web OdooGuard (phase 2 : consultation ; phase 3 : assistant de restauration).

Lancement (service ``odooguard-web``) :
    odooguard web          # uvicorn en HTTPS sur [web] listen:port

Le tableau de bord LIT l'état calculé toutes les 5 min par ``odooguard status
--record`` (status.json) et l'historique SQLite : il ne lance aucune
opération et peut s'arrêter sans affecter les sauvegardes (systemd timers).
"""

from __future__ import annotations

import datetime as dt
import glob
import json
import logging
import os
import re
import time
from pathlib import Path

from fastapi import FastAPI, Form, Request
from fastapi.responses import FileResponse, HTMLResponse, JSONResponse, RedirectResponse, Response
from fastapi.staticfiles import StaticFiles
from fastapi.templating import Jinja2Templates
from markupsafe import Markup

from odooguard import __version__, external, jobs
from odooguard.config import Config
from odooguard.history import History
from odooguard.util import OdooGuardError, fmt_age, fmt_size, fmt_time
from odooguard.web import auth
from odooguard.web.charts import line_chart

log = logging.getLogger("odooguard.web")
HERE = Path(__file__).parent
# Documentation (dépôt copié dans /opt/odooguard) : fragments HTML de docs/html, générés
# par docs/generer-docs.sh
DOCS_DIR = HERE.parent.parent / "docs"
DOCS = {
    "guide-utilisation": ("Guide du tableau de bord", "Menus, rôles, alertes, VM de test (neutralisation, bascule), "
                          "activité Odoo, notifications et groupes, rétention OdooGuard / NAS."),
    "restauration": ("Procédure de restauration", "Avec et sans OdooGuard : base, instance, fichiers, sinistre, "
                     "historique du NAS. À imprimer."),
    "architecture": ("Architecture", "Flux, modèle pull, planification, rétention, garanties, objectifs de reprise."),
    "installation-phase1": ("Installation — phase 1", "Sauvegardes : server01, OdooGuard, NAS, PostgreSQL."),
    "installation-phase2": ("Installation — phase 2", "Tableau de bord, alertes, Zabbix, Veeam, copie G:\\."),
    "installation-phase3": ("Installation — phase 3", "VM de test, test hebdomadaire, assistant, réglages, "
                            "surveillance, activité Odoo, bascule."),
    "installation-phase3bis": ("Installation — copie hors ligne", "Copie vers G:\\, rotation des disques."),
    "tests-et-recette": ("Tests et recette", "Tests automatisés et critères d'acceptation."),
    "retour-arriere-phase1": ("Retour arrière", "Revenir à l'ancienne sauvegarde."),
}
STALE_AFTER = 15 * 60
PAGE_SIZES = (25, 50, 100, 200)
PERIODS = {"24h": ("Dernières 24 h", 86400), "7j": ("7 derniers jours", 7 * 86400),
           "30j": ("30 derniers jours", 30 * 86400), "90j": ("90 derniers jours", 90 * 86400)}
LEVEL_FR = {"ok": "OK", "info": "Information", "warning": "Avertissement", "critical": "Critique",
            "unknown": "Inconnu"}
LEVEL_ICON = {"ok": "✓", "info": "i", "warning": "!", "critical": "✕", "unknown": "?"}
COMPONENT_FR = {
    "wal": "Flux WAL (base, temps réel)", "db": "Base PostgreSQL (pgBackRest)",
    "files": "Filestore / modules / config (restic)", "alerting": "Chaîne d'alerte",
    "disk:repo": "Disque des dépôts", "disk:staging": "Zone de restauration",
    "restore-test": "Test de restauration hebdomadaire",
    "self-backup": "Sauvegarde d'OdooGuard (configuration, historique)",
}


def _build() -> str:
    """« (3f96276 du 2026-11-26 09:10) » : commit installé, écrit par les scripts d'installation."""
    try:
        text = (HERE.parent.parent / "BUILD").read_text(encoding="utf-8").strip()
    except OSError:
        return ""
    return f" ({text[:60]})" if text else ""


def component_label(c: dict) -> str:
    n = c["name"]
    if c.get("label"):
        return c["label"]
    if n in COMPONENT_FR:
        return COMPONENT_FR[n]
    if n.startswith("copy:"):
        return f"Copie vers {n[5:]}"
    if n.startswith("nas:"):
        return f"Accès {n[4:]}"
    if n.startswith("debit:"):
        return f"Débit vers {n[6:]}"
    return n


ACCOUNT_KINDS = {"user_created": "Compte créé", "user_deleted": "Compte supprimé",
                 "user_archived": "Compte archivé", "user_reactivated": "Compte réactivé",
                 "user_renamed": "Identifiant modifié"}


def create_app(cfg: Config, history: History | None = None) -> FastAPI:
    history = history or History(cfg.history_db)
    secret = auth.load_secret(cfg.web.secret_file)
    throttle = auth.Throttle()
    app = FastAPI(title="OdooGuard", docs_url=None, redoc_url=None, openapi_url=None)
    templates = Jinja2Templates(directory=str(HERE / "templates"))
    templates.env.globals.update(fmt_age=fmt_age, fmt_size=fmt_size, fmt_time=fmt_time,
                                 LEVEL_FR=LEVEL_FR, LEVEL_ICON=LEVEL_ICON, site=cfg.site,
                                 version=__version__ + _build(), label=component_label)
    templates.env.filters["fromjson"] = json.loads

    def icon(name: str) -> Markup:
        """Icône du jeu servi localement (/static/icons.svg) ; nom = littéral des gabarits."""
        safe = "".join(c for c in name if c.isalnum() or c == "_")
        return Markup(f'<svg class="icon" aria-hidden="true"><use href="/static/icons.svg#i-{safe}"></use></svg>')
    templates.env.globals["icon"] = icon
    app.mount("/static", StaticFiles(directory=str(HERE / "static")), name="static")

    # ------------------------------------------------------------ outils
    def current_user(request: Request) -> str | None:
        user = auth.read_session(secret, request.cookies.get(auth.COOKIE))
        if user and user in auth.read_users(cfg.web.users_file):
            return user
        return None

    def role_of(user: str | None) -> str:
        return auth.read_accounts(cfg.web.users_file).get(user or "", {}).get("role", "lecteur")

    def client_ip(request: Request) -> str:
        return request.client.host if request.client else "?"

    def load_status() -> dict:
        try:
            with open(cfg.status_file, encoding="utf-8") as fh:
                st = json.load(fh)
        except (OSError, ValueError):
            return {"overall": "unknown", "components": [], "rpo": {}, "generated_at": None,
                    "stale": True}
        st["stale"] = time.time() - (st.get("generated_at") or 0) > STALE_AFTER
        if st["stale"]:
            st["overall"] = "unknown"
        else:
            from odooguard.status import apply_acks
            apply_acks(st, history)  # acquittement pris en compte tout de suite
        return st

    # ---- centre de notifications (tiroir à droite, ouvert par la cloche), par utilisateur :
    # « vu » = date du dernier « Tout marquer comme lu » ; non lues = notifications postérieures.
    def notif_seen(user: str) -> float:
        return float((history.kv_get(f"notif_center:{user}") or {}).get("seen") or 0)

    def notif_unread(user: str | None) -> int:
        if not user:
            return 0
        return history.notifications_since(notif_seen(user), limit=1)[1]

    def monitoring_fresh() -> bool:
        """Surveillance active = état régénéré récemment (pied de la barre latérale)."""
        try:
            return time.time() - os.path.getmtime(cfg.status_file) <= STALE_AFTER
        except OSError:
            return False

    def page(request: Request, name: str, **ctx) -> HTMLResponse:
        user = ctx.pop("user", None)
        status = ctx.pop("status_code", 200)
        session = request.cookies.get(auth.COOKIE) or ""
        return templates.TemplateResponse(
            request, name, status_code=status, context={"user": user, "role": role_of(user), "now_ts": time.time(),
                                                         "alerts_count": len(history.alerts_active()) if user else 0,
                                                         "notif_unread": notif_unread(user),
                                                         "monitoring_fresh": monitoring_fresh() if user else False,
                                                         "switchover": history.kv_get("switchover") if user else None,
                            "csrf": auth.csrf_token(secret, session) if session else "", **ctx})

    def per_page(request: Request, key: str, param: str, default: int) -> int:
        """Nombre de lignes par page : choisi dans l'URL (et mémorisé un an dans un cookie
        propre à la liste), sinon le dernier choix mémorisé, sinon la valeur par défaut."""
        raw = request.query_params.get(param, "")
        if raw.isdigit() and int(raw) in PAGE_SIZES:
            request.state.per_page = {**getattr(request.state, "per_page", {}), key: int(raw)}
            return int(raw)
        saved = request.cookies.get(f"pp_{key}", "")
        return int(saved) if saved.isdigit() and int(saved) in PAGE_SIZES else default

    @app.middleware("http")
    async def security_headers(request: Request, call_next):
        resp: Response = await call_next(request)
        for key, val in (getattr(request.state, "per_page", None) or {}).items():
            resp.set_cookie(f"pp_{key}", str(val), max_age=365 * 86400, httponly=True, secure=True,
                            samesite="strict")
        resp.headers["Content-Security-Policy"] = (
            "default-src 'self'; img-src 'self' data:; style-src 'self'; script-src 'self'; "
            "frame-ancestors 'none'; form-action 'self'; base-uri 'none'")
        resp.headers["X-Content-Type-Options"] = "nosniff"
        resp.headers["Referrer-Policy"] = "no-referrer"
        resp.headers["X-Frame-Options"] = "DENY"
        resp.headers["Cache-Control"] = "no-store"
        if request.url.scheme == "https":
            resp.headers["Strict-Transport-Security"] = "max-age=31536000"
        return resp

    def login_required(request: Request):
        user = current_user(request)
        if user is None:
            if request.headers.get("HX-Request"):
                return None, Response(status_code=401, headers={"HX-Redirect": "/login"})
            return None, RedirectResponse("/login", status_code=303)
        return user, None

    # ------------------------------------------------------------ connexion
    @app.get("/login", response_class=HTMLResponse)
    def login_form(request: Request):
        return page(request, "login.html", error=None)

    @app.post("/login")
    def login(request: Request, username: str = Form(...), password: str = Form(...)):
        ip = client_ip(request)
        if throttle.blocked(ip):
            history.audit("web-login", username[:32], "blocked", {"ip": ip})
            return page(request, "login.html", error="Trop de tentatives : réessayer dans 10 minutes.")
        users = auth.read_users(cfg.web.users_file)
        if username in users and auth.verify_password(password, users[username]):
            throttle.reset(ip)
            history.audit("web-login", username, "success", {"ip": ip})
            resp = RedirectResponse("/", status_code=303)
            resp.set_cookie(auth.COOKIE, auth.make_session(secret, username, cfg.web.session_hours),
                            max_age=int(cfg.web.session_hours * 3600), httponly=True,
                            secure=request.url.scheme == "https", samesite="strict")
            return resp
        throttle.fail(ip)
        history.audit("web-login", username[:32], "failed", {"ip": ip})
        return page(request, "login.html", error="Identifiant ou mot de passe incorrect.")

    @app.post("/logout")
    def logout():
        resp = RedirectResponse("/login", status_code=303)
        resp.delete_cookie(auth.COOKIE)
        return resp

    # ------------------------------------------------------------ pages
    def nas_speeds() -> list[dict]:
        """Dernière vitesse de copie enregistrée et dernière mesure (bouton Tester), par NAS."""
        out = []
        recent_jobs = history.jobs_recent(20)
        for d in fresh_cfg().destinations.values():
            if not d.enabled:
                continue
            series = history.metric_series(f"nas_rate:{d.name}", time.time() - 90 * 86400)
            testing = any(j["kind"] == "nas-test" and j["status"] in ("queued", "running")
                          and json.loads(j["params"]).get("name") == d.name for j in recent_jobs)
            out.append({"name": d.name, "share": d.share, "testing": testing,
                        "last": series[-1] if series else None,
                        "prev": series[-2] if len(series) > 1 else None,
                        "bench": history.kv_get(f"nas_bench:{d.name}")})
        return out

    @app.get("/", response_class=HTMLResponse)
    def dashboard(request: Request):
        user, redirect = login_required(request)
        if redirect:
            return redirect
        since = time.time() - 7 * 86400
        charts = [
            line_chart(history.metric_series("rpo_db_seconds", since), chart_id="rpo-db",
                       title="Perte de données maximale — base (7 jours)",
                       threshold=3600, threshold_label="objectif 1 h"),
            line_chart(history.metric_series("rpo_files_seconds", since), chart_id="rpo-files",
                       title="Perte de données maximale — fichiers (7 jours)",
                       threshold=3600, threshold_label="objectif 1 h"),
        ]
        fresh_install = (history.last("db", status="success") is None
                         and history.last("files", status="success") is None)
        return page(request, "dashboard.html", user=user, st=load_status(), charts=charts,
                    fresh_install=fresh_install,
                    runs=history.recent(15), active=history.alerts_active(), speeds=nas_speeds())

    @app.get("/partials/status", response_class=HTMLResponse)
    def partial_status(request: Request):
        user, redirect = login_required(request)
        if redirect:
            return redirect
        st = load_status()
        if st.get("monitor") is not None:  # utilisateurs connectés : relevé de la dernière minute
            from odooguard.monitor import live_presence
            st["monitor"]["presence"] = live_presence(history, st["monitor"].get("presence"))
        return page(request, "_status.html", user=user, st=st,
                    active=history.alerts_active(), speeds=nas_speeds())

    @app.get("/partials/presence", response_class=HTMLResponse)
    def partial_presence(request: Request):
        """Carte des utilisateurs connectés seule (rechargée toutes les 30 s)."""
        user, redirect = login_required(request)
        if redirect:
            return redirect
        mon = load_status().get("monitor")
        if mon is None:
            return HTMLResponse("")
        from odooguard.monitor import live_presence
        pres = live_presence(history, mon.get("presence")) or {}
        return page(request, "_presence.html", user=user, mon=mon, pres=pres)

    RUN_STATUS = {"success": "Réussie", "failed": "En échec", "running": "En cours", "queued": "En file d'attente",
                  "interrupted": "Interrompue"}

    def run_label(name: str) -> str:
        fixed = {"db": "Base (pgBackRest)", "files": "Fichiers (restic)", "verify": "Vérification",
                 "maintenance": "Maintenance", "restore": "Restauration", "restore-test": "Test de restauration",
                 "self-backup": "OdooGuard lui-même", "testvm-prepare": "Préparation de la VM de test",
                 "wal": "Flux WAL"}
        if name in fixed:
            return fixed[name]
        for prefix, lab in (("copy:", "Copie vers "), ("nas:", "NAS "), ("external:", "Externe : ")):
            if name.startswith(prefix):
                return lab + name[len(prefix):]
        return name

    @app.get("/history", response_class=HTMLResponse)
    def runs(request: Request, component: str = "", status: str = "", kind: str = "", period: str = "",
             date_from: str = "", date_to: str = "", q: str = "", page_no: int = 1, size: int = 50):
        user, redirect = login_required(request)
        if redirect:
            return redirect
        import datetime as _dt
        size = per_page(request, "history", "size", 50)
        page_no = max(1, page_no)
        since = until = None
        error = None
        if period in PERIODS:
            since = time.time() - PERIODS[period][1]
        try:
            if date_from:
                since = _dt.datetime.strptime(date_from, "%Y-%m-%d").timestamp()
            if date_to:
                until = (_dt.datetime.strptime(date_to, "%Y-%m-%d") + _dt.timedelta(days=1)).timestamp()
        except ValueError:
            error = "date invalide (format attendu : AAAA-MM-JJ)"
        status = status if status in RUN_STATUS else ""
        q = q.strip()[:100]
        rows, total = history.search(component=component[:80], status=status, kind=kind[:40], since=since,
                                     until=until, text=q, limit=size, offset=(page_no - 1) * size)
        pages = max(1, -(-total // size))
        if page_no > pages:
            page_no = pages
            rows, total = history.search(component=component[:80], status=status, kind=kind[:40], since=since,
                                         until=until, text=q, limit=size, offset=(page_no - 1) * size)
        facets = history.run_facets()
        groups = sorted({c.split(":", 1)[0] + ":" for c in facets["components"] if ":" in c})
        filters = {"component": component, "status": status, "kind": kind, "period": period,
                   "date_from": date_from, "date_to": date_to, "q": q, "size": size}
        from urllib.parse import urlencode

        def page_url(n: int) -> str:
            return "/history?" + urlencode({**{k: v for k, v in filters.items() if v not in ("", None)},
                                            "page_no": n})
        window = sorted({1, pages, *range(max(1, page_no - 2), min(pages, page_no + 2) + 1)})
        return page(request, "history.html", user=user, runs=rows, total=total, page_no=page_no, pages=pages,
                    window=window, page_url=page_url, filters=filters, f=filters, error=error,
                    components=[(c, run_label(c)) for c in facets["components"]],
                    groups=[(g, "Toutes : " + run_label(g + "x")[:-1].strip()) for g in groups],
                    kinds=facets["kinds"], statuses=RUN_STATUS, periods=PERIODS, sizes=PAGE_SIZES,
                    run_label=run_label, first=(page_no - 1) * size + 1 if total else 0,
                    last=min(total, page_no * size))

    @app.get("/history/{run_id}", response_class=HTMLResponse)
    def run_detail(request: Request, run_id: int):
        user, redirect = login_required(request)
        if redirect:
            return redirect
        r = history.run_get(run_id)
        if not r:
            return page(request, "error.html", user=user, status_code=404, message="exécution introuvable")
        try:
            details = json.loads(r.get("details") or "{}")
        except ValueError:
            details = {"brut": r.get("details")}
        job = history.job_for_run(r)
        log_tail = ""
        if job and job.get("log_path") and os.path.exists(job["log_path"]):
            with open(job["log_path"], encoding="utf-8", errors="replace") as fh:
                log_tail = "".join(fh.readlines()[-120:])
        prog = [p for p in progress_list() if r["status"] in ("running", "queued") and p.get("pid") == r.get("pid")]
        return page(request, "run_detail.html", user=user, r=r, details=details, job=job, log_tail=log_tail,
                    progress=prog, run_label=run_label)

    @app.get("/partials/run/{run_id}", response_class=HTMLResponse)
    def run_partial(request: Request, run_id: int):
        user, redirect = login_required(request)
        if redirect:
            return redirect
        r = history.run_get(run_id) or {}
        prog = [p for p in progress_list() if r.get("status") in ("running", "queued") and p.get("pid") == r.get("pid")]
        return page(request, "_run_live.html", user=user, r=r, progress=prog, run_label=run_label)

    def progress_list() -> list[dict]:
        from odooguard.progress import read_all
        return read_all(cfg.state_dir)

    @app.get("/partials/progress", response_class=HTMLResponse)
    def partial_progress(request: Request):
        user, redirect = login_required(request)
        if redirect:
            return redirect
        return page(request, "_progress.html", user=user, progress=progress_list())

    @app.post("/backups/start")
    async def backups_start(request: Request):
        form = dict(await request.form())
        user, role, err = require(request, "operateur", form.get("csrf", ""))
        if err:
            return err
        what = form.get("what", "")
        if what not in jobs.BACKUP_UNITS:
            return page(request, "error.html", user=user, message="Sauvegarde inconnue.")
        job_id = history.job_create(user, role, "backup-start", {"what": what})
        history.audit("web-backup-request", jobs.BACKUP_UNITS[what][0], "queued",
                      {"job": job_id, "ip": client_ip(request)})
        return RedirectResponse(f"/backups?lancee={what}&travail={job_id}", status_code=303)

    def paginate(items: list, page_no: int, size: int) -> tuple[list, int, int]:
        """(tranche, page ramenée dans les bornes, nombre de pages)."""
        pages = max(1, -(-len(items) // size))
        page_no = min(max(1, page_no), pages)
        return items[(page_no - 1) * size: page_no * size], page_no, pages

    BACKUP_KINDS = {"full": "Base : complète", "diff": "Base : différentielle", "incr": "Base : incrémentale",
                    "files": "Fichiers (filestore, modules, configuration)"}

    @app.get("/backups", response_class=HTMLResponse)
    def backups(request: Request, kind: str = "", period: str = "", date_from: str = "", date_to: str = "",
                page_no: int = 1):
        """Sauvegardes disponibles : base (pgBackRest) et fichiers (restic) dans UNE liste."""
        user, redirect = login_required(request)
        if redirect:
            return redirect
        from urllib.parse import urlencode
        size = per_page(request, "backups", "size", 25)
        kind = kind if kind in BACKUP_KINDS else ""
        since = until = None
        error = None
        if period in PERIODS:
            since = time.time() - PERIODS[period][1]
        try:
            if date_from:
                since = dt.datetime.strptime(date_from, "%Y-%m-%d").timestamp()
            if date_to:
                until = (dt.datetime.strptime(date_to, "%Y-%m-%d") + dt.timedelta(days=1)).timestamp()
        except ValueError:
            error = "date invalide (format attendu : AAAA-MM-JJ)"
        rows, errors = [], []
        from odooguard.files import Restic, restic_time, snapshot_figures
        from odooguard.pg import PgBackRest
        try:
            info = PgBackRest(cfg).info()
            for b in info.backups:
                rows.append({"kind": b.type, "ts": b.stop, "start": b.start, "label": b.label,
                             "duration": b.duration, "size": b.size, "repo_size": b.repo_size,
                             "added": b.repo_delta, "error": b.error})
            window = (info.backups[0].stop if info.backups else None, info.wal_max)
        except Exception as exc:  # noqa: BLE001
            errors.append(f"pgBackRest : {exc}")
            window = (None, None)
        snaps = []
        try:
            snaps = Restic(cfg).snapshots()
            for sn in snaps:
                rows.append({"kind": "files", "ts": restic_time(sn.get("time", "")), "label": sn.get("short_id", ""),
                             "snap": sn})
        except Exception as exc:  # noqa: BLE001
            errors.append(f"restic : {exc}")
        counts = {k: sum(1 for r in rows if r["kind"] == k) for k in BACKUP_KINDS}
        sel = [r for r in rows if (not kind or r["kind"] == kind)
               and (since is None or (r["ts"] or 0) >= since) and (until is None or (r["ts"] or 0) < until)]
        sel.sort(key=lambda r: r["ts"] or 0, reverse=True)
        total = len(sel)
        page_rows, page_no, pages = paginate(sel, page_no, size)
        # tailles des instantanés de fichiers : seulement pour la page affichée
        figs = {f["short_id"]: f for f in snapshot_figures(history, [r["snap"] for r in page_rows if r["kind"] == "files"])}
        for r in page_rows:
            if r["kind"] == "files":
                f = figs.get(r["label"], {})
                r.update(size=f.get("size"), added=f.get("added"))
        restorable_from = window[0]
        for r in page_rows:  # restaurable : dans la fenêtre de restauration de la base
            r["restorable"] = bool(restorable_from and r["ts"] and r["ts"] >= restorable_from)
            r["restore_when"] = (dt.datetime.fromtimestamp(r["ts"]).strftime("%Y-%m-%dT%H:%M:%S")
                                 if r["ts"] else "")
        f = {"kind": kind, "period": period, "date_from": date_from, "date_to": date_to, "size": size}

        def page_url(n: int) -> str:
            return "/backups?" + urlencode({**{k: v for k, v in f.items() if v not in ("", None) and k != "size"},
                                            "page_no": n}) + "#liste"
        launched = request.query_params.get("lancee")
        job_id = request.query_params.get("travail", "")
        launched_job = history.job_get(int(job_id)) if job_id.isdigit() else None
        return page(request, "backups.html", user=user, rows=page_rows, errors=errors, error=error,
                    window=window, progress=progress_list(), units=jobs.BACKUP_UNITS,
                    launched=jobs.BACKUP_UNITS.get(launched, (None, None))[1], launched_job=launched_job,
                    f=f, kinds=BACKUP_KINDS, counts=counts, total=total, page_no=page_no, pages=pages,
                    page_url=page_url, sizes=PAGE_SIZES, periods=PERIODS,
                    first=(page_no - 1) * size + 1 if total else 0, last=min(total, page_no * size))

    DELIVERY = {"ok": "Envoyée sur tous les canaux", "error": "Au moins un canal en échec",
                "none": "Journal seulement (aucun canal)"}

    @app.get("/alerts", response_class=HTMLResponse)
    def alerts(request: Request, level: str = "", delivery: str = "", period: str = "", date_from: str = "",
               date_to: str = "", q: str = "", page_no: int = 1, size: int = 50):
        user, redirect = login_required(request)
        if redirect:
            return redirect
        from urllib.parse import urlencode
        size = per_page(request, "alerts", "size", 50)
        level = level if level in LEVEL_FR else ""
        delivery = delivery if delivery in DELIVERY else ""
        since = until = None
        error = None
        if period in PERIODS:
            since = time.time() - PERIODS[period][1]
        try:
            if date_from:
                since = dt.datetime.strptime(date_from, "%Y-%m-%d").timestamp()
            if date_to:
                until = (dt.datetime.strptime(date_to, "%Y-%m-%d") + dt.timedelta(days=1)).timestamp()
        except ValueError:
            error = "date invalide (format attendu : AAAA-MM-JJ)"
        q = q.strip()[:100]
        filt = dict(level=level, delivery=delivery, since=since, until=until, text=q)
        _, total = history.notifications_search(**filt, limit=1)
        pages = max(1, -(-total // size))
        page_no = min(max(1, page_no), pages)
        notes, total = history.notifications_search(**filt, limit=size, offset=(page_no - 1) * size)
        for n in notes:
            try:
                n["channels_d"] = json.loads(n["channels"] or "{}")
            except ValueError:
                n["channels_d"] = {}
        f = {"level": level, "delivery": delivery, "period": period, "date_from": date_from, "date_to": date_to,
             "q": q, "size": size}

        def page_url(n: int) -> str:
            return "/alerts?" + urlencode({**{k: v for k, v in f.items() if v not in ("", None, 50)},
                                           "page_no": n}) + "#notifications"
        return page(request, "alerts.html", user=user, active=history.alerts_active(), notes=notes,
                    channels=cfg.alerts.channels, total=total, page_no=page_no, pages=pages, page_url=page_url,
                    f=f, periods=PERIODS, sizes=PAGE_SIZES, deliveries=DELIVERY, error=error,
                    first=(page_no - 1) * size + 1 if total else 0, last=min(total, page_no * size))

    @app.post("/alerts/{action}")
    async def alerts_action(request: Request, action: str):
        raw = await request.form()
        if action not in ("ack", "unack", "clear", "delete"):
            return page(request, "error.html", user=None, status_code=404, message="action inconnue")
        needed = "operateur" if action in ("ack", "unack") else "admin"
        user, role, err = require(request, needed, raw.get("csrf", ""))
        if err:
            return err
        back = str(raw.get("back") or "/alerts")
        back = back if back.startswith("/alerts") else "/alerts"
        if action == "delete":
            ids = [int(i) for i in raw.getlist("ids") if str(i).isdigit()][:500]
            n = history.notifications_delete(ids)
            history.audit("web-notifications-delete", f"{n} notification(s)", "success", {"ip": client_ip(request)})
        else:
            key = str(raw.get("key") or "")[:120]
            done = {"ack": lambda: history.alert_ack(key, user), "unack": lambda: history.alert_ack(key, None),
                    "clear": lambda: history.alert_clear(key, user)}[action]()
            history.audit(f"web-alert-{action}", key, "success" if done else "absent", {"ip": client_ip(request)})
        if request.headers.get("HX-Request"):
            # Recharge la page courante (filtres et page conservés) : une redirection vers
            # /alerts#notifications depuis /alerts ne recharge pas (simple changement d'ancre).
            return Response(status_code=200, headers={"HX-Refresh": "true"})
        return go(request, back)

    NOTIF_TABS = ("all", "unread", "alerts")

    def notif_drawer(request: Request, user: str, tab: str) -> HTMLResponse:
        tab = tab if tab in NOTIF_TABS else "all"
        seen = notif_seen(user)
        unread = notif_unread(user)
        total = history.notifications_since(0, limit=1)[1]
        active = history.alerts_active()
        if tab == "alerts":
            notes, pinned = [], active[:30]
        elif tab == "unread":
            notes, pinned = history.notifications_since(seen, limit=20)[0], []
        else:
            notes, pinned = history.notifications_since(0, limit=12)[0], active[:4]
        return page(request, "_notif_panel.html", user=user, tab=tab, notes=notes, total=total,
                    unread=unread, seen=seen, pinned=pinned, active_total=len(active))

    @app.get("/notif-center/panel", response_class=HTMLResponse)
    def notif_panel(request: Request):
        user, redirect = login_required(request)
        if redirect:
            return redirect
        return notif_drawer(request, user, request.query_params.get("tab", "all"))

    @app.get("/notif-center/badge", response_class=HTMLResponse)
    def notif_badge(request: Request):
        user, redirect = login_required(request)
        if redirect:
            return redirect
        return page(request, "_notif_badge.html", user=user)

    @app.post("/notif-center/seen", response_class=HTMLResponse)
    async def notif_mark_seen(request: Request):
        """« Tout marquer comme lu » : propre à chaque utilisateur, le journal n'est pas modifié."""
        raw = await request.form()
        user, role, err = require(request, "lecteur", raw.get("csrf", ""))
        if err:
            return err
        history.kv_put(f"notif_center:{user}", {"seen": time.time()})
        if not request.headers.get("HX-Request"):
            return go(request, "/alerts")
        return notif_drawer(request, user, str(raw.get("tab") or "all"))

    # ---- profil de l'utilisateur connecté (menu en haut à droite)
    @app.get("/profil", response_class=HTMLResponse)
    def profil(request: Request):
        user, role, err = require(request, "lecteur")
        if err:
            return err
        return page(request, "profil.html", user=user, error=None)

    @app.post("/profil/password")
    async def profil_password(request: Request):
        form = dict(await request.form())
        user, role, err = require(request, "lecteur", form.get("csrf", ""))
        if err:
            return err
        from odooguard import settings
        current, pw, pw2 = form.get("current") or "", form.get("password") or "", form.get("password2") or ""
        account = auth.read_accounts(cfg.web.users_file).get(user)
        error = None
        if not account or not auth.verify_password(current, account["hash"]):
            error = "mot de passe actuel incorrect"
        elif len(pw) < 12:
            error = "nouveau mot de passe trop court (12 caractères minimum)"
        elif pw != pw2:
            error = "les deux saisies du nouveau mot de passe diffèrent"
        elif pw == current:
            error = "le nouveau mot de passe doit être différent de l'actuel"
        if error:
            history.audit("web-password-self", user, "refused", {"ip": client_ip(request), "reason": error})
            return page(request, "profil.html", user=user, error=error, status_code=400)
        return queue(request, user, role, "password-self",
                     {"hash_token": settings.stash_secret(cfg, auth.hash_password(pw))}, target=f"user:{user}")

    @app.get("/audit", response_class=HTMLResponse)
    def audit(request: Request, actor: str = "", action: str = "", outcome: str = "", period: str = "",
              date_from: str = "", date_to: str = "", q: str = "", page_no: int = 1, size: int = 50):
        user, redirect = login_required(request)
        if redirect:
            return redirect
        from urllib.parse import urlencode
        size = per_page(request, "audit", "size", 50)
        since = until = None
        error = None
        if period in PERIODS:
            since = time.time() - PERIODS[period][1]
        try:
            if date_from:
                since = dt.datetime.strptime(date_from, "%Y-%m-%d").timestamp()
            if date_to:
                until = (dt.datetime.strptime(date_to, "%Y-%m-%d") + dt.timedelta(days=1)).timestamp()
        except ValueError:
            error = "date invalide (format attendu : AAAA-MM-JJ)"
        q = q.strip()[:100]
        filt = dict(actor=actor[:80], action=action[:80], outcome=outcome[:40], since=since, until=until, text=q)
        _, total = history.audit_search(**filt, limit=1)
        pages = max(1, -(-total // size))
        page_no = min(max(1, page_no), pages)
        rows, total = history.audit_search(**filt, limit=size, offset=(page_no - 1) * size)
        for r in rows:
            try:
                r["details_d"] = json.loads(r["details"] or "{}")
            except ValueError:
                r["details_d"] = {}
        f = {"actor": actor, "action": action, "outcome": outcome, "period": period, "date_from": date_from,
             "date_to": date_to, "q": q, "size": size}

        def page_url(n: int) -> str:
            return "/audit?" + urlencode({**{k: v for k, v in f.items() if v not in ("", None, 50)}, "page_no": n})
        return page(request, "audit.html", user=user, rows=rows, total=total, page_no=page_no, pages=pages,
                    page_url=page_url, f=f, facets=history.audit_facets(), periods=PERIODS, sizes=PAGE_SIZES,
                    error=error, first=(page_no - 1) * size + 1 if total else 0, last=min(total, page_no * size))

    # ------------------------------------------------------------ documentation
    def doc_path(*parts: str) -> Path:
        return DOCS_DIR.joinpath(*parts)

    def doc_list() -> list[dict]:
        out = []
        for name, (title, desc) in DOCS.items():
            if doc_path("html", f"{name}.html").is_file():
                out.append({"name": name, "title": title, "desc": desc})
        return out

    @app.get("/documentation", response_class=HTMLResponse)
    def documentation(request: Request):
        user, role, err = require(request, "lecteur")
        if err:
            return err
        return page(request, "documentation.html", user=user, docs=doc_list(),
                    pdf=doc_path("restauration.pdf").is_file())

    @app.get("/documentation/restauration.pdf")
    def documentation_pdf(request: Request):
        user, role, err = require(request, "lecteur")
        if err:
            return err
        path = doc_path("restauration.pdf")
        if not path.is_file():
            return page(request, "error.html", user=user, status_code=404, message="PDF absent")
        return FileResponse(str(path), media_type="application/pdf", filename="OdooGuard-restauration.pdf")

    @app.get("/documentation/img/{name}")
    def documentation_img(request: Request, name: str):
        user, role, err = require(request, "lecteur")
        if err:
            return err
        if not re.fullmatch(r"[a-z0-9-]{1,80}\.png", name) or not doc_path("img", name).is_file():
            return page(request, "error.html", user=user, status_code=404, message="image introuvable")
        return FileResponse(str(doc_path("img", name)), media_type="image/png")

    @app.get("/documentation/{name}", response_class=HTMLResponse)
    def documentation_doc(request: Request, name: str):
        user, role, err = require(request, "lecteur")
        if err:
            return err
        path = doc_path("html", f"{name}.html")
        if name not in DOCS or not path.is_file():
            return page(request, "error.html", user=user, status_code=404, message="document introuvable")
        # Fragment produit par docs/generer-docs.sh (pandoc) depuis le dépôt : ni script ni style
        body = Markup(path.read_text(encoding="utf-8"))
        return page(request, "documentation_doc.html", user=user, doc={"name": name, "title": DOCS[name][0]},
                    body=body, docs=doc_list())

    # ------------------------------------------------------------ activité Odoo
    @app.get("/activite", response_class=HTMLResponse)
    def activite(request: Request, family: str = "", kind: str = "", fdb: str = "", level: str = "",
                 module: str = "", period: str = "7j", date_from: str = "", date_to: str = "", q: str = "", page_no: int = 1):
        user, role, err = require(request, "lecteur")
        if err:
            return err
        from urllib.parse import urlencode

        from odooguard.odooevents import EVENTS, FAMILIES
        size = per_page(request, "activite", "size", 50)
        c = fresh_cfg()
        error = None
        since, until = 0.0, None
        if period in PERIODS:
            since = time.time() - PERIODS[period][1]
        try:
            if date_from:
                since = dt.datetime.strptime(date_from, "%Y-%m-%d").timestamp()
            if date_to:
                until = (dt.datetime.strptime(date_to, "%Y-%m-%d") + dt.timedelta(days=1)).timestamp()
        except ValueError:
            error = "date invalide (format attendu : AAAA-MM-JJ)"
        family = family if family in FAMILIES else ""
        kind = kind if kind in EVENTS else ""
        kinds = (kind,) if kind else tuple(k for k, v in EVENTS.items() if v[2] == family) if family else ()
        level = level if level in ("info", "warning", "critical") else ""
        fdb = fdb if fdb in c.databases else ""
        q = q.strip()[:100]
        modules = history.odoo_events_modules()
        module = module if module in modules else ""
        filt = dict(until=until, kinds=kinds, db=fdb, level=level, text=q, module=module)
        _, total = history.odoo_events_search(since, **filt, limit=1)
        pages = max(1, -(-total // size))
        page_no = min(max(1, page_no), pages)
        rows, total = history.odoo_events_search(since, **filt, limit=size, offset=(page_no - 1) * size)
        f = {"family": family, "kind": kind, "fdb": fdb, "level": level, "module": module, "period": period,
             "date_from": date_from,
             "date_to": date_to, "q": q, "size": size}

        def page_url(n: int) -> str:
            return "/activite?" + urlencode({**{k: v for k, v in f.items() if v not in ("", None, 50)},
                                             "page_no": n})
        counts = history.odoo_events_counts(time.time() - 86400)
        fam24 = {fam: sum(n for k, n in counts.items() if EVENTS.get(k, ("", "", ""))[2] == fam) for fam in FAMILIES}
        status = history.kv_get("odoo_events_since") or {}
        return page(request, "activite.html", user=user, rows=rows, total=total, page_no=page_no, pages=pages,
                    page_url=page_url, f=f, periods=PERIODS, sizes=PAGE_SIZES, error=error, events=EVENTS,
                    families=FAMILIES, fam24=fam24, databases=c.databases, oe=c.odoo_events, modules=modules,
                    last_read=max(status.values()) + 120 if status else None,
                    first=(page_no - 1) * size + 1 if total else 0, last=min(total, page_no * size))

    @app.get("/activite/reglages", response_class=HTMLResponse)
    def activite_reglages(request: Request):
        user, role, err = require(request, "admin")
        if err:
            return err
        from odooguard.odooevents import EVENTS, FAMILIES
        c = fresh_cfg()
        return page(request, "activite_reglages.html", user=user, oe=c.odoo_events, events=EVENTS, families=FAMILIES,
                    alerts=c.alerts, form=None)

    @app.post("/activite/reglages")
    async def activite_reglages_post(request: Request):
        raw = await request.form()
        user, role, err = require(request, "admin", raw.get("csrf", ""))
        if err:
            return err
        from odooguard import settings
        from odooguard.odooevents import EVENTS, FAMILIES
        params = {"enabled": raw.get("enabled") == "1", "notify_default": raw.get("notify_default") == "1",
                  "models": str(raw.get("models") or "")[:1000],
                  "payment_min_amount": str(raw.get("payment_min_amount") or "0")[:30],
                  "events": [str(e) for e in raw.getlist("events")][:50]}
        try:
            settings.validate_odoo_events(params)
        except OdooGuardError as exc:
            c = fresh_cfg()
            return page(request, "activite_reglages.html", user=user, oe=c.odoo_events, events=EVENTS,
                        families=FAMILIES, alerts=c.alerts, form=params, error=str(exc))
        return queue(request, user, role, "odooevents-save", params, target="activite")

    def group_modules(c: Config, chosen: list[str]) -> dict[str, str]:
        """Modules Odoo proposés : ceux des modèles relevés (et leurs libellés), plus ceux déjà choisis."""
        from odooguard.odooevents import known_modules
        mods = known_modules(history, c.databases)
        for m in chosen:
            mods.setdefault(m, m)
        return mods

    @app.get("/activite/groupe", response_class=HTMLResponse)
    def activite_groupe(request: Request, name: str = ""):
        user, role, err = require(request, "admin")
        if err:
            return err
        from odooguard.odooevents import EVENTS, FAMILIES
        c = fresh_cfg()
        g = c.odoo_events.groups.get(name[:31])
        v = ({"name": g.name, "label": g.label, "emails": ", ".join(g.emails),
              "telegram_chat_ids": ", ".join(g.telegram_chat_ids), "channels": g.channels, "events": g.events,
              "modules": g.modules, "databases": g.databases, "enabled": g.enabled, "new": False,
              "notify_types": [k for k, names in c.alerts.route_groups.items() if g.name in names]} if g else
             {"name": "", "label": "", "emails": "", "telegram_chat_ids": "", "channels": ["email"], "events": [],
              "modules": [], "databases": [], "enabled": True, "new": True, "notify_types": []})
        from odooguard.config import notify_categories
        return page(request, "activite_groupe.html", user=user, v=v, events=EVENTS, families=FAMILIES,
                    databases=c.databases, alerts=c.alerts, categories=notify_categories(c),
                    odoo_modules=group_modules(c, v["modules"]),
                    back="/notifications" if request.query_params.get("from") == "notifications"
                    else "/activite/reglages")

    @app.post("/activite/groupe")
    async def activite_groupe_post(request: Request):
        raw = await request.form()
        user, role, err = require(request, "admin", raw.get("csrf", ""))
        if err:
            return err
        from odooguard import settings
        from odooguard.odooevents import EVENTS, FAMILIES
        c = fresh_cfg()
        action = str(raw.get("action") or "save")
        name = str(raw.get("name") or "").strip().lower()[:31]
        if action in ("delete", "test"):
            if name not in c.odoo_events.groups:
                return page(request, "error.html", user=user, status_code=404, message="groupe inconnu")
            return queue(request, user, role, f"group-{action}", {"name": name}, target=f"groupe:{name}")
        params = {"name": name, "new": raw.get("new") == "1", "label": str(raw.get("label") or "")[:60],
                  "emails": str(raw.get("emails") or "")[:2000],
                  "telegram_chat_ids": str(raw.get("telegram_chat_ids") or "")[:500],
                  "channels": [str(x) for x in raw.getlist("channels")][:2],
                  "events": [str(x) for x in raw.getlist("events")][:50],
                  "modules": [str(x)[:64] for x in raw.getlist("modules")][:50],
                  "modules_extra": str(raw.get("modules_extra") or "")[:1000],
                  "databases": [str(x) for x in raw.getlist("databases")][:20],
                  "enabled": raw.get("enabled") == "1"}
        if raw.get("notify_present") == "1":
            params["notify_types"] = [str(x)[:40] for x in raw.getlist("notify_types")][:60]
        try:
            settings.validate_group(c, params)
        except OdooGuardError as exc:
            from odooguard.config import notify_categories
            return page(request, "activite_groupe.html", user=user, v={"notify_types": [], **params},
                        events=EVENTS, families=FAMILIES, databases=c.databases, alerts=c.alerts,
                        odoo_modules=group_modules(c, params["modules"]),
                        categories=notify_categories(c), back=str(raw.get("back") or "/activite/reglages"),
                        error=str(exc))
        return queue(request, user, role, "group-save", params, target=f"groupe:{name}")

    # ------------------------------------------------------------ API
    @app.get("/healthz")
    def healthz():
        st = load_status()
        return {"web": "ok", "status_fresh": not st["stale"]}

    @app.get("/api/v1/status")
    def api_status(request: Request):
        if current_user(request) is None:
            return JSONResponse({"error": "authentification requise"}, status_code=401)
        return load_status()

    @app.post("/api/v1/report/{name}")
    async def api_report(name: str, request: Request):
        ext = cfg.externals.get(name)
        token = request.headers.get("authorization", "")
        token = token[7:] if token.lower().startswith("bearer ") else ""
        ip = client_ip(request)
        if ext is None or not ext.enabled or not external.check_token(ext, token):
            history.audit("external-report", name[:40], "refused", {"ip": ip})
            return JSONResponse({"error": "refusé"}, status_code=403)
        try:
            body = await request.json()
            stored = external.store(history, name, body, ip)
        except (ValueError, external.ReportError) as exc:
            return JSONResponse({"error": str(exc)}, status_code=400)
        return {"stored": True, "status": stored["status"]}

    # ------------------------------------------------------------ phase 3 : assistant
    def require(request: Request, needed: str, form_csrf: str | None = None):
        """(utilisateur, rôle, réponse d'erreur éventuelle)."""
        user, redirect = login_required(request)
        if redirect:
            return None, None, redirect
        role = role_of(user)
        if not jobs.can(role, needed):
            return user, role, page(request, "error.html", user=user, status_code=403,
                                    message=f"Cette page exige le rôle « {needed} » (vous : {role}).")
        if form_csrf is not None and not auth.check_csrf(secret, request.cookies.get(auth.COOKIE), form_csrf):
            return user, role, page(request, "error.html", user=user,
                                    message="Jeton de formulaire invalide : recharger la page.")
        return user, role, None

    _window_cache: dict = {}

    def pitr_window() -> tuple[float | None, str | None]:
        """Fenêtre de restauration (plus ancienne sauvegarde -> maintenant), cache 60 s."""
        if time.time() - _window_cache.get("ts", 0) < 60:
            return _window_cache["val"]
        val: tuple[float | None, str | None] = (None, None)
        try:
            from odooguard.pg import PgBackRest
            info = PgBackRest(cfg).info()
            val = (info.backups[0].stop if info.backups else None, None)
        except Exception as exc:  # noqa: BLE001
            val = (None, str(exc).splitlines()[0][:300])
        _window_cache.update(ts=time.time(), val=val)
        return val

    def targets() -> list[dict]:
        """Destinations de restauration : la VM de test par défaut d'abord (présélectionnée)."""
        c = fresh_cfg()
        from odooguard.settings import test_vms
        out = [{"name": n, "label": f"{c.targets[n].label or n} ({c.targets[n].host})"
                + (" — VM de test par défaut" if n == c.restore_test.target else " — VM de test"),
                "prod": False} for n in test_vms(c)]
        out += [{"name": n, "label": f"{t.label or n} ({t.host})", "prod": True}
                for n, t in c.targets.items() if t.is_production]
        out.append({"name": "odoo", "label": f"server01 - PRODUCTION ({c.source.host})", "prod": True})
        return out

    def form_params(form: dict) -> dict:
        when = None
        if form.get("moment") == "instant":
            raw = (form.get("when") or "").strip()
            if not raw:
                raise OdooGuardError("indiquer la date et l'heure à restaurer", "usage")
            when = dt.datetime.fromisoformat(raw).astimezone().isoformat()
        mode = form.get("mode") if form.get("mode") in ("copy", "replace", "promote") else "copy"
        same_name = mode in ("replace", "promote")
        as_name = (form.get("db") or "") if same_name else (form.get("as_name") or "").strip()
        if not as_name:
            stamp = dt.datetime.fromisoformat(when).strftime("%Y%m%d_%H%M") if when else \
                time.strftime("%Y%m%d_%H%M")
            as_name = f"{form.get('db')}_copie_{stamp}"
        return {"db": form.get("db", ""), "as_name": as_name, "target": form.get("target", ""),
                "when": when, "mode": mode, "replace": mode == "replace",
                "overwrite": form.get("overwrite") == "on", "neutralize": "auto",
                "with_filestore": form.get("with_filestore") == "on",
                "confirm": (form.get("confirm") or "").strip() or None}

    def when_bounds(start: float | None) -> dict:
        """Bornes du calendrier : de la plus ancienne sauvegarde restaurable à maintenant (les
        autres dates sont grisées par le navigateur ; contrôle refait côté serveur)."""
        fmt = "%Y-%m-%dT%H:%M"
        return {"when_min": dt.datetime.fromtimestamp(start).strftime(fmt) if start else "",
                "when_max": dt.datetime.now().strftime(fmt)}

    @app.get("/restore", response_class=HTMLResponse)
    def restore_form(request: Request):
        user, role, err = require(request, "operateur")
        if err:
            return err
        start, werr = pitr_window()
        # Pré-remplissage depuis l'historique des sauvegardes (bouton « Restaurer »)
        qp = request.query_params
        form = {k: qp.get(k) for k in ("db", "moment", "when", "target") if qp.get(k)}
        if form.get("when") and not form.get("moment"):
            form["moment"] = "instant"
        return page(request, "restore.html", user=user, databases=cfg.databases, targets=targets(),
                    window_start=start, window_error=werr, form=form, error=None,
                    recent=history.jobs_recent(10), **when_bounds(start))

    @app.post("/restore/preview", response_class=HTMLResponse)
    async def restore_preview(request: Request):
        form = dict(await request.form())
        user, role, err = require(request, "operateur", form.get("csrf", ""))
        if err:
            return err
        start, werr = pitr_window()
        try:
            params = form_params(form)
            params["confirm"] = params["db"] if params["mode"] != "copy" else params["as_name"]  # validé à l'étape suivante
            v = jobs.validate_restore_params(cfg, role, params)
            if v["when"] and start and v["when"].timestamp() < start:
                raise OdooGuardError(f"instant antérieur à la plus ancienne sauvegarde ({fmt_time(start)})", "usage")
            from odooguard.remote import Agent
            exists = Agent(cfg.target(v["target"])).call_json("db-exists", v["as_name"]).get("exists", False)
            if exists and not v["overwrite"]:
                raise OdooGuardError(f"la base « {v['as_name']} » existe déjà sur la cible : choisir un autre nom, "
                                     "ou cocher « Écraser la base de destination si elle existe déjà »", "usage")
        except (OdooGuardError, ValueError) as exc:
            return page(request, "restore.html", user=user, databases=cfg.databases, targets=targets(),
                        window_start=start, window_error=werr, form=form, error=str(exc),
                        recent=history.jobs_recent(10), **when_bounds(start))
        target = cfg.target(v["target"])
        neutral = v["neutralize"] if v["neutralize"] is not None else not (target.is_production and v["as_name"] == v["db"])
        return page(request, "restore_preview.html", user=user, v=v, target=target, exists=exists,
                    neutral=neutral, params=json.dumps({**params, "confirm": None}))

    @app.post("/restore/submit")
    async def restore_submit(request: Request):
        form = dict(await request.form())
        user, role, err = require(request, "operateur", form.get("csrf", ""))
        if err:
            return err
        try:
            params = json.loads(form.get("params", "{}"))
            params["confirm"] = (form.get("confirm") or "").strip() or None
            jobs.validate_restore_params(cfg, role, params)
        except (OdooGuardError, ValueError) as exc:
            return page(request, "error.html", user=user, message=str(exc))
        job_id = history.job_create(user, role, "restore-db", params)
        history.audit("web-restore-request", f"{params['target']}:{params['as_name']}", "queued",
                      {"job": job_id, "user": user, "db": params["db"], "when": params["when"],
                       "mode": params.get("mode", "copy"), "overwrite": params.get("overwrite", False),
                       "ip": client_ip(request)})
        return RedirectResponse(f"/jobs/{job_id}", status_code=303)

    @app.post("/restore-tests/run")
    async def restore_test_run(request: Request):
        form = dict(await request.form())
        user, role, err = require(request, "operateur", form.get("csrf", ""))
        if err:
            return err
        from odooguard.settings import test_vms
        c = fresh_cfg()
        vm = (form.get("target") or c.restore_test.target)[:31]
        if vm not in test_vms(c):
            return page(request, "error.html", user=user, message=f"VM de test inconnue : {vm!r}")
        job_id = history.job_create(user, role, "restore-test", {"target": vm})
        history.audit("web-restore-test-request", vm, "queued", {"job": job_id, "ip": client_ip(request)})
        return go(request, f"/jobs/{job_id}")

    def job_view(job_id: int) -> dict | None:
        job = history.job_get(job_id)
        if not job:
            return None
        job["params_d"] = json.loads(job["params"] or "{}")
        job["result_d"] = json.loads(job["result"]) if job.get("result") else None
        tail = ""
        if job.get("log_path") and os.path.exists(job["log_path"]):
            with open(job["log_path"], encoding="utf-8", errors="replace") as fh:
                tail = "".join(fh.readlines()[-80:])
        job["log_tail"] = tail
        return job

    @app.get("/jobs/{job_id}", response_class=HTMLResponse)
    def job_page(request: Request, job_id: int):
        user, role, err = require(request, "lecteur")
        if err:
            return err
        job = job_view(job_id)
        if not job:
            return page(request, "error.html", user=user, message="Travail introuvable.")
        return page(request, "job.html", user=user, job=job)

    @app.get("/jobs/{job_id}/partial", response_class=HTMLResponse)
    def job_partial(request: Request, job_id: int):
        user, role, err = require(request, "lecteur")
        if err:
            return err
        return page(request, "_job.html", user=user, job=job_view(job_id))

    def reports(limit: int = 30) -> list[dict]:
        from odooguard.restoretest import reapply_ignored
        ignored = fresh_cfg().restore_test.ignore_warnings
        out = []
        for path in sorted(glob.glob(os.path.join(cfg.state_dir, "reports", "restore-test-*.json")),
                           reverse=True)[:limit]:
            try:
                with open(path, encoding="utf-8") as fh:
                    r = json.load(fh)
                r["id"] = os.path.basename(path)[len("restore-test-"):-len(".json")]
                out.append(reapply_ignored(r, ignored))
            except (OSError, ValueError):
                continue
        return out

    @app.get("/restore-tests", response_class=HTMLResponse)
    def restore_tests(request: Request, level: str = "", db: str = "", period: str = "", date_from: str = "",
                      date_to: str = "", page_no: int = 1, size: int = 25):
        user, role, err = require(request, "lecteur")
        if err:
            return err
        from urllib.parse import urlencode
        size = per_page(request, "restore_tests", "size", 25)
        level = level if level in ("ok", "warning", "critical") else ""
        since = until = None
        error = None
        if period in PERIODS:
            since = time.time() - PERIODS[period][1]
        try:
            if date_from:
                since = dt.datetime.strptime(date_from, "%Y-%m-%d").timestamp()
            if date_to:
                until = (dt.datetime.strptime(date_to, "%Y-%m-%d") + dt.timedelta(days=1)).timestamp()
        except ValueError:
            error = "date invalide (format attendu : AAAA-MM-JJ)"
        everything = reports(limit=100000)
        dbs = sorted({d.get("db") for r in everything for d in r.get("databases", []) if d.get("db")})
        counts = {k: sum(1 for r in everything if r.get("level") == k) for k in ("ok", "warning", "critical")}
        rows = [r for r in everything
                if (not level or r.get("level") == level)
                and (not db or any(d.get("db") == db for d in r.get("databases", [])))
                and (since is None or (r.get("started_at") or 0) >= since)
                and (until is None or (r.get("started_at") or 0) < until)]
        total = len(rows)
        page_rows, page_no, pages = paginate(rows, page_no, size)
        f = {"level": level, "db": db, "period": period, "date_from": date_from, "date_to": date_to, "size": size}

        def page_url(n: int) -> str:
            return "/restore-tests?" + urlencode({**{k: v for k, v in f.items() if v not in ("", None, 25)},
                                                  "page_no": n})
        cnow = fresh_cfg()
        return page(request, "restore_tests.html", user=user, reports=page_rows, settings=cnow.restore_test,
                    vms=vm_list(cnow), ignored=cnow.restore_test.ignore_warnings,
                    total=total, page_no=page_no, pages=pages, page_url=page_url, f=f, dbs=dbs, counts=counts,
                    periods=PERIODS, sizes=PAGE_SIZES, error=error,
                    first=(page_no - 1) * size + 1 if total else 0, last=min(total, page_no * size))

    @app.get("/restore-tests/{rid}", response_class=HTMLResponse)
    def restore_test_detail(request: Request, rid: str):
        user, role, err = require(request, "lecteur")
        if err:
            return err
        allrep = reports(100000)  # du plus récent au plus ancien
        idx = next((i for i, r in enumerate(allrep) if r["id"] == rid), None)
        if idx is None:
            return page(request, "error.html", user=user, message="Rapport introuvable.")
        rep = allrep[idx]
        from odooguard.restoretest import format_report
        from odooguard.settings import IGNORABLE_CHECKS
        return page(request, "restore_test_detail.html", user=user, r=rep, text=format_report(rep),
                    newer=allrep[idx - 1] if idx > 0 else None,
                    older=allrep[idx + 1] if idx + 1 < len(allrep) else None,
                    position=idx + 1, count=len(allrep), ignorable=IGNORABLE_CHECKS,
                    ignored=fresh_cfg().restore_test.ignore_warnings)

    @app.post("/restore-tests/ignore")
    async def restore_test_ignore(request: Request):
        form = dict(await request.form())
        user, role, err = require(request, "admin", form.get("csrf", ""))
        if err:
            return err
        from odooguard.settings import IGNORABLE_CHECKS
        check = form.get("check", "")
        if check not in IGNORABLE_CHECKS:
            return page(request, "error.html", user=user, message="contrôle inconnu")
        return queue(request, user, role, "restoretest-ignore",
                     {"check": check, "action": "restore" if form.get("action") == "restore" else "ignore"},
                     target="restore-tests")

    # ------------------------------------------------------------ NAS (gestion graphique)
    def fresh_cfg() -> Config:
        """Configuration relue à chaque affichage : odooguard-jobs la modifie."""
        from odooguard import config as config_mod
        try:
            return config_mod.load(cfg.path)
        except Exception:  # noqa: BLE001
            return cfg
    def nas_rows() -> list[dict]:
        st = {c["name"]: c for c in load_status().get("components", [])}
        rows = []
        for d in fresh_cfg().destinations.values():
            copies = []
            for r in history.recent(30, component=f"copy:{d.name}"):
                if r["status"] != "success":
                    continue
                tr = (json.loads(r.get("details") or "{}") or {}).get("transfer")
                if tr:
                    copies.append({"at": r["started_at"], "duration": (r["ended_at"] or 0) - r["started_at"], **tr})
                if len(copies) >= 10:
                    break
            rows.append({"d": d, "access": st.get(f"nas:{d.name}"), "copy_state": st.get(f"copy:{d.name}"),
                         "managed": bool(d.share), "bench": history.kv_get(f"nas_bench:{d.name}"),
                         "copies": copies})
        return rows

    @app.get("/nas", response_class=HTMLResponse)
    def nas_list(request: Request):
        user, role, err = require(request, "lecteur")
        if err:
            return err
        return page(request, "nas.html", user=user, rows=nas_rows(), recent=history.jobs_recent(5))

    def nas_form_page(request, user, form, error=None, is_new=True):
        return page(request, "nas_form.html", user=user, form=form, error=error, is_new=is_new,
                    versions=("3.1.1", "3.0", "2.1", "2.0"))

    @app.get("/nas/new", response_class=HTMLResponse)
    def nas_new(request: Request):
        user, role, err = require(request, "admin")
        if err:
            return err
        used = set(fresh_cfg().destinations)
        name = next(f"nas{i}" for i in range(1, 100) if f"nas{i}" not in used)
        return nas_form_page(request, user, {"name": name, "subdir": "odooguard", "smb_version": "3.0",
                                             "min_free_gb": "500", "enabled": True})

    @app.get("/nas/{name}/edit", response_class=HTMLResponse)
    def nas_edit(request: Request, name: str):
        user, role, err = require(request, "admin")
        if err:
            return err
        d = fresh_cfg().destinations.get(name)
        if d is None:
            return page(request, "error.html", user=user, message="NAS inconnu.")
        # NAS de la configuration d'origine, jamais encore monté par OdooGuard :
        # on propose le partage documenté (docs/installation-phase1.md).
        known = {"/mnt/nas-odoo": "//192.168.8.30/odoo", "/mnt/nas-backups": "//192.168.3.19/Backups"}
        share = d.share or known.get(d.mountpoint, "")
        return nas_form_page(request, user, {"name": d.name, "share": share, "username": d.username,
                                             "domain": d.domain, "smb_version": d.smb_version,
                                             "subdir": d.subdir, "min_free_gb": f"{d.min_free_gb:g}",
                                             "enabled": d.enabled, "managed": bool(d.share)},
                             is_new=not d.share)

    @app.post("/nas/save")
    async def nas_save(request: Request):
        form = dict(await request.form())
        user, role, err = require(request, "admin", form.get("csrf", ""))
        if err:
            return err
        from odooguard import nas
        password = form.get("password") or ""
        is_new = not (form.get("name") in fresh_cfg().destinations and fresh_cfg().destinations[form["name"]].share)
        params = {k: form.get(k, "") for k in ("name", "share", "username", "domain", "smb_version",
                                               "subdir", "min_free_gb")}
        params["enabled"] = form.get("enabled") == "on"
        params["has_password"] = bool(password)
        try:
            v = nas.validate(params, require_password=is_new)
        except OdooGuardError as exc:
            shown = {**params, "enabled": params["enabled"]}
            return nas_form_page(request, user, shown, error=str(exc), is_new=is_new)
        job_params = {**v, "has_password": bool(password)}
        if password:
            job_params["secret_token"] = nas.stash_password(cfg, password)
        job_id = history.job_create(user, role, "nas-apply", job_params)
        history.audit("web-nas-request", f"nas:{v['name']}", "queued",
                      {"job": job_id, "share": v["share"], "user": v["username"],
                       "password_changed": bool(password), "ip": client_ip(request)})
        return RedirectResponse(f"/jobs/{job_id}", status_code=303)

    @app.post("/nas/{name}/test")
    async def nas_test(request: Request, name: str):
        form = dict(await request.form())
        user, role, err = require(request, "operateur", form.get("csrf", ""))
        if err:
            return err
        if name not in fresh_cfg().destinations:
            return page(request, "error.html", user=user, message="NAS inconnu.")
        running = [j for j in history.jobs_recent(20) if j["kind"] == "nas-test"
                   and j["status"] in ("queued", "running") and json.loads(j["params"]).get("name") == name]
        job_id = running[0]["id"] if running else history.job_create(user, role, "nas-test", {"name": name})
        if request.headers.get("HX-Request"):
            # Bouton du tableau de bord : on reste sur la page, le résultat s'affiche à la fin du test
            return HTMLResponse(f'<span class="small muted">test en cours (travail n°{job_id}, ≈ 30 s)…</span>')
        return RedirectResponse(f"/jobs/{job_id}", status_code=303)

    @app.post("/nas/{name}/enable")
    async def nas_enable(request: Request, name: str):
        form = dict(await request.form())
        user, role, err = require(request, "admin", form.get("csrf", ""))
        if err:
            return err
        if name not in fresh_cfg().destinations:
            return page(request, "error.html", user=user, message="NAS inconnu.")
        return queue(request, user, role, "nas-enable", {"name": name, "enabled": form.get("enabled") == "1"},
                     target=f"nas:{name}")

    @app.post("/nas/{name}/remove")
    async def nas_remove(request: Request, name: str):
        form = dict(await request.form())
        user, role, err = require(request, "admin", form.get("csrf", ""))
        if err:
            return err
        if name not in fresh_cfg().destinations:
            return page(request, "error.html", user=user, message="NAS inconnu.")
        if (form.get("confirm") or "").strip() != name:
            return page(request, "error.html", user=user,
                        message=f"Retrait annulé : il fallait retaper exactement « {name} ».")
        job_id = history.job_create(user, role, "nas-remove", {"name": name, "confirm": name})
        history.audit("web-nas-remove-request", f"nas:{name}", "queued",
                      {"job": job_id, "ip": client_ip(request)})
        return RedirectResponse(f"/jobs/{job_id}", status_code=303)

    # ------------------------------------------------------------ Réglages (admin)
    def go(request, url: str):
        """Redirection, aussi pour une requête htmx (formulaire avec confirmation)."""
        if request.headers.get("HX-Request"):
            return Response(status_code=200, headers={"HX-Redirect": url})
        return RedirectResponse(url, status_code=303)

    def queue(request, user, role, kind, params, target=""):
        job_id = history.job_create(user, role, kind, params)
        safe = {k: v for k, v in params.items() if not k.endswith("_token") and k != "confirm"}
        history.audit(f"web-{kind}-request", target or kind, "queued",
                      {"job": job_id, "ip": client_ip(request), **safe})
        return go(request, f"/jobs/{job_id}")

    @app.post("/tasks/stop")
    async def task_stop(request: Request):
        form = dict(await request.form())
        user, role, err = require(request, "operateur", form.get("csrf", ""))
        if err:
            return err
        try:
            pid = int(form.get("pid") or 0)
        except ValueError:
            pid = 0
        return queue(request, user, role, "task-stop", {"pid": pid, "label": (form.get("label") or "")[:120]},
                     target=(form.get("label") or "tâche")[:120])

    @app.post("/jobs/{job_id}/cancel")
    async def job_cancel(request: Request, job_id: int):
        form = dict(await request.form())
        user, role, err = require(request, "operateur", form.get("csrf", ""))
        if err:
            return err
        job = history.job_get(job_id)
        if not job:
            return page(request, "error.html", user=user, status_code=404, message="travail introuvable")
        if job["user"] != user and role != "admin":
            return page(request, "error.html", user=user, status_code=403,
                        message="Seul l'auteur du travail ou un admin peut l'arrêter.")
        state = history.job_request_cancel(job_id, user)
        history.audit("web-job-cancel", f"travail {job_id} ({job['kind']})", state, {"ip": client_ip(request)})
        return go(request, f"/jobs/{job_id}")

    @app.get("/reglages", response_class=HTMLResponse)
    def reglages(request: Request):
        user, role, err = require(request, "lecteur")
        if err:
            return err
        return page(request, "reglages.html", user=user)

    # ---- planification
    @app.get("/planification", response_class=HTMLResponse)
    def planification(request: Request):
        user, role, err = require(request, "lecteur")
        if err:
            return err
        from odooguard import schedule
        return page(request, "planification.html", user=user, timers=schedule.all_timers(),
                    tz=schedule.current_timezone(), zones=schedule.timezones())

    @app.post("/planification/timezone")
    async def planification_timezone(request: Request):
        form = dict(await request.form())
        user, role, err = require(request, "admin", form.get("csrf", ""))
        if err:
            return err
        from odooguard import schedule
        try:
            tz = schedule.validate_timezone(form.get("timezone", ""))
        except OdooGuardError as exc:
            return page(request, "error.html", user=user, message=str(exc))
        return queue(request, user, role, "schedule", {"action": "timezone", "timezone": tz},
                     target="timezone")

    @app.get("/planification/{timer}", response_class=HTMLResponse)
    def planification_form(request: Request, timer: str):
        user, role, err = require(request, "admin")
        if err:
            return err
        from odooguard import schedule
        if timer not in schedule.TIMERS:
            return page(request, "error.html", user=user, message="Minuteur inconnu.")
        t = schedule.current(timer)
        return page(request, "planification_form.html", user=user, t=t, days=schedule.DAYS,
                    tz=schedule.current_timezone(),
                    intervals=list(schedule.INTERVALS), form={"mode": "advanced",
                                                             "advanced": "\n".join(t["specs"])},
                    error=None)

    @app.post("/planification/save")
    async def planification_save(request: Request):
        form = dict(await request.form())
        user, role, err = require(request, "admin", form.get("csrf", ""))
        if err:
            return err
        from odooguard import schedule
        timer = form.get("timer", "")
        if timer not in schedule.TIMERS:
            return page(request, "error.html", user=user, message="Minuteur inconnu.")
        try:
            specs = schedule.validate_specs(schedule.build_specs(form))
        except OdooGuardError as exc:
            return page(request, "planification_form.html", user=user, t=schedule.current(timer),
                        days=schedule.DAYS, intervals=list(schedule.INTERVALS), form=form, error=str(exc),
                        tz=schedule.current_timezone())
        return queue(request, user, role, "schedule",
                     {"timer": timer, "action": "set", "specs": specs, "enable": form.get("enable") == "on"},
                     target=timer)

    @app.post("/planification/{timer}/{action}")
    async def planification_action(request: Request, timer: str, action: str):
        form = dict(await request.form())
        user, role, err = require(request, "admin", form.get("csrf", ""))
        if err:
            return err
        from odooguard import schedule
        if timer not in schedule.TIMERS or action not in ("enable", "disable", "reset"):
            return page(request, "error.html", user=user, message="Action inconnue.")
        return queue(request, user, role, "schedule", {"timer": timer, "action": action}, target=timer)

    # ---- notifications
    def secret_set(path: str) -> bool:
        try:
            return os.path.getsize(path) > 0
        except OSError:
            return False

    @app.get("/notifications", response_class=HTMLResponse)
    def notifications(request: Request):
        user, role, err = require(request, "admin")
        if err:
            return err
        c = fresh_cfg()
        a = c.alerts
        from odooguard.config import notify_categories
        return page(request, "notifications.html", user=user, a=a, error=None, form=None,
                    categories=notify_categories(c), groups=c.odoo_events.groups,
                    group_types={g: [lib for k, lib in notify_categories(c).items()
                                     if g in a.route_groups.get(k, [])] for g in c.odoo_events.groups},
                    smtp_pw_set=secret_set(a.smtp_password_file),
                    tg_token_set=secret_set(a.telegram_token_file))

    @app.post("/notifications/save")
    async def notifications_save(request: Request):
        form = dict(await request.form())
        user, role, err = require(request, "admin", form.get("csrf", ""))
        if err:
            return err
        from odooguard import settings
        params = {k: form.get(k, "") for k in ("min_level", "repeat_hours", "smtp_host", "smtp_port",
                                               "smtp_security", "smtp_user", "mail_from", "mail_to",
                                               "telegram_chat_ids", "https_proxy")}
        for flag in ("use_email", "use_telegram", "send_resolved"):
            params[flag] = form.get(flag) == "on"
        from odooguard.config import notify_categories
        cnow = fresh_cfg()
        cats = notify_categories(cnow)
        groups = cnow.odoo_events.groups
        params["routes_present"] = form.get("routes_present") == "1"
        for cat in cats:
            for ch in ("email", "telegram"):
                params[f"route_{cat}_{ch}"] = form.get(f"route_{cat}_{ch}") == "on"
            params[f"groups_{cat}"] = [g for g in groups if form.get(f"grp_{cat}__{g}") == "on"]
        a = cnow.alerts
        try:
            settings.validate_notifications({**params, "route_categories": list(cats),
                                             "known_groups": list(groups)})
            if form.get("smtp_password"):
                params["smtp_password_token"] = settings.stash_secret(cfg, form["smtp_password"])
            if form.get("telegram_token"):
                params["telegram_token_token"] = settings.stash_secret(cfg, form["telegram_token"].strip())
        except OdooGuardError as exc:
            return page(request, "notifications.html", user=user, a=a, error=str(exc), form=form,
                        categories=cats, groups=groups, group_types={},
                        smtp_pw_set=secret_set(a.smtp_password_file),
                        tg_token_set=secret_set(a.telegram_token_file))
        return queue(request, user, role, "notify-save", params, target="notifications")

    @app.post("/notifications/test")
    async def notifications_test(request: Request):
        form = dict(await request.form())
        user, role, err = require(request, "admin", form.get("csrf", ""))
        if err:
            return err
        channel = form.get("channel", "")
        if channel not in ("", "email", "telegram"):
            return page(request, "error.html", user=user, message="Canal inconnu.")
        return queue(request, user, role, "notify-test", {"channel": channel},
                     target=f"notifications:{channel or 'tous'}")

    @app.post("/notifications/telegram")
    async def notifications_telegram(request: Request):
        form = dict(await request.form())
        user, role, err = require(request, "admin", form.get("csrf", ""))
        if err:
            return err
        from odooguard import settings
        params = {}
        if form.get("telegram_token"):
            params["token_token"] = settings.stash_secret(cfg, form["telegram_token"].strip())
        return queue(request, user, role, "telegram-discover", params, target="telegram")

    # ---- bases Odoo suivies
    def known_databases(c: Config) -> tuple[list[str], str | None]:
        from odooguard.pg import PgBackRest
        try:
            return PgBackRest(c).database_list(), None
        except Exception as exc:  # noqa: BLE001
            return [], str(exc)[:300]

    def database_sizes(c: Config) -> dict:
        from odooguard import dbadmin
        return dbadmin.sizes(c)

    @app.get("/bases", response_class=HTMLResponse)
    def bases(request: Request):
        user, role, err = require(request, "lecteur")
        if err:
            return err
        c = fresh_cfg()
        found, found_err = known_databases(c)
        return page(request, "bases.html", user=user, current=c.databases, found=found,
                    found_err=found_err, error=None, db_sizes=database_sizes(c))

    @app.post("/bases/save")
    async def bases_save(request: Request):
        form = await request.form()
        user, role, err = require(request, "admin", form.get("csrf", ""))
        if err:
            return err
        from odooguard import settings
        names = list(form.getlist("db")) + settings._split(form.get("other", ""))
        try:
            dbs = settings.validate_databases(names)
        except OdooGuardError as exc:
            c = fresh_cfg()
            found, found_err = known_databases(c)
            return page(request, "bases.html", user=user, current=c.databases, found=found,
                        found_err=found_err, error=str(exc), db_sizes=database_sizes(c))
        return queue(request, user, role, "databases-save", {"databases": dbs}, target="bases")

    @app.post("/bases/supprimer")
    async def bases_drop(request: Request):
        form = await request.form()
        user, role, err = require(request, "admin", form.get("csrf", ""))
        if err:
            return err
        from odooguard import dbadmin
        c = fresh_cfg()
        name = str(form.get("db") or "")
        try:
            if (form.get("confirm") or "").strip() != name:
                raise OdooGuardError(f"Suppression annulée : il fallait retaper exactement « {name} ».", "usage")
            dbadmin.check_droppable(c, name)
        except OdooGuardError as exc:
            found, found_err = known_databases(c)
            return page(request, "bases.html", user=user, current=c.databases, found=found,
                        found_err=found_err, error=str(exc), db_sizes=database_sizes(c))
        return queue(request, user, role, "db-drop-unused", {"db": name, "confirm": name},
                     target=f"{c.source.host}:{name}")

    # ---- rétention
    def retention_ctx(c: Config) -> dict:
        from odooguard import schedule
        from odooguard.pg import PgBackRest
        eff = PgBackRest(c).retention_effective()
        try:
            full_plan = " ; ".join(schedule.current("odooguard-backup-db-full.timer")["specs"])
        except Exception:  # noqa: BLE001
            full_plan = ""
        return {"full": eff["full"] or 4, "diff": eff["diff"] or 7, "keep": c.restic_keep, "full_plan": full_plan,
                "keep_nas": c.restic_keep_nas, "db_weeks": c.nas_db_weeks, "db_months": c.nas_db_months,
                "nas": [d.name for d in c.destinations.values() if d.enabled]}

    @app.get("/retention", response_class=HTMLResponse)
    def retention(request: Request):
        user, role, err = require(request, "lecteur")
        if err:
            return err
        return page(request, "retention.html", user=user, r=retention_ctx(fresh_cfg()), form=None, error=None)

    @app.post("/retention/save")
    async def retention_save(request: Request):
        form = dict(await request.form())
        user, role, err = require(request, "admin", form.get("csrf", ""))
        if err:
            return err
        from odooguard import settings
        params = {k: form.get(k, "") for k in ("retention_full", "retention_diff", "keep_hourly", "keep_daily",
                                               "keep_weekly", "keep_monthly", "nas_keep_hourly", "nas_keep_daily",
                                               "nas_keep_weekly", "nas_keep_monthly", "nas_db_weeks",
                                               "nas_db_months")}
        try:
            settings.validate_retention(params)
        except OdooGuardError as exc:
            return page(request, "retention.html", user=user, r=retention_ctx(fresh_cfg()), form=form,
                        error=str(exc))
        return queue(request, user, role, "retention-save", params, target="retention")

    # ---- VM de test
    TESTVM_FIELDS = ("label", "host", "odoo_url", "pg_version", "pg_cluster", "odoo_service", "odoo_conf",
                     "filestore_path")

    def testvm_values(c: Config, name: str | None = None) -> dict:
        t = c.targets.get(name or c.restore_test.target) if name != "new" else None
        if t is None:
            return {"label": "VM de test", "host": "", "odoo_url": "", "pg_version": c.source.pg_version,
                    "pg_cluster": "main", "odoo_service": "odoo", "odoo_conf": "/etc/odoo/odoo.conf",
                    "filestore_path": c.source.filestore_path, "name": "", "new": True}
        return {"label": t.label or t.name, "name": t.name, "new": False,
                **{k: getattr(t, k) for k in TESTVM_FIELDS[1:]}}

    def vm_list(c: Config) -> list[dict]:
        from odooguard.settings import test_vms
        return [{"name": n, "label": c.targets[n].label or n, "host": c.targets[n].host,
                 "default": n == c.restore_test.target} for n in test_vms(c)]

    def vm_page(request, user, c: Config, vm: str | None, error=None, v=None):
        from odooguard.testvm import kv_copies
        names = [x["name"] for x in vm_list(c)]
        if vm != "new" and vm not in names:
            vm = c.restore_test.target if c.restore_test.target in names else (names[0] if names else "new")
        return page(request, "vm_test.html", user=user, v=v or testvm_values(c, vm), vm=vm, vms=vm_list(c),
                    default_vm=c.restore_test.target, prod_host=c.source.host, error=error,
                    copies=history.kv_get(kv_copies(vm)) or {} if vm != "new" else {})

    def vm_of(form) -> str:
        return str(form.get("vm") or "")[:31]

    @app.get("/vm-test", response_class=HTMLResponse)
    def vm_test(request: Request, vm: str = ""):
        user, role, err = require(request, "lecteur")
        if err:
            return err
        return vm_page(request, user, fresh_cfg(), vm[:31] or None)

    @app.post("/vm-test/copies")
    async def vm_test_copies(request: Request):
        form = dict(await request.form())
        user, role, err = require(request, "operateur", form.get("csrf", ""))
        if err:
            return err
        return queue(request, user, role, "testvm-copies", {"vm": vm_of(form)}, target=f"vm-test:{vm_of(form)}")

    @app.post("/vm-test/drop")
    async def vm_test_drop(request: Request):
        raw = await request.form()
        user, role, err = require(request, "operateur", raw.get("csrf", ""))
        if err:
            return err
        names = [str(n)[:63] for n in raw.getlist("names")][:200]
        vm = vm_of(raw)
        if not names:
            return vm_page(request, user, fresh_cfg(), vm, error="cocher au moins une base à supprimer")
        return queue(request, user, role, "testvm-drop", {"names": names, "vm": vm}, target=f"vm-test:{vm}")

    @app.post("/vm-test/neutralize")
    async def vm_test_neutralize(request: Request):
        form = dict(await request.form())
        user, role, err = require(request, "operateur", form.get("csrf", ""))
        if err:
            return err
        vm, db = vm_of(form), str(form.get("db") or "")[:63]
        return queue(request, user, role, "testvm-neutralize", {"vm": vm, "db": db}, target=f"vm-test:{vm}:{db}")

    def switch_context(c: Config, vm: str, db: str) -> dict:
        from odooguard.testvm import kv_copies
        copies = history.kv_get(kv_copies(vm)) or {}
        info = next((d for d in copies.get("databases", []) if d.get("name") == db), None)
        prod = next((p for p in sorted(c.databases, key=len, reverse=True) if db.startswith(p)), None)
        t = c.targets.get(vm)
        return {"vm": vm, "db": db, "info": info, "t": t, "prod_guess": prod or (c.databases[0] if c.databases else ""),
                "source_host": c.source.host, "databases": c.databases}

    @app.get("/vm-test/switch", response_class=HTMLResponse)
    def vm_switch(request: Request, vm: str = "", db: str = ""):
        user, role, err = require(request, "admin")
        if err:
            return err
        c = fresh_cfg()
        if vm[:31] not in [x["name"] for x in vm_list(c)]:
            return vm_page(request, user, c, None, error=f"VM de test inconnue : {vm!r}")
        return page(request, "vm_switch.html", user=user, s=switch_context(c, vm[:31], db[:63]), form={})

    @app.post("/vm-test/switch")
    async def vm_switch_post(request: Request):
        form = dict(await request.form())
        user, role, err = require(request, "admin", form.get("csrf", ""))
        if err:
            return err
        c = fresh_cfg()
        vm, db = vm_of(form), str(form.get("db") or "")[:63]
        if vm not in [x["name"] for x in vm_list(c)]:
            return vm_page(request, user, c, None, error=f"VM de test inconnue : {vm!r}")
        params = {"vm": vm, "db": db, "rename_to": str(form.get("rename_to") or "").strip()[:63],
                  "stop_source": form.get("stop_source") == "1", "legacy": form.get("legacy") == "1",
                  "base_url": str(form.get("base_url") or "").strip()[:200], "confirm": str(form.get("confirm") or "")}
        error = None
        if params["confirm"] != db:
            error = f"pour confirmer, saisir exactement le nom de la base : {db}"
        elif params["base_url"] and not re.match(r"^https?://[A-Za-z0-9.:/_-]+$", params["base_url"]):
            error = "adresse publique invalide (ex. https://odoo.lnhc.dz)"
        elif params["rename_to"]:
            from odooguard.restore import validate_db_name
            try:
                validate_db_name(params["rename_to"])
            except OdooGuardError as exc:
                error = str(exc)
        if error:
            return page(request, "vm_switch.html", user=user, s=switch_context(c, vm, db), form=form, error=error)
        return queue(request, user, role, "testvm-switchover", params, target=f"vm-test:{vm}:{db}")

    @app.get("/vm-test/switch/done", response_class=HTMLResponse)
    def vm_switch_done(request: Request):
        user, role, err = require(request, "lecteur")
        if err:
            return err
        c = fresh_cfg()
        return page(request, "vm_switch_done.html", user=user, sw=history.kv_get("switchover") or {},
                    source_host=c.source.host)

    @app.post("/vm-test/switch/clear")
    async def vm_switch_clear(request: Request):
        form = dict(await request.form())
        user, role, err = require(request, "admin", form.get("csrf", ""))
        if err:
            return err
        sw = history.kv_get("switchover") or {}
        if sw.get("active"):
            history.kv_put("switchover", {**sw, "active": False, "closed_at": time.time(), "closed_by": user})
            history.audit("switchover-clear", f"{sw.get('vm')}:{sw.get('db')}", "success", {"ip": client_ip(request), "user": user})
        return go(request, "/vm-test/switch/done")

    @app.post("/vm-test/save")
    async def vm_test_save(request: Request):
        form = dict(await request.form())
        user, role, err = require(request, "admin", form.get("csrf", ""))
        if err:
            return err
        from odooguard import settings
        c = fresh_cfg()
        params = {k: form.get(k, "") for k in TESTVM_FIELDS}
        params["new"] = form.get("new") == "1"
        params["name"] = (form.get("name") or "").strip()[:31] if params["new"] else vm_of(form)
        try:
            settings.validate_testvm(c, params)
        except OdooGuardError as exc:
            return vm_page(request, user, c, "new" if params["new"] else params["name"], error=str(exc),
                           v={**params, "new": params["new"]})
        return queue(request, user, role, "testvm-save", params, target=f"vm-test:{params['name']}")

    @app.post("/vm-test/{action}")
    async def vm_test_action(request: Request, action: str):
        form = dict(await request.form())
        if action not in ("test", "default", "delete", "prepare"):
            return page(request, "error.html", user=None, status_code=404, message="action inconnue")
        user, role, err = require(request, "admin", form.get("csrf", ""))
        if err:
            return err
        vm = vm_of(form)
        c = fresh_cfg()
        if vm not in [x["name"] for x in vm_list(c)]:
            return vm_page(request, user, c, None, error=f"VM de test inconnue : {vm!r}")
        if action in ("test", "default", "delete"):
            return queue(request, user, role, f"testvm-{action}", {"vm": vm}, target=f"vm-test:{vm}")
        from odooguard import settings
        ssh_user = (form.get("ssh_user") or "").strip()
        params = {"ssh_user": ssh_user, "fallback": form.get("fallback") == "1", "vm": vm}
        try:
            if ssh_user:
                if not form.get("ssh_password"):
                    raise OdooGuardError("mot de passe du compte SSH manquant", "usage")
                params["password_token"] = settings.stash_secret(c, form["ssh_password"])
                if form.get("root_password"):
                    params["root_password_token"] = settings.stash_secret(c, form["root_password"])
        except OdooGuardError as exc:
            return vm_page(request, user, c, vm, error=str(exc))
        return queue(request, user, role, "testvm-prepare", params, target=f"vm-test:{vm}")

    # ---- reprise d'une installation (disque externe, NAS) et sauvegarde d'OdooGuard
    def reprise_context(c: Config) -> dict:
        from odooguard import recovery
        scan = history.kv_get(recovery.KV_SCAN) or {}
        analyse = history.kv_get(recovery.KV_ANALYSE) or {}
        lines = recovery.read_log()
        selfruns, _ = history.search(component="self-backup", limit=8)
        return {"scan": scan, "analyse": analyse, "rlog": lines, "rstate": recovery.log_state(lines),
                "selfruns": selfruns}

    @app.get("/reprise", response_class=HTMLResponse)
    def reprise(request: Request):
        user, role, err = require(request, "admin")
        if err:
            return err
        return page(request, "reprise.html", user=user, error=None, **reprise_context(fresh_cfg()))

    @app.get("/partials/reprise-log", response_class=HTMLResponse)
    def reprise_log(request: Request):
        user, role, err = require(request, "admin")
        if err:
            return err
        return page(request, "_reprise_log.html", user=user, **reprise_context(fresh_cfg()))

    @app.post("/reprise/{action}")
    async def reprise_action(request: Request, action: str):
        form = dict(await request.form())
        user, role, err = require(request, "admin", form.get("csrf", ""))
        if err:
            return err
        from odooguard import settings
        c = fresh_cfg()
        try:
            if action == "scan":
                return queue(request, user, role, "recovery-scan", {}, target="reprise")
            if action in ("mount", "umount"):
                return queue(request, user, role, f"recovery-{action}", {"name": form.get("name", "")[:16]},
                             target="reprise")
            location = (form.get("location") or "")[:300]
            if action == "analyse":
                params = {"location": location}
                if form.get("restic_pass"):
                    params["restic_pass_token"] = settings.stash_secret(c, form["restic_pass"])
                return queue(request, user, role, "recovery-analyse", params, target="reprise")
            if action == "start":
                if (form.get("confirm") or "").strip() != "REPRENDRE":
                    raise OdooGuardError("taper REPRENDRE pour confirmer la reprise", "usage")
                mode = form.get("mode", "")
                if mode not in ("full", "repos"):
                    raise OdooGuardError("choisir le type de reprise", "usage")
                params = {"location": location, "mode": mode}
                if form.get("restic_pass"):
                    params["restic_pass_token"] = settings.stash_secret(c, form["restic_pass"])
                if mode == "repos" and form.get("cipher_pass"):
                    params["cipher_pass_token"] = settings.stash_secret(c, form["cipher_pass"])
                return queue(request, user, role, "recovery-start", params, target="reprise")
        except OdooGuardError as exc:
            return page(request, "reprise.html", user=user, error=str(exc), **reprise_context(c))
        return page(request, "reprise.html", user=user, error="action inconnue", **reprise_context(c))

    # ---- surveillance (seuils, services, sécurité)
    MON_FIELDS = ("disk_warn_pct", "disk_crit_pct", "services_local", "failed_logins_warn",
                  "failed_logins_window", "failed_logins_day", "keep_days")

    @app.get("/surveillance", response_class=HTMLResponse)
    def surveillance(request: Request):
        user, role, err = require(request, "lecteur")
        if err:
            return err
        c = fresh_cfg()
        return page(request, "surveillance.html", user=user, m=c.monitoring, form=None, error=None,
                    thresholds=threshold_rows(c), tform=None, externals=c.externals)

    def cert_ctx(c: Config, cform=None, cerror=None) -> dict:
        from odooguard import certcheck
        mon = load_status().get("monitor") or {}
        cert = mon.get("certificate") or {}
        return {"ce": c.certificate, "cert": cert, "cform": cform, "cerror": cerror,
                "own": mon.get("certificate_self") or {},
                "cert_url": c.certificate.effective_url(c.source.host), "source_host": c.source.host,
                "cert_http_url": c.certificate.effective_http_url(c.source.host) or "-",
                "cf_token_set": secret_set(c.certificate.cloudflare_token_file),
                "cf_validity": certcheck.CF_VALIDITY, "csr": history.kv_get(certcheck.KV_CSR),
                "is_cloudflare": "cloudflare" in (cert.get("issuer") or "").lower()}

    def cert_page(request, user, c, form=None, exc=None):
        return page(request, "certificat.html", user=user, **cert_ctx(c, cform=form, cerror=str(exc) if exc else None))

    # ---- certificat HTTPS d'Odoo
    @app.get("/certificat", response_class=HTMLResponse)
    def certificat(request: Request):
        user, role, err = require(request, "lecteur")
        if err:
            return err
        return cert_page(request, user, fresh_cfg())

    @app.post("/certificat/save")
    async def certificat_save(request: Request):
        form = dict(await request.form())
        user, role, err = require(request, "admin", form.get("csrf", ""))
        if err:
            return err
        from odooguard import settings
        params = {k: (form.get(k) or "").strip() for k in ("domain", "url", "http_url", "ca_file", "warn_days",
                                                            "crit_days", "renew_days", "test_days")}
        for k in ("enabled", "verify", "auto_renew"):
            params[k] = form.get(k) == "on"
        try:
            v = settings.validate_certificate(params)
        except OdooGuardError as exc:
            return cert_page(request, user, fresh_cfg(), form, exc)
        return queue(request, user, role, "certificate-save", v, target="certificat")

    @app.post("/certificat/renouveler")
    async def certificat_renouveler(request: Request):
        form = dict(await request.form())
        user, role, err = require(request, "admin", form.get("csrf", ""))
        if err:
            return err
        c = fresh_cfg()
        return queue(request, user, role, "cert-renew", {"force": form.get("force") == "on"},
                     target=c.certificate.domain or c.source.host)

    @app.post("/certificat/tester")
    async def certificat_tester(request: Request):
        form = dict(await request.form())
        user, role, err = require(request, "admin", form.get("csrf", ""))
        if err:
            return err
        c = fresh_cfg()
        return queue(request, user, role, "cert-test", {}, target=c.certificate.domain or c.source.host)

    # ---- certificat du tableau de bord OdooGuard lui-même (Let's Encrypt, DNS Cloudflare)
    def _webcert_token(form) -> str:
        token = (form.get("token") or "").strip()
        if token and not re.fullmatch(r"[A-Za-z0-9_-]{20,200}", token):
            raise OdooGuardError("jeton Cloudflare invalide (lettres, chiffres, - et _, 20 à 200 caractères)", "usage")
        return token

    @app.post("/certificat/odooguard/{action}")
    async def certificat_odooguard(request: Request, action: str):
        form = dict(await request.form())
        user, role, err = require(request, "admin", form.get("csrf", ""))
        if err:
            return err
        from odooguard import settings
        c = fresh_cfg()
        try:
            if action == "renouveler":
                kind, params = "webcert-renew", {"force": form.get("force") == "on"}
            elif action == "tester":
                kind, params = "webcert-test", {}
            elif action == "jeton":
                token = _webcert_token(form)
                if not token:
                    raise OdooGuardError("jeton Cloudflare manquant", "usage")
                kind, params = "webcert-token", {"token_token": settings.stash_secret(c, token)}
            elif action == "obtenir":
                domain = (form.get("domain") or "").strip().lower()
                if not settings.HOSTNAME_RE.match(domain) or domain.startswith("*"):
                    raise OdooGuardError("nom de domaine invalide (exemple : odooguard.lnhc-dz.com)", "usage")
                token = _webcert_token(form)
                kind, params = "webcert-obtain", {"domain": domain,
                                                   "token_token": settings.stash_secret(c, token) if token else None}
            else:
                return page(request, "error.html", user=user, message="Action inconnue.")
        except OdooGuardError as exc:
            return cert_page(request, user, c, None, exc)
        return queue(request, user, role, kind, params, target="odooguard")

    @app.post("/certificat/dns-cloudflare")
    async def certificat_dns_cloudflare(request: Request):
        form = dict(await request.form())
        user, role, err = require(request, "admin", form.get("csrf", ""))
        if err:
            return err
        from odooguard import settings
        c = fresh_cfg()
        token = (form.get("token") or "").strip()
        try:
            if not re.fullmatch(r"[A-Za-z0-9_-]{20,200}", token):
                raise OdooGuardError("jeton Cloudflare invalide (lettres, chiffres, - et _, 20 à 200 caractères)", "usage")
            params = {"token_token": settings.stash_secret(c, token)}
        except OdooGuardError as exc:
            return cert_page(request, user, c, None, exc)
        return queue(request, user, role, "cert-dns-cloudflare", params, target=c.certificate.domain or c.source.host)

    @app.post("/certificat/cloudflare")
    async def certificat_cloudflare(request: Request):
        form = dict(await request.form())
        user, role, err = require(request, "admin", form.get("csrf", ""))
        if err:
            return err
        from odooguard import settings
        c = fresh_cfg()
        params = {k: (form.get(k) or "").strip() for k in ("cloudflare_auth", "cloudflare_validity",
                                                            "cloudflare_hostnames", "https_proxy")}
        try:
            settings.validate_cloudflare(params)
            if form.get("token"):
                params["token_token"] = settings.stash_secret(c, form["token"].strip())
        except OdooGuardError as exc:
            return cert_page(request, user, c, None, exc)
        params["token_delete"] = form.get("token_delete") == "on"
        return queue(request, user, role, "cloudflare-save", params, target="cloudflare")

    @app.post("/certificat/csr")
    async def certificat_csr(request: Request):
        form = dict(await request.form())
        user, role, err = require(request, "admin", form.get("csrf", ""))
        if err:
            return err
        return queue(request, user, role, "cert-csr", {}, target=fresh_cfg().source.host)

    @app.post("/certificat/installer")
    async def certificat_installer(request: Request):
        form = dict(await request.form())
        user, role, err = require(request, "admin", form.get("csrf", ""))
        if err:
            return err
        from odooguard import settings
        c = fresh_cfg()
        try:
            cert, key = settings.validate_cert_paste(form.get("cert", ""), form.get("key", ""))
            params = {"cert": cert}
            if key:
                params["key_token"] = settings.stash_secret(c, key, multiline=True)
        except OdooGuardError as exc:
            return cert_page(request, user, c, None, exc)
        return queue(request, user, role, "cert-install", params, target=c.source.host)

    @app.post("/surveillance/save")
    async def surveillance_save(request: Request):
        form = dict(await request.form())
        user, role, err = require(request, "admin", form.get("csrf", ""))
        if err:
            return err
        from odooguard import settings
        params = {k: form.get(k, "") for k in MON_FIELDS}
        params["security"] = form.get("security") == "on"
        params["notify_accounts"] = form.get("notify_accounts") == "on"
        try:
            v = settings.validate_monitoring(params)
        except OdooGuardError as exc:
            c = fresh_cfg()
            return page(request, "surveillance.html", user=user, m=c.monitoring, form=form,
                        error=str(exc), thresholds=threshold_rows(c), tform=None, externals=c.externals)
        v["services_local"] = ", ".join(v["services_local"])
        return queue(request, user, role, "monitoring-save", v, target="surveillance")

    def threshold_rows(c: Config) -> list[dict]:
        from odooguard import schedule, settings
        cur = {"wal_max_lag": c.max_age["wal"], "db_any_max_age": c.max_age["db_any"],
               "db_full_max_age": c.max_age["db_full"], "files_max_age": c.max_age["files"],
               "copy_max_age": c.max_age["copy"], "restore_test_max_age": c.restore_test.max_age}
        timer = {"db_any_max_age": "odooguard-backup-db-incr.timer", "db_full_max_age": "odooguard-backup-db-full.timer",
                 "files_max_age": "odooguard-backup-files.timer", "copy_max_age": "odooguard-copy.timer",
                 "restore_test_max_age": "odooguard-restore-test.timer"}
        rows = []
        for key, (lib, unit, lo, hi) in settings.THRESHOLDS.items():
            plan = None
            if key in timer:
                try:
                    t = schedule.current(timer[key])
                    plan = ("suspendue" if not t["enabled"] else " ; ".join(t["specs"])) if t["installed"] else None
                except Exception:  # noqa: BLE001
                    plan = None
            wk = settings.WARN_KEYS.get(key)
            wv = c.warn_age.get(wk.replace("_warn", "")) if wk else None
            name, _, unit_name = lib.partition(" (")
            crit = cur[key] / unit
            rows.append({"key": key, "label": name[:1].upper() + name[1:], "unit": unit_name.rstrip(")"),
                         "value": f"{crit:g}", "min": lo, "max": hi, "plan": plan, "warn_key": wk,
                         "warn": "" if wv is None else f"{wv / unit:g}",
                         "warn_default": f"{round(crit * 0.8, 2):g}"})
        return rows

    @app.post("/surveillance/externes")
    async def surveillance_externes(request: Request):
        form = await request.form()
        user, role, err = require(request, "admin", form.get("csrf", ""))
        if err:
            return err
        names = [n for n in form.getlist("ext") if n in fresh_cfg().externals]
        return queue(request, user, role, "externals-save", {"enabled": names}, target="externes")

    @app.post("/surveillance/seuils")
    async def surveillance_seuils(request: Request):
        form = dict(await request.form())
        user, role, err = require(request, "admin", form.get("csrf", ""))
        if err:
            return err
        from odooguard import settings
        params = {k: form.get(k, "") for k in (*settings.THRESHOLDS, *settings.WARN_KEYS.values())}
        try:
            settings.validate_thresholds(params)
        except OdooGuardError as exc:
            c = fresh_cfg()
            return page(request, "surveillance.html", user=user, m=c.monitoring, form=None, error=str(exc),
                        thresholds=threshold_rows(c), tform=form, externals=c.externals)
        return queue(request, user, role, "thresholds-save", params, target="seuils")

    # ---- sécurité Odoo (lecture)
    @app.get("/securite", response_class=HTMLResponse)
    def securite(request: Request, days: int = 7, ip: str = "", q: str = "", fdb: str = "", fp: int = 1,
                 fs: int = 25, kind: str = "", ap: int = 1, asz: int = 25):
        user, role, err = require(request, "lecteur")
        if err:
            return err
        from urllib.parse import urlencode
        days = days if days in (1, 7, 30, 90) else 7
        fs = per_page(request, "securite_echecs", "fs", 25)
        asz = per_page(request, "securite_comptes", "asz", 25)
        kind = kind if kind in ACCOUNT_KINDS else ""
        ip, q, fdb = ip.strip()[:64], q.strip()[:100], fdb.strip()[:63]
        now = time.time()
        since = now - days * 86400
        c = fresh_cfg()
        users = {}
        for db in c.databases:
            snap = history.kv_get(f"odoo_users:{db}") or {}
            rows = sorted(snap.values(), key=lambda u: u.get("created") or 0, reverse=True)
            users[db] = {"total": len(rows),
                         "internal": sum(1 for u in rows if u.get("active") and not u.get("share")),
                         "portal": sum(1 for u in rows if u.get("active") and u.get("share")),
                         "recent": rows[:15]}
        window = c.monitoring.failed_logins_window
        _, f_total = history.security_search(since, ("login_failed",), ip=ip, text=q, db=fdb, limit=1)
        f_pages = max(1, -(-f_total // fs))
        fp = min(max(1, fp), f_pages)
        failed, f_total = history.security_search(since, ("login_failed",), ip=ip, text=q, db=fdb,
                                                  limit=fs, offset=(fp - 1) * fs)
        kinds = (kind,) if kind else tuple(ACCOUNT_KINDS)
        _, a_total = history.security_search(since, kinds, limit=1)
        a_pages = max(1, -(-a_total // asz))
        ap = min(max(1, ap), a_pages)
        accounts, a_total = history.security_search(since, kinds, limit=asz, offset=(ap - 1) * asz)
        st = {"days": days, "ip": ip, "q": q, "fdb": fdb, "fp": fp, "fs": fs, "kind": kind, "ap": ap, "asz": asz}

        def url_with(**changes) -> str:
            qd = {**st, **changes}
            qd = {k: v for k, v in qd.items() if v not in ("", None) and not (k in ("fp", "ap") and v == 1)
                  and not (k in ("fs", "asz") and v == 25) and not (k == "days" and v == 7)}
            return "/securite" + ("?" + urlencode(qd) if qd else "")
        return page(request, "securite.html", user=user, days=days, m=c.monitoring, st=st, url_with=url_with,
                    failed=failed, f_total=f_total, f_pages=f_pages, sizes=PAGE_SIZES,
                    f_first=(fp - 1) * fs + 1 if f_total else 0, f_last=min(f_total, fp * fs),
                    url_failed=lambda n: url_with(fp=n), url_accounts=lambda n: url_with(ap=n),
                    accounts=accounts, a_total=a_total, a_pages=a_pages,
                    a_first=(ap - 1) * asz + 1 if a_total else 0, a_last=min(a_total, ap * asz),
                    n_accounts=history.security_search(since, tuple(ACCOUNT_KINDS), limit=1)[1],
                    databases=c.databases,
                    succeeded=history.security_events(since, ("login_ok",), 100),
                    top=history.security_top_ips(since),
                    n_failed=history.security_count(since, "login_failed"),
                    n_ok=history.security_count(since, "login_ok"),
                    n_window=history.security_count(now - window * 60, "login_failed"),
                    users=users, source=history.kv_get("odoo_auth_source", ""),
                    cursor=history.kv_get("odoo_auth_cursor"), account_fr=ACCOUNT_KINDS)

    # ---- comptes
    @app.get("/utilisateurs", response_class=HTMLResponse)
    def utilisateurs(request: Request):
        user, role, err = require(request, "admin")
        if err:
            return err
        return page(request, "utilisateurs.html", user=user, accounts=auth.read_accounts(cfg.web.users_file),
                    roles=auth.ROLES, error=None)

    @app.post("/utilisateurs/save")
    async def utilisateurs_save(request: Request):
        form = dict(await request.form())
        user, role, err = require(request, "admin", form.get("csrf", ""))
        if err:
            return err
        from odooguard import settings
        name, new_role = (form.get("name") or "").strip(), form.get("role", "")
        pw, pw2 = form.get("password") or "", form.get("password2") or ""
        accounts = auth.read_accounts(cfg.web.users_file)
        error = None
        if not auth.valid_username(name):
            error = "nom invalide (2 à 32 caractères : lettres, chiffres, . _ -)"
        elif new_role not in auth.ROLES:
            error = "rôle invalide"
        elif name not in accounts and not pw:
            error = "mot de passe obligatoire pour un nouveau compte"
        elif pw and len(pw) < 12:
            error = "mot de passe trop court (12 caractères minimum)"
        elif pw != pw2:
            error = "les deux saisies du mot de passe diffèrent"
        if error:
            return page(request, "utilisateurs.html", user=user, accounts=accounts, roles=auth.ROLES,
                        error=error)
        params = {"name": name, "role": new_role}
        if pw:
            params["hash_token"] = settings.stash_secret(cfg, auth.hash_password(pw))
        return queue(request, user, role, "user-save", params, target=f"user:{name}")

    @app.post("/utilisateurs/{name}/delete")
    async def utilisateurs_delete(request: Request, name: str):
        form = dict(await request.form())
        user, role, err = require(request, "admin", form.get("csrf", ""))
        if err:
            return err
        if (form.get("confirm") or "").strip() != name:
            return page(request, "error.html", user=user,
                        message=f"Suppression annulée : il fallait retaper exactement « {name} ».")
        return queue(request, user, role, "user-delete", {"name": name, "confirm": name},
                     target=f"user:{name}")

    return app


def serve(cfg: Config) -> None:  # pragma: no cover - lancé par systemd
    import uvicorn
    ssl_args = {}
    if os.path.exists(cfg.web.certfile) and os.path.exists(cfg.web.keyfile):
        ssl_args = {"ssl_certfile": cfg.web.certfile, "ssl_keyfile": cfg.web.keyfile}
    else:
        log.warning("certificat absent : tableau de bord en HTTP (à éviter)")
    uvicorn.run(create_app(cfg), host=cfg.web.listen, port=cfg.web.port, proxy_headers=False,
                server_header=False, log_level="info", **ssl_args)
