"""Réglages modifiables depuis le tableau de bord : notifications, comptes.

Même chaîne que pour les NAS : le service web (cloisonné, /etc en lecture
seule) enregistre une demande ; le service odooguard-jobs la re-valide et
l'applique. Les secrets (mot de passe SMTP, jeton Telegram, empreinte de mot
de passe d'un compte) ne passent jamais par la base : ils sont déposés dans un
fichier 600 à usage unique, lu puis effacé par le service de travaux.
"""

from __future__ import annotations

import json
import os
import re
import secrets
import time
import urllib.error
import urllib.parse
import urllib.request

from odooguard.config import Config
from odooguard.util import OdooGuardError

SECRET_TTL = 3600
SECTION_RE = re.compile(r"^\s*\[([^\]]+)\]\s*$")


# ------------------------------------------------------------------ secrets à usage unique
def _secrets_dir(cfg: Config) -> str:
    d = os.path.join(cfg.state_dir, "pending-secrets")
    os.makedirs(d, mode=0o700, exist_ok=True)
    return d


def stash_secret(cfg: Config, value: str, *, multiline: bool = False) -> str:
    if multiline:  # clé privée PEM
        if len(value) > 16384 or "\x00" in value:
            raise OdooGuardError("valeur secrète invalide (16 Kio au plus)", "usage")
    elif len(value) > 512 or "\n" in value or "\x00" in value:
        raise OdooGuardError("valeur secrète invalide (une ligne, 512 caractères au plus)", "usage")
    token = secrets.token_hex(16)
    fd = os.open(os.path.join(_secrets_dir(cfg), token), os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    with os.fdopen(fd, "w", encoding="utf-8") as fh:
        fh.write(value)
    return token


def take_secret(cfg: Config, token: str | None) -> str:
    purge_stale_secrets(cfg)
    if not token:
        return ""
    if not re.fullmatch(r"[0-9a-f]{32}", token):
        raise OdooGuardError("jeton de secret invalide", "usage")
    path = os.path.join(_secrets_dir(cfg), token)
    try:
        with open(path, encoding="utf-8") as fh:
            return fh.read()
    except FileNotFoundError:
        raise OdooGuardError("secret expiré : ressaisir le formulaire", "usage") from None
    finally:
        try:
            os.remove(path)
        except FileNotFoundError:
            pass


def purge_stale_secrets(cfg: Config) -> None:
    d = _secrets_dir(cfg)
    for f in os.listdir(d):
        path = os.path.join(d, f)
        try:
            if time.time() - os.stat(path).st_mtime > SECRET_TTL:
                os.remove(path)
        except FileNotFoundError:
            pass


def write_secret_file(path: str, value: str) -> None:
    os.makedirs(os.path.dirname(path), exist_ok=True)
    tmp = path + ".tmp"
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w", encoding="utf-8") as fh:
        fh.write(value + "\n")
    os.replace(tmp, path)


# ------------------------------------------------------------------ fichier de configuration
def write_section(cfg_path: str, header: str, values: dict | None, comment: str = "") -> None:
    """Remplace (ou ajoute, ou retire si values=None) la section [header].

    Les autres sections et les commentaires hors de cette section sont conservés.
    Copie de sécurité : <fichier>.avant-tableau-de-bord.
    """
    with open(cfg_path, encoding="utf-8") as fh:
        lines = fh.read().splitlines(keepends=True)
    start = end = None
    for i, line in enumerate(lines):
        m = SECTION_RE.match(line)
        if m and m.group(1).strip() == header:
            start = i
        elif m and start is not None and end is None:
            end = i
    if start is not None and end is None:
        end = len(lines)
    block: list[str] = []
    if values is not None:
        block = [f"[{header}]\n", f"# {comment or 'Modifié depuis le tableau de bord'}\n"]
        for k, v in values.items():
            if "\n" in str(v):
                raise OdooGuardError(f"valeur invalide pour {k}", "usage")
            block.append(f"{k} = {v}\n")
        block.append("\n")
    if start is None:
        new = lines + (["\n"] if lines and lines[-1].strip() else []) + block
    else:
        new = lines[:start] + block + lines[end:]
    _commit(cfg_path, lines, new)


def _section_lines(text: str, header: str) -> list[str]:
    out, inside = [], False
    for line in text.splitlines():
        m = SECTION_RE.match(line)
        if m:
            inside = m.group(1).strip() == header
            continue
        if inside:
            out.append(line)
    return out


def _has_section(cfg_path: str, header: str) -> bool:
    with open(cfg_path, encoding="utf-8") as fh:
        return any((m := SECTION_RE.match(line)) and m.group(1).strip() == header for line in fh)


def set_option(cfg_path: str, header: str, key: str, value: str) -> None:
    """Change UNE clé d'une section existante, sans toucher au reste de la section."""
    if "\n" in str(value):
        raise OdooGuardError(f"valeur invalide pour {key}", "usage")
    with open(cfg_path, encoding="utf-8") as fh:
        lines = fh.read().splitlines(keepends=True)
    start = end = None
    for i, line in enumerate(lines):
        m = SECTION_RE.match(line)
        if m and m.group(1).strip() == header:
            start = i
        elif m and start is not None and end is None:
            end = i
    if start is None:
        raise OdooGuardError(f"section [{header}] absente de la configuration", "config")
    end = len(lines) if end is None else end
    key_re = re.compile(rf"^\s*{re.escape(key)}\s*[=:]")
    new_line = f"{key} = {value}\n"
    for i in range(start + 1, end):
        if key_re.match(lines[i]):
            j = i + 1  # lignes de continuation (indentées) de l'ancienne valeur
            while j < end and lines[j][:1] in (" ", "\t") and lines[j].strip():
                j += 1
            new = lines[:i] + [new_line] + lines[j:]
            break
    else:
        new = lines[:start + 1] + [new_line] + lines[start + 1:]
    _commit(cfg_path, lines, new)


def _commit(cfg_path: str, lines: list[str], new: list[str]) -> None:
    from odooguard import config as config_mod
    try:
        config_mod.load(cfg_path, strict_perms=False)
        was_valid = True
    except config_mod.ConfigError:
        was_valid = False
    st = os.stat(cfg_path)
    backup = cfg_path + ".avant-tableau-de-bord"
    with open(backup, "w", encoding="utf-8") as fh:
        fh.writelines(lines)
    os.chmod(backup, 0o600)
    tmp = cfg_path + ".tmp"
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w", encoding="utf-8") as fh:
        fh.writelines(new)
    try:
        os.chown(tmp, st.st_uid, st.st_gid)
    except PermissionError:
        pass
    os.replace(tmp, cfg_path)
    # Vérification : un fichier valide doit le rester, sinon retour à l'ancienne version
    if not was_valid:
        return
    try:
        config_mod.load(cfg_path, strict_perms=False)
    except config_mod.ConfigError as exc:
        os.replace(backup, cfg_path)
        raise OdooGuardError(f"configuration refusée, ancienne version restaurée : {exc}", "config") from None


# ------------------------------------------------------------------ notifications
EMAIL_RE = re.compile(r"^[^@\s,;<>]+@[^@\s,;<>]+\.[^@\s,;<>]+$")
HOST_RE = re.compile(r"^[A-Za-z0-9.-]{1,253}$")
CHAT_RE = re.compile(r"^-?\d{1,20}$|^@[A-Za-z0-9_]{5,32}$")
PROXY_RE = re.compile(r"^https?://[A-Za-z0-9.:@_-]+/?$")


def _split(v) -> list[str]:
    return [x.strip() for x in re.split(r"[,;\s]+", str(v or "")) if x.strip()]


def validate_notifications(p: dict) -> dict:
    channels = ["journal"] + [c for c in ("email", "telegram") if p.get(f"use_{c}")]
    min_level = p.get("min_level", "warning")
    if min_level not in ("warning", "critical"):
        raise OdooGuardError("niveau minimal : warning ou critical", "usage")
    try:
        repeat = float(p.get("repeat_hours", 4))
    except (TypeError, ValueError):
        raise OdooGuardError("rappel : nombre d'heures", "usage") from None
    if not 0.25 <= repeat <= 168:
        raise OdooGuardError("rappel : entre 0,25 et 168 heures", "usage")
    host = str(p.get("smtp_host", "")).strip()
    if host and not HOST_RE.match(host):
        raise OdooGuardError("serveur SMTP : nom ou adresse IP", "usage")
    try:
        port = int(p.get("smtp_port") or 587)
    except ValueError:
        raise OdooGuardError("port SMTP invalide", "usage") from None
    if not 1 <= port <= 65535:
        raise OdooGuardError("port SMTP invalide", "usage")
    security = p.get("smtp_security", "starttls")
    if security not in ("starttls", "ssl", "none"):
        raise OdooGuardError("sécurité SMTP : starttls, ssl ou none", "usage")
    user = str(p.get("smtp_user", "")).strip()
    if user and not re.fullmatch(r"[^\s,;]{1,128}", user):
        raise OdooGuardError("compte SMTP invalide", "usage")
    mail_from = str(p.get("mail_from", "")).strip()
    mail_to = _split(p.get("mail_to"))
    for addr in ([mail_from] if mail_from else []) + mail_to:
        if not EMAIL_RE.match(addr):
            raise OdooGuardError(f"adresse e-mail invalide : {addr}", "usage")
    chats = _split(p.get("telegram_chat_ids"))
    for c in chats:
        if not CHAT_RE.match(c):
            raise OdooGuardError(f"identifiant Telegram invalide : {c} (nombre, ex. -1001234567890)", "usage")
    proxy = str(p.get("https_proxy", "")).strip()
    if proxy and not PROXY_RE.match(proxy):
        raise OdooGuardError("proxy : http://hôte:port", "usage")
    if "email" in channels and not (host and mail_from and mail_to):
        raise OdooGuardError("e-mail activé : serveur, expéditeur et destinataires sont obligatoires", "usage")
    if "telegram" in channels and not chats:
        raise OdooGuardError("Telegram activé : au moins un identifiant de conversation", "usage")
    routes = {}
    route_groups = {}
    known_groups = p.get("known_groups") or []
    if p.get("routes_present"):
        for cat in p.get("route_categories") or []:
            routes[cat] = [c for c in ("email", "telegram") if p.get(f"route_{cat}_{c}")]
            chosen = p.get(f"groups_{cat}") or []
            unknown = [g for g in chosen if g not in known_groups]
            if unknown:
                raise OdooGuardError(f"groupe de destinataires inconnu : {', '.join(unknown)}", "usage")
            route_groups[cat] = [g for g in known_groups if g in chosen]
    return {"routes": routes, "route_groups": route_groups, "channels": channels, "min_level": min_level, "repeat_hours": repeat,
            "send_resolved": bool(p.get("send_resolved")), "smtp_host": host, "smtp_port": port,
            "smtp_security": security, "smtp_user": user, "mail_from": mail_from, "mail_to": mail_to,
            "telegram_chat_ids": chats, "https_proxy": proxy}


def job_notify_save(cfg: Config, params: dict) -> dict:
    from odooguard.config import notify_categories
    v = validate_notifications({**params, "route_categories": list(notify_categories(cfg)),
                                "known_groups": list(cfg.odoo_events.groups)})
    a = cfg.alerts
    smtp_pw_file = a.smtp_password_file or os.path.join(os.path.dirname(cfg.path), "smtp.pass")
    tg_file = a.telegram_token_file or os.path.join(os.path.dirname(cfg.path), "telegram.token")
    smtp_pw = take_secret(cfg, params.get("smtp_password_token"))
    token = take_secret(cfg, params.get("telegram_token_token"))
    if token and not re.fullmatch(r"\d{5,15}:[A-Za-z0-9_-]{30,64}", token):
        raise OdooGuardError("jeton Telegram invalide (forme 123456789:ABC...)", "usage")
    if smtp_pw:
        write_secret_file(smtp_pw_file, smtp_pw)
    if token:
        write_secret_file(tg_file, token)
    if "telegram" in v["channels"] and not token and not _nonempty(tg_file):
        raise OdooGuardError("Telegram activé : jeton du bot obligatoire", "usage")
    alerts = {"channels": ", ".join(v["channels"]), "min_level": v["min_level"],
              "repeat_hours": f"{v['repeat_hours']:g}", "send_resolved": "yes" if v["send_resolved"] else "no"}
    routes = {**a.routes, **v["routes"]}  # formulaire sans le tableau : réglage par type conservé
    for cat, chans in routes.items():
        alerts[f"route_{cat}"] = ", ".join(chans) if chans else "aucun"
    route_groups = {**a.route_groups, **v["route_groups"]} if v["routes"] else dict(a.route_groups)
    for cat, names in route_groups.items():
        if names:
            alerts[f"groups_{cat}"] = ", ".join(names)
    write_section(cfg.path, "alerts", alerts)
    write_section(cfg.path, "smtp", {
        "host": v["smtp_host"], "port": v["smtp_port"], "security": v["smtp_security"],
        "user": v["smtp_user"], "password_file": smtp_pw_file, "from": v["mail_from"],
        "to": ", ".join(v["mail_to"])})
    write_section(cfg.path, "telegram", {
        "token_file": tg_file, "chat_ids": ", ".join(v["telegram_chat_ids"]),
        "api": a.telegram_api, "https_proxy": v["https_proxy"]})
    return {"channels": v["channels"], "smtp_password_changed": bool(smtp_pw),
            "telegram_token_changed": bool(token),
            "message": "réglages des notifications enregistrés (canaux : " + ", ".join(v["channels"]) + ")"}


def _nonempty(path: str) -> bool:
    try:
        return os.path.getsize(path) > 0
    except OSError:
        return False


TEST_CHANNELS = {"": "tous les canaux enregistrés", "email": "e-mail", "telegram": "Telegram"}


def job_notify_test(cfg: Config, history, channel: str = "") -> dict:
    from odooguard import notify
    if channel not in TEST_CHANNELS:
        raise OdooGuardError("canal de test : email ou telegram", "usage")
    if channel == "telegram" and not (cfg.alerts.telegram_token_file and cfg.alerts.telegram_chat_ids):
        raise OdooGuardError("Telegram non configuré : enregistrer d'abord le jeton du bot et "
                             "l'identifiant de conversation", "usage")
    if channel == "email" and not (cfg.alerts.smtp_host and cfg.alerts.mail_to):
        raise OdooGuardError("e-mail non configuré : enregistrer d'abord le serveur SMTP et les "
                             "destinataires", "usage")
    res = notify.dispatch(cfg, "warning", f"message de test ({TEST_CHANNELS[channel]})",
                          "Si vous lisez ceci, ce canal d'alerte OdooGuard fonctionne.",
                          key="test", history=history, force_all=True, only=channel or None)
    failed = {k: v for k, v in res.items() if v != "ok"}
    if failed:
        raise OdooGuardError("échec d'envoi : " + " ; ".join(f"{k} : {v}" for k, v in failed.items()), "command")
    return {"channels": res, "message": "message de test envoyé : " + ", ".join(res)}


def job_telegram_discover(cfg: Config, params: dict) -> dict:
    """Liste les conversations où le bot a reçu un message (pour trouver chat_id)."""
    token = take_secret(cfg, params.get("token_token"))
    if not token:
        try:
            with open(cfg.alerts.telegram_token_file, encoding="utf-8") as fh:
                token = fh.read().strip()
        except OSError:
            token = ""
    if not token:
        raise OdooGuardError("jeton du bot absent : le saisir dans le formulaire", "usage")
    handlers = []
    if cfg.alerts.https_proxy:
        handlers.append(urllib.request.ProxyHandler({"https": cfg.alerts.https_proxy}))
    opener = urllib.request.build_opener(*handlers)
    url = f"{cfg.alerts.telegram_api.rstrip('/')}/bot{token}/getUpdates"
    try:
        with opener.open(url, timeout=20) as resp:
            data = json.loads(resp.read().decode() or "{}")
    except urllib.error.HTTPError as exc:
        raise OdooGuardError(f"Telegram a refusé le jeton (HTTP {exc.code})", "command") from None
    except urllib.error.URLError as exc:
        raise OdooGuardError(f"Telegram injoignable depuis OdooGuard : {exc.reason}", "command") from None
    chats = {}
    for upd in data.get("result", []):
        msg = upd.get("message") or upd.get("channel_post") or upd.get("my_chat_member") or {}
        chat = msg.get("chat") or {}
        if chat.get("id") is not None:
            chats[str(chat["id"])] = chat.get("title") or " ".join(
                x for x in (chat.get("first_name"), chat.get("last_name")) if x) or chat.get("username") or ""
    if not chats:
        return {"chats": {}, "message": "aucune conversation trouvée : envoyer d'abord un message au bot "
                                        "(ou dans le groupe où il a été ajouté), puis relancer"}
    return {"chats": chats, "message": "conversations trouvées : " + " ; ".join(
        f"{cid} ({name})" for cid, name in chats.items())}


# ------------------------------------------------------------------ comptes du tableau de bord
def job_user_save(cfg: Config, params: dict, actor: str) -> dict:
    from odooguard.web import auth
    name = str(params.get("name", ""))
    role = params.get("role")
    if not auth.valid_username(name):
        raise OdooGuardError("nom invalide (2 à 32 caractères : lettres, chiffres, . _ -)", "usage")
    if role not in auth.ROLES:
        raise OdooGuardError("rôle : lecteur, operateur ou admin", "usage")
    accounts = auth.read_accounts(cfg.web.users_file)
    new_hash = take_secret(cfg, params.get("hash_token"))
    if name not in accounts and not new_hash:
        raise OdooGuardError("mot de passe obligatoire pour un nouveau compte", "usage")
    if new_hash and not new_hash.startswith("pbkdf2_sha256$"):
        raise OdooGuardError("empreinte de mot de passe invalide", "usage")
    if name in accounts and accounts[name]["role"] == "admin" and role != "admin":
        if sum(1 for a in accounts.values() if a["role"] == "admin") <= 1:
            raise OdooGuardError("impossible de retirer le rôle admin au dernier administrateur", "usage")
        if name == actor:
            raise OdooGuardError("on ne peut pas se retirer soi-même le rôle admin", "usage")
    created = name not in accounts
    accounts[name] = {"role": role, "hash": new_hash or accounts[name]["hash"]}
    auth.write_accounts(cfg.web.users_file, accounts)
    what = "créé" if created else ("modifié, mot de passe changé" if new_hash else "modifié")
    return {"name": name, "role": role, "message": f"compte {name} {what} (rôle {role})"}


def job_password_self(cfg: Config, params: dict, actor: str) -> dict:
    """Nouveau mot de passe de l'auteur du travail (l'ancien a été vérifié par le tableau de bord)."""
    from odooguard.web import auth
    accounts = auth.read_accounts(cfg.web.users_file)
    if actor not in accounts:
        raise OdooGuardError(f"compte inconnu : {actor}", "usage")
    new_hash = take_secret(cfg, params.get("hash_token"))
    if not new_hash or not new_hash.startswith("pbkdf2_sha256$"):
        raise OdooGuardError("empreinte de mot de passe absente ou invalide", "usage")
    accounts[actor]["hash"] = new_hash
    auth.write_accounts(cfg.web.users_file, accounts)
    return {"name": actor, "message": f"mot de passe du compte {actor} changé"}


def job_user_delete(cfg: Config, params: dict, actor: str) -> dict:
    from odooguard.web import auth
    name = str(params.get("name", ""))
    accounts = auth.read_accounts(cfg.web.users_file)
    if name not in accounts:
        raise OdooGuardError(f"compte inconnu : {name}", "usage")
    if params.get("confirm") != name:
        raise OdooGuardError(f"confirmation : retaper exactement « {name} »", "usage")
    if name == actor:
        raise OdooGuardError("on ne peut pas supprimer son propre compte", "usage")
    if accounts[name]["role"] == "admin" and sum(1 for a in accounts.values() if a["role"] == "admin") <= 1:
        raise OdooGuardError("impossible de supprimer le dernier administrateur", "usage")
    del accounts[name]
    auth.write_accounts(cfg.web.users_file, accounts)
    return {"name": name, "message": f"compte {name} supprimé (sessions ouvertes fermées)"}


# ------------------------------------------------------------------ surveillance
UNIT_RE = re.compile(r"^[A-Za-z0-9@._:-]{1,100}$")


def validate_monitoring(p: dict) -> dict:
    def num(key, lo, hi, cast=float):
        try:
            v = cast(str(p.get(key, "")).replace(",", "."))
        except ValueError:
            raise OdooGuardError(f"{key} : nombre attendu", "usage") from None
        if not lo <= v <= hi:
            raise OdooGuardError(f"{key} : entre {lo} et {hi}", "usage")
        return v
    warn = num("disk_warn_pct", 1, 99)
    crit = num("disk_crit_pct", 2, 100)
    if warn >= crit:
        raise OdooGuardError("le seuil critique doit être supérieur au seuil d'avertissement", "usage")
    units = _split(p.get("services_local"))
    if not 1 <= len(units) <= 20:
        raise OdooGuardError("services OdooGuard surveillés : de 1 à 20 noms", "usage")
    for u in units:
        if not UNIT_RE.match(u):
            raise OdooGuardError(f"nom de service invalide : {u}", "usage")
    units = [u if "." in u else u + ".service" for u in units]
    return {"disk_warn_pct": warn, "disk_crit_pct": crit, "services_local": units,
            "security": bool(p.get("security")),
            "failed_logins_warn": int(num("failed_logins_warn", 1, 10000, int)),
            "failed_logins_window": int(num("failed_logins_window", 1, 1440, int)),
            "failed_logins_day": int(num("failed_logins_day", 0, 100000, int)) if str(p.get("failed_logins_day", "")).strip() else 10,
            "notify_accounts": bool(p.get("notify_accounts")),
            "keep_days": int(num("keep_days", 7, 3650, int))}


def job_monitoring_save(cfg: Config, params: dict) -> dict:
    v = validate_monitoring(params)
    write_section(cfg.path, "monitoring", {
        "disk_warn_pct": f"{v['disk_warn_pct']:g}", "disk_crit_pct": f"{v['disk_crit_pct']:g}",
        "services_local": ", ".join(v["services_local"]),
        "security": "yes" if v["security"] else "no",
        "failed_logins_warn": v["failed_logins_warn"], "failed_logins_window": v["failed_logins_window"],
        "failed_logins_day": v["failed_logins_day"],
        "notify_accounts": "yes" if v["notify_accounts"] else "no", "keep_days": v["keep_days"]},
        comment="Surveillance - modifié depuis le tableau de bord")
    return {**v, "message": f"surveillance enregistrée (disques : {v['disk_warn_pct']:g} % / "
                            f"{v['disk_crit_pct']:g} %) ; prise en compte au prochain relevé (≤ 5 min)"}


# ------------------------------------------------------------------ certificat HTTPS d'Odoo
def validate_certificate(p: dict) -> dict:
    from urllib.parse import urlsplit

    def num(key, lo, hi):
        try:
            v = int(str(p.get(key, "")).strip())
        except ValueError:
            raise OdooGuardError(f"{key} : nombre entier attendu", "usage") from None
        if not lo <= v <= hi:
            raise OdooGuardError(f"{key} : entre {lo} et {hi}", "usage")
        return v
    domain = str(p.get("domain") or "").strip().lower().rstrip(".")
    if domain and not HOSTNAME_RE.match(domain):
        raise OdooGuardError(f"domaine invalide : {domain} (ex. odoo.lnhc-dz.com)", "usage")
    url = str(p.get("url") or "").strip()
    if url:
        u = urlsplit(url)
        if u.scheme != "https" or not u.hostname or any(ch in url for ch in " \"'<>"):
            raise OdooGuardError("adresse HTTPS d'Odoo : https://nom-ou-ip[:port]/ attendu", "usage")
    http_url = str(p.get("http_url") or "").strip()
    if http_url and http_url != "-":
        u = urlsplit(http_url)
        if u.scheme != "http" or not u.hostname or any(ch in http_url for ch in " \"'<>"):
            raise OdooGuardError("adresse HTTP à contrôler : http://nom-ou-ip:8069/ attendu (ou « - »)", "usage")
    ca_file = str(p.get("ca_file") or "").strip()
    if ca_file and not re.match(r"^/[A-Za-z0-9_./-]{1,250}$", ca_file):
        raise OdooGuardError("fichier de l'autorité : chemin absolu attendu", "usage")
    warn, crit = num("warn_days", 1, 365), num("crit_days", 0, 364)
    if crit >= warn:
        raise OdooGuardError("le seuil critique (jours) doit être inférieur au seuil d'avertissement", "usage")
    return {"enabled": bool(p.get("enabled")), "domain": domain, "url": url, "http_url": http_url, "verify": bool(p.get("verify")),
            "ca_file": ca_file, "warn_days": warn, "crit_days": crit,
            "auto_renew": bool(p.get("auto_renew")), "renew_days": num("renew_days", 1, 180),
            "test_days": num("test_days", 0, 90) if str(p.get("test_days", "")).strip() else 7}


def _cert_section(cfg: Config, **over) -> dict:
    """Section [certificate] complète (les deux formulaires n'en modifient qu'une partie)."""
    ce = cfg.certificate
    yn = {True: "yes", False: "no"}
    v = {"enabled": ce.enabled, "domain": ce.domain, "url": ce.url, "http_url": ce.http_url, "verify": ce.verify, "ca_file": ce.ca_file,
         "warn_days": ce.warn_days, "crit_days": ce.crit_days, "auto_renew": ce.auto_renew,
         "renew_days": ce.renew_days, "test_days": ce.test_days, "cloudflare_auth": ce.cloudflare_auth,
         "cloudflare_validity": ce.cloudflare_validity, "cloudflare_hostnames": ce.cloudflare_hostnames,
         "cloudflare_token_file": ce.cloudflare_token_file, "https_proxy": ce.https_proxy, **over}
    return {k: (yn[x] if isinstance(x, bool) else ", ".join(x) if isinstance(x, list) else x) for k, x in v.items()}


def job_certificate_save(cfg: Config, params: dict) -> dict:
    v = validate_certificate(params)
    write_section(cfg.path, "certificate", _cert_section(cfg, **v),
                  comment="Certificat HTTPS d'Odoo - modifié depuis le tableau de bord")
    return {**v, "message": "certificat : réglages enregistrés ; prise en compte au prochain relevé (≤ 5 min)"}


HOSTNAME_RE = re.compile(r"^(\*\.)?([a-z0-9]([a-z0-9-]{0,61}[a-z0-9])?\.)+[a-z]{2,63}$")


def validate_cloudflare(p: dict) -> dict:
    from odooguard.certcheck import CF_VALIDITY
    auth = str(p.get("cloudflare_auth") or "token")
    if auth not in ("token", "origin_ca_key"):
        raise OdooGuardError("type d'authentification Cloudflare inconnu", "usage")
    try:
        validity = int(str(p.get("cloudflare_validity") or "5475"))
    except ValueError:
        validity = 0
    if validity not in CF_VALIDITY:
        raise OdooGuardError("durée Cloudflare : " + ", ".join(map(str, CF_VALIDITY)) + " jours", "usage")
    raw = p.get("cloudflare_hostnames")
    names = [n.lower() for n in (raw if isinstance(raw, list) else _split(raw))]
    if len(names) > 50:
        raise OdooGuardError("50 noms au plus", "usage")
    for n in names:
        if not HOSTNAME_RE.match(n):
            raise OdooGuardError(f"nom invalide : {n}", "usage")
    proxy = str(p.get("https_proxy") or "").strip()
    if proxy and not re.match(r"^https?://[A-Za-z0-9.:@_-]{1,200}/?$", proxy):
        raise OdooGuardError("proxy : http://hôte:port attendu", "usage")
    return {"cloudflare_auth": auth, "cloudflare_validity": validity, "cloudflare_hostnames": names,
            "https_proxy": proxy}


def job_cloudflare_save(cfg: Config, params: dict) -> dict:
    v = validate_cloudflare(params)
    token = take_secret(cfg, params.get("token_token"))
    if token:
        if not re.fullmatch(r"[A-Za-z0-9_.:-]{20,300}", token):
            raise OdooGuardError("jeton ou clé Cloudflare invalide", "usage")
        write_secret_file(cfg.certificate.cloudflare_token_file, token)
    if params.get("token_delete") and not token:
        write_secret_file(cfg.certificate.cloudflare_token_file, "")
    write_section(cfg.path, "certificate", _cert_section(cfg, **v),
                  comment="Certificat HTTPS d'Odoo - modifié depuis le tableau de bord")
    return {**v, "token_changed": bool(token),
            "message": "Cloudflare : réglages enregistrés" + (" (jeton enregistré)" if token else "")}


PEM_CERT_RE = re.compile(r"-----BEGIN CERTIFICATE-----[A-Za-z0-9+/=\s]+-----END CERTIFICATE-----")
PEM_KEY_RE = re.compile(r"-----BEGIN (RSA |EC )?PRIVATE KEY-----[A-Za-z0-9+/=\s]+-----END (RSA |EC )?PRIVATE KEY-----")


def validate_cert_paste(cert: str, key: str = "") -> tuple[str, str]:
    cert, key = (cert or "").strip().replace("\r", ""), (key or "").strip().replace("\r", "")
    if len(cert) > 32768 or not PEM_CERT_RE.search(cert):
        raise OdooGuardError("certificat : coller le bloc PEM complet (-----BEGIN CERTIFICATE----- …)", "usage")
    certs = "\n".join(m.group(0) for m in PEM_CERT_RE.finditer(cert))
    if key:
        m = PEM_KEY_RE.search(key)
        if len(key) > 16384 or not m:
            raise OdooGuardError("clé privée : bloc PEM non chiffré attendu (-----BEGIN PRIVATE KEY----- …)", "usage")
        key = m.group(0)
    return certs, key


# ------------------------------------------------------------------ bases protégées
DB_RE = re.compile(r"^[A-Za-z0-9_][A-Za-z0-9_.-]{0,62}$")


def validate_databases(names) -> list[str]:
    dbs = []
    for n in names if isinstance(names, list) else _split(names):
        n = str(n).strip()
        if not n:
            continue
        if not DB_RE.match(n) or n in ("postgres", "template0", "template1"):
            raise OdooGuardError(f"nom de base invalide : {n}", "usage")
        if n not in dbs:
            dbs.append(n)
    if not 1 <= len(dbs) <= 20:
        raise OdooGuardError("choisir de 1 à 20 bases", "usage")
    return dbs


def job_databases_save(cfg: Config, params: dict) -> dict:
    dbs = validate_databases(params.get("databases") or [])
    before = list(cfg.databases)
    set_option(cfg.path, "odoo", "databases", ", ".join(dbs))
    return {"databases": dbs, "before": before,
            "message": "bases Odoo suivies : " + ", ".join(dbs) + (f" (avant : {', '.join(before)})"
                                                               if before != dbs else "")}


def job_nas_enable(cfg: Config, params: dict) -> dict:
    """Suspend ou réactive un NAS (copies, contrôles et alertes) sans le démonter ni le retirer."""
    name = str(params.get("name", ""))
    if name not in cfg.destinations:
        raise OdooGuardError(f"NAS inconnu : {name}", "usage")
    on = bool(params.get("enabled"))
    set_option(cfg.path, f"destination:{name}", "enabled", "yes" if on else "no")
    return {"name": name, "enabled": on,
            "message": f"NAS {name} " + ("réactivé : copies et contrôles reprennent" if on else
                                         "suspendu : plus de copie, de contrôle ni d'alerte jusqu'à réactivation")}


# ------------------------------------------------------------------ VM de test
URL_RE = re.compile(r"^https?://[A-Za-z0-9.-]{1,253}(:\d{1,5})?(/[A-Za-z0-9._~/-]*)?$")
PATH_RE = re.compile(r"^/[A-Za-z0-9._/-]{1,200}$")
LABEL_RE = re.compile(r"^[^\n\r<>\"]{1,60}$")


VM_NAME_RE = re.compile(r"^[a-z][a-z0-9_-]{0,30}$")


def test_vms(cfg: Config) -> list[str]:
    """VM de test déclarées (cibles qui ne sont pas la production), la VM par défaut d'abord."""
    names = sorted(n for n, t in cfg.targets.items() if not t.is_production)
    d = cfg.restore_test.target
    return ([d] if d in names else []) + [n for n in names if n != d]


def check_vm(cfg: Config, name: str | None) -> str:
    """Nom d'une VM de test existante (défaut : la VM par défaut)."""
    name = name or cfg.restore_test.target
    if name not in test_vms(cfg):
        raise OdooGuardError(f"VM de test inconnue : {name!r}", "usage")
    return name


def validate_testvm(cfg: Config, p: dict) -> dict:
    v = {k: str(p.get(k, "")).strip() for k in ("label", "host", "odoo_url", "pg_version", "pg_cluster",
                                                 "odoo_service", "odoo_conf", "filestore_path")}
    checks = (("label", LABEL_RE, "nom affiché"), ("host", HOST_RE, "adresse (IP ou nom DNS)"),
              ("odoo_url", URL_RE, "URL d'Odoo (http://adresse:8069)"),
              ("pg_version", re.compile(r"^\d{2}$"), "version PostgreSQL (ex. 15)"),
              ("pg_cluster", re.compile(r"^[a-z0-9_]{1,32}$"), "instance PostgreSQL (ex. main)"),
              ("odoo_service", UNIT_RE, "service Odoo"), ("odoo_conf", PATH_RE, "fichier de configuration d'Odoo"),
              ("filestore_path", PATH_RE, "dossier filestore"))
    for key, rx, lib in checks:
        if not rx.match(v[key]):
            raise OdooGuardError(f"{lib} invalide : {v[key]!r}", "usage")
    prod = {cfg.source.host.lower()}
    if v["host"].lower() in prod or v["host"] in ("127.0.0.1", "localhost"):
        raise OdooGuardError("cette adresse est celle de la production (ou d'OdooGuard) : la VM de test "
                             "reçoit des copies neutralisées et des suppressions de bases de test", "usage")
    name = str(p.get("name") or cfg.restore_test.target).strip()
    if not VM_NAME_RE.match(name) or name in ("odoo", cfg.source.name):
        raise OdooGuardError(f"identifiant de VM invalide : {name!r} (minuscules, chiffres, - et _)", "usage")
    if p.get("new") and name in cfg.targets:
        raise OdooGuardError(f"une machine « {name} » existe déjà", "usage")
    if name in cfg.targets and cfg.targets[name].is_production:
        raise OdooGuardError(f"« {name} » est une cible de production", "usage")
    for other, t in cfg.targets.items():
        if other != name and t.host.lower() == v["host"].lower():
            raise OdooGuardError(f"l'adresse {v['host']} est déjà celle de « {other} »", "usage")
    v["name"] = name
    return v


def job_testvm_save(cfg: Config, params: dict) -> dict:
    v = validate_testvm(cfg, params)
    name = v["name"]
    old = cfg.targets.get(name)
    write_section(cfg.path, f"target:{name}", {
        "label": v["label"], "host": v["host"],
        "ssh_user": old.ssh_user if old else "root",
        "ssh_key": old.ssh_key if old else "/etc/odooguard/ssh/id_agent",
        "pg_version": v["pg_version"], "pg_cluster": v["pg_cluster"], "odoo_service": v["odoo_service"],
        "odoo_conf": v["odoo_conf"], "filestore_path": v["filestore_path"], "odoo_url": v["odoo_url"],
        "is_production": "no"}, comment="VM de test - modifiée depuis le tableau de bord (jamais la production)")
    changed_host = old is not None and old.host != v["host"]
    msg = f"VM de test « {v['label']} » ({v['host']}) enregistrée"
    if cfg.restore_test.target not in test_vms(cfg):  # pas encore de VM par défaut valide
        set_option(cfg.path, "restore_test", "target", name)
        msg += " ; c'est la VM de test par défaut"
    if old is None:
        msg += (f" ; NOUVELLE VM : enregistrer son empreinte SSH sur OdooGuard "
                f"(sudo -u odooguard sh -c 'ssh-keyscan {v['host']} >> ~/.ssh/known_hosts'), puis « Préparer la VM »")
    if changed_host:
        msg += (f" ; NOUVELLE ADRESSE : enregistrer son empreinte SSH sur OdooGuard "
                f"(sudo -u odooguard sh -c 'ssh-keyscan {v['host']} >> ~/.ssh/known_hosts') puis « Tester »")
    return {**v, "message": msg}


IGNORABLE_CHECKS = ("Préparation de la VM de test", "Arrêt au bon instant", "Fraîcheur des données",
                    "Comptages de contrôle", "Pièces jointes lisibles", "Règles d'interface orphelines",
                    "Odoo démarre, /web/login répond")


def job_restoretest_ignore(cfg: Config, params: dict) -> dict:
    """Ignorer (ou réactiver) l'avertissement d'un contrôle du test de restauration."""
    name = str(params.get("check") or "")
    if name not in IGNORABLE_CHECKS:
        raise OdooGuardError(f"contrôle inconnu : {name!r}", "usage")
    current = list(cfg.restore_test.ignore_warnings)
    if params.get("action") == "restore":
        current = [c for c in current if c != name]
        msg = f"avertissement « {name} » de nouveau signalé"
    else:
        if name not in current:
            current.append(name)
        msg = (f"avertissement « {name} » ignoré dans les prochains tests (toujours affiché, sans effet sur le "
               "résultat ; un échec reste signalé)")
    set_option(cfg.path, "restore_test", "ignore_warnings", " | ".join(current))
    return {"message": msg, "ignored": current}


def job_testvm_default(cfg: Config, params: dict) -> dict:
    name = check_vm(cfg, str(params.get("vm") or ""))
    set_option(cfg.path, "restore_test", "target", name)
    t = cfg.targets[name]
    return {"message": f"« {t.label or name} » ({t.host}) est la VM de test par défaut : test de restauration "
                       "planifié, préparation et restaurations la proposent d'abord"}


def job_testvm_delete(cfg: Config, params: dict) -> dict:
    name = check_vm(cfg, str(params.get("vm") or ""))
    if name == cfg.restore_test.target:
        raise OdooGuardError("impossible de retirer la VM de test par défaut : en choisir une autre d'abord", "usage")
    t = cfg.targets[name]
    write_section(cfg.path, f"target:{name}", None)
    return {"message": f"VM de test « {t.label or name} » ({t.host}) retirée d'OdooGuard (rien n'est modifié sur la VM)"}


def mark_target_production(cfg: Config, name: str) -> str:
    """Bascule : la VM devient une cible de production (plus de copie de test dessus)."""
    import datetime as dt
    set_option(cfg.path, f"target:{name}", "is_production", "yes")
    set_option(cfg.path, f"target:{name}", "promoted_at", dt.datetime.now().strftime("%Y-%m-%d %H:%M"))
    if cfg.restore_test.target != name:
        return ""
    others = [n for n in test_vms(cfg) if n != name]
    if others:
        set_option(cfg.path, "restore_test", "target", others[0])
        return f"VM de test par défaut désormais : {cfg.targets[others[0]].label or others[0]}"
    return "plus aucune VM de test : le test de restauration planifié échouera tant qu'une autre VM n'est pas déclarée"


def job_testvm_test(cfg: Config, name: str | None = None) -> dict:
    """Connexion à l'agent de la VM de test : SSH, agent, Odoo, sécurité (ALLOW_TEST_DROP)."""
    from odooguard.remote import Agent
    t = cfg.target(check_vm(cfg, name))
    if t.is_production:
        raise OdooGuardError("la cible du test de restauration est marquée production : refusé", "usage")
    try:
        odoo = Agent(t).call("odoo-status", timeout=60).stdout.strip() or "?"
    except OdooGuardError as exc:
        text = str(exc)
        if "Host key verification failed" in text or "No ED25519 host key" in text or "known_hosts" in text:
            raise OdooGuardError(f"empreinte SSH de {t.host} inconnue : sur OdooGuard, lancer "
                                 f"sudo -u odooguard sh -c 'ssh-keyscan {t.host} >> ~/.ssh/known_hosts'",
                                 "command") from None
        if "Permission denied" in text:
            raise OdooGuardError(f"{t.host} refuse la clé d'OdooGuard : installer l'agent sur la VM "
                                 "(install/install-server01.sh avec OG_IP=<adresse d'OdooGuard>)", "command") from None
        raise OdooGuardError(f"VM de test injoignable : {text[-400:]}", "command") from None
    try:
        dbs = Agent(t).call_json("db-list-test", timeout=60).get("databases", [])
        drop = f"suppression des bases de test autorisée ({len(dbs)} base(s) ogtest_*)"
    except OdooGuardError:
        drop = "ATTENTION : ALLOW_TEST_DROP=yes absent de /etc/odooguard-agent.conf sur la VM"
    return {"odoo": odoo, "message": f"{t.label or t.name} ({t.host}) joignable ; Odoo : {odoo} ; {drop}"}


# ------------------------------------------------------------------ seuils de retard
# clé de configuration -> (libellé, unité en secondes, minimum, maximum) ; saisie dans l'unité
THRESHOLDS = {
    "wal_max_lag": ("retard du flux WAL (minutes)", 60, 1, 1440),
    "db_any_max_age": ("dernière sauvegarde de la base (heures)", 3600, 1, 720),
    "db_full_max_age": ("dernière sauvegarde complète (jours)", 86400, 1, 90),
    "files_max_age": ("dernière sauvegarde des fichiers (heures)", 3600, 0.25, 720),
    "copy_max_age": ("dernière copie vers les NAS (heures)", 3600, 1, 720),
    "restore_test_max_age": ("dernier test de restauration réussi (jours)", 86400, 1, 90),
}


# Seuil d'avertissement associé (même unité) : vide = 80 % du critique, 0 = aucun
WARN_KEYS = {"db_any_max_age": "db_any_warn", "db_full_max_age": "db_full_warn",
             "files_max_age": "files_warn", "copy_max_age": "copy_warn",
             "restore_test_max_age": "restore_test_warn"}


def validate_thresholds(p: dict) -> dict:
    out = {}
    for key, (lib, unit, lo, hi) in THRESHOLDS.items():
        try:
            v = float(str(p.get(key, "")).replace(",", "."))
        except ValueError:
            raise OdooGuardError(f"{lib} : nombre attendu", "usage") from None
        if not lo <= v <= hi:
            raise OdooGuardError(f"{lib} : entre {lo:g} et {hi:g}", "usage")
        out[key] = int(round(v * unit))
        wk = WARN_KEYS.get(key)
        if wk:
            raw = str(p.get(wk, "")).strip().replace(",", ".")
            if raw == "":
                out[wk] = None
                continue
            try:
                w = float(raw)
            except ValueError:
                raise OdooGuardError(f"{lib} : avertissement, nombre attendu (vide = 80 %, 0 = aucun)",
                                     "usage") from None
            if w < 0 or (w > 0 and w >= v):
                raise OdooGuardError(f"{lib} : l'avertissement doit être inférieur au seuil critique "
                                     f"({v:g}) ; 0 = pas d'avertissement", "usage")
            out[wk] = int(round(w * unit))
    return out


def job_thresholds_save(cfg: Config, params: dict) -> dict:
    v = validate_thresholds(params)
    values = {k: v[k] for k in THRESHOLDS}
    for wk in WARN_KEYS.values():
        if v.get(wk) is not None:
            values[wk] = v[wk]
    with open(cfg.path, encoding="utf-8") as fh:
        has_rt_key = any(re.match(r"^\s*max_age\s*=", l) for l in _section_lines(fh.read(), "restore_test"))
    if has_rt_key:
        # [restore_test] max_age prime : c'est lui qu'on met à jour
        set_option(cfg.path, "restore_test", "max_age", str(values.pop("restore_test_max_age")))
    write_section(cfg.path, "thresholds", values,
                  comment="Âge maximal (secondes) : critique (*_max_age) et avertissement (*_warn, 0 = aucun)")
    from odooguard.util import fmt_age

    def warn_txt(k):
        w = v.get(WARN_KEYS.get(k, ""), None)
        if k not in WARN_KEYS:
            return ""
        return " (avert. " + ("aucun" if w == 0 else ("80 %" if w is None else fmt_age(w))) + ")"
    return {**v, "message": "seuils de retard enregistrés : " + ", ".join(
        f"{THRESHOLDS[k][0].split(' (')[0]} {fmt_age(v[k])}{warn_txt(k)}" for k in THRESHOLDS)}


# ------------------------------------------------------------------ rétention
RESTIC_KEEP = {"hourly": ("horaires", 0, 1000), "daily": ("journaliers", 0, 3650),
               "weekly": ("hebdomadaires", 0, 520), "monthly": ("mensuels", 0, 240)}


def validate_retention(p: dict) -> dict:
    def num(key, lo, hi, lib):
        try:
            v = int(str(p.get(key, "")).strip())
        except ValueError:
            raise OdooGuardError(f"{lib} : nombre entier attendu", "usage") from None
        if not lo <= v <= hi:
            raise OdooGuardError(f"{lib} : entre {lo} et {hi}", "usage")
        return v
    v = {"retention_full": num("retention_full", 1, 52, "sauvegardes complètes conservées"),
         "retention_diff": num("retention_diff", 1, 60, "différentielles conservées")}
    for k, (lib, lo, hi) in RESTIC_KEEP.items():
        v[f"keep_{k}"] = num(f"keep_{k}", lo, hi, f"instantanés {lib}")
    if not any(v[f"keep_{k}"] for k in RESTIC_KEEP):
        raise OdooGuardError("fichiers : garder au moins un instantané (sinon tout serait supprimé)", "usage")
    # Rétention des NAS (champs vides = même chose qu'OdooGuard). Le NAS garde AU MOINS autant
    # qu'OdooGuard : la copie horaire y remettrait sinon les instantanés qu'il aurait supprimés.
    for k, (lib, lo, hi) in RESTIC_KEEP.items():
        key = f"nas_keep_{k}"
        if str(p.get(key, "")).strip() == "":
            v[key] = v[f"keep_{k}"]
            continue
        v[key] = num(key, lo, hi, f"NAS : instantanés {lib}")
        if v[key] < v[f"keep_{k}"]:
            raise OdooGuardError(
                f"NAS : instantanés {lib} ({v[key]}) inférieurs à ceux d'OdooGuard ({v[f'keep_{k}']}) ; "
                "le NAS doit garder au moins autant (la copie horaire y remettrait les autres)", "usage")
    for key, lib, hi in (("nas_db_weeks", "NAS : historique de la base, semaines", 520),
                         ("nas_db_months", "NAS : historique de la base, mois", 240)):
        v[key] = 0 if str(p.get(key, "")).strip() == "" else num(key, 0, hi, lib)
    return v


def job_retention_save(cfg: Config, params: dict) -> dict:
    v = validate_retention(params)
    set_option(cfg.path, "pgbackrest", "retention_full", str(v["retention_full"]))
    set_option(cfg.path, "pgbackrest", "retention_diff", str(v["retention_diff"]))
    for k in RESTIC_KEEP:
        set_option(cfg.path, "restic", f"keep_{k}", str(v[f"keep_{k}"]))
    write_section(cfg.path, "retention_nas",
                  {**{f"keep_{k}": v[f"nas_keep_{k}"] for k in RESTIC_KEEP},
                   "db_weeks": v["nas_db_weeks"], "db_months": v["nas_db_months"]},
                  "Rétention propre aux NAS (page Rétention du tableau de bord)")
    if v["nas_db_weeks"] or v["nas_db_months"]:
        hist = f"historique de la base {v['nas_db_weeks']} semaine(s) et {v['nas_db_months']} mois"
    else:
        hist = "pas d'historique long de la base"
    return {**v, "message": (f"rétention enregistrée. OdooGuard : base {v['retention_full']} complète(s) et "
                             f"{v['retention_diff']} différentielle(s) ; fichiers {v['keep_hourly']} h / "
                             f"{v['keep_daily']} j / {v['keep_weekly']} sem. / {v['keep_monthly']} mois. "
                             f"NAS : fichiers {v['nas_keep_hourly']} h / {v['nas_keep_daily']} j / "
                             f"{v['nas_keep_weekly']} sem. / {v['nas_keep_monthly']} mois ; {hist}. "
                             "Appliquée à la prochaine sauvegarde, copie et maintenance.")}


def job_externals_save(cfg: Config, params: dict) -> dict:
    """Active ou désactive le contrôle des rapports extérieurs (Veeam, copie hors ligne G:\\)."""
    wanted = set(params.get("enabled") or [])
    unknown = wanted - set(cfg.externals)
    if unknown:
        raise OdooGuardError(f"composant inconnu : {', '.join(sorted(unknown))}", "usage")
    states = []
    for name, ext in cfg.externals.items():
        on = name in wanted
        set_option(cfg.path, f"external:{name}", "enabled", "yes" if on else "no")
        states.append(f"{ext.label} : {'contrôlé' if on else 'non contrôlé'}")
    return {"enabled": sorted(wanted), "message": " ; ".join(states)}


# ------------------------------------------------------------------ activité Odoo
MODEL_RE = re.compile(r"^[a-z][a-z0-9_]*(\.[a-z0-9_]+)+$")
MODULE_RE = re.compile(r"^[a-z0-9][a-z0-9_]{0,63}$")
GROUP_NAME_RE = re.compile(r"^[a-z][a-z0-9_-]{0,30}$")


def validate_odoo_events(p: dict) -> dict:
    from odooguard.odooevents import EVENTS
    models = _split(p.get("models"))
    if len(models) > 20:
        raise OdooGuardError("au plus 20 modèles surveillés", "usage")
    for m in models:
        if not MODEL_RE.match(m):
            raise OdooGuardError(f"nom technique de modèle invalide : {m!r} (ex. hr.contract.line)", "usage")
    try:
        amount = float(str(p.get("payment_min_amount") or "0").replace(",", ".").replace(" ", ""))
    except ValueError:
        raise OdooGuardError("montant minimal des paiements : nombre attendu", "usage") from None
    if amount < 0:
        raise OdooGuardError("montant minimal des paiements : positif ou nul", "usage")
    events = [e for e in (p.get("events") or []) if e in EVENTS]
    return {"enabled": bool(p.get("enabled")), "models": models, "payment_min_amount": amount,
            "notify_default": bool(p.get("notify_default")),
            # tous cochés = « tous » (les types ajoutés plus tard seront notifiés aussi)
            "events": [] if set(events) == set(EVENTS) else events}


def job_odoo_events_save(cfg: Config, params: dict) -> dict:
    v = validate_odoo_events(params)
    write_section(cfg.path, "odoo_events", {
        "enabled": "yes" if v["enabled"] else "no", "models": ", ".join(v["models"]),
        "payment_min_amount": f"{v['payment_min_amount']:g}",
        "notify_default": "yes" if v["notify_default"] else "no",
        "events": ", ".join(v["events"]) if v["events"] else ""},
        comment="Activité Odoo - modifié depuis le tableau de bord")
    state = "activée" if v["enabled"] else "désactivée"
    return {**v, "message": f"supervision de l'activité Odoo {state} ; prise en compte au prochain relevé (≤ 5 min)"
                            + (f" ; modèles surveillés : {', '.join(v['models'])}" if v["models"] else "")}


def validate_group(cfg: Config, p: dict) -> dict:
    from odooguard.odooevents import EVENTS
    name = str(p.get("name") or "").strip().lower()
    if not GROUP_NAME_RE.match(name):
        raise OdooGuardError(f"identifiant de groupe invalide : {name!r} (minuscules, chiffres, - et _)", "usage")
    if p.get("new") and name in cfg.odoo_events.groups:
        raise OdooGuardError(f"le groupe « {name} » existe déjà", "usage")
    label = str(p.get("label") or name).strip()
    if not LABEL_RE.match(label):
        raise OdooGuardError("nom affiché invalide", "usage")
    emails = _split(p.get("emails"))
    for e in emails:
        if not EMAIL_RE.match(e):
            raise OdooGuardError(f"adresse e-mail invalide : {e}", "usage")
    chats = _split(p.get("telegram_chat_ids"))
    for c in chats:
        if not CHAT_RE.match(c):
            raise OdooGuardError(f"conversation Telegram invalide : {c} (identifiant numérique ou @canal)", "usage")
    channels = [c for c in ("email", "telegram") if c in (p.get("channels") or [])]
    if not channels:
        raise OdooGuardError("choisir au moins un canal (e-mail ou Telegram)", "usage")
    if "email" in channels and not (emails or cfg.alerts.mail_to):
        raise OdooGuardError("e-mail choisi sans adresse (ni adresse par défaut dans Réglages → Notifications)", "usage")
    if "telegram" in channels and not (chats or cfg.alerts.telegram_chat_ids):
        raise OdooGuardError("Telegram choisi sans conversation (ni conversation par défaut)", "usage")
    events = [e for e in (p.get("events") or []) if e in EVENTS]
    from odooguard.config import notify_categories
    cats = notify_categories(cfg)
    notify_types = p.get("notify_types")
    if notify_types is not None:
        bad = [t for t in notify_types if t not in cats]
        if bad:
            raise OdooGuardError(f"type de notification inconnu : {', '.join(bad)}", "usage")
        notify_types = [t for t in cats if t in notify_types]
    modules = []
    for m in [*(p.get("modules") or []), *_split(p.get("modules_extra"))]:
        m = str(m).strip()
        if not MODULE_RE.match(m):
            raise OdooGuardError(f"nom technique de module Odoo invalide : {m!r} (ex. hr_payroll)", "usage")
        if m not in modules:
            modules.append(m)
    if len(modules) > 50:
        raise OdooGuardError("au plus 50 modules par groupe", "usage")
    if not events and not notify_types and not modules:
        raise OdooGuardError("cocher au moins une notification d'OdooGuard, un module Odoo ou un événement de "
                             "l'activité Odoo", "usage")
    dbs = [d for d in (p.get("databases") or []) if d in cfg.databases]
    return {"name": name, "label": label, "emails": emails, "telegram_chat_ids": chats, "channels": channels,
            "events": events, "modules": modules, "databases": dbs, "enabled": bool(p.get("enabled")),
            "notify_types": notify_types}


def set_group_notify_types(cfg: Config, name: str, types: list[str]) -> None:
    """Types de notification d'OdooGuard envoyés au groupe ([alerts] groups_<type>)."""
    from odooguard.config import notify_categories
    current = cfg.alerts.route_groups
    for cat in notify_categories(cfg):
        names = list(current.get(cat, []))
        want = cat in types
        if want == (name in names):
            continue
        names = names + [name] if want else [n for n in names if n != name]
        set_option(cfg.path, "alerts", f"groups_{cat}", ", ".join(names))


def job_group_save(cfg: Config, params: dict) -> dict:
    v = validate_group(cfg, params)
    write_section(cfg.path, f"groupe:{v['name']}", {
        "label": v["label"], "emails": ", ".join(v["emails"]), "telegram_chat_ids": ", ".join(v["telegram_chat_ids"]),
        "channels": ", ".join(v["channels"]), "events": ", ".join(v["events"]),
        "modules": ", ".join(v["modules"]), "databases": ", ".join(v["databases"]), "enabled": "yes" if v["enabled"] else "no"},
        comment="Groupe de destinataires - modifié depuis le tableau de bord")
    if v["notify_types"] is not None:
        if not _has_section(cfg.path, "alerts"):
            write_section(cfg.path, "alerts", {})
        set_group_notify_types(cfg, v["name"], v["notify_types"])
    nt = "" if v["notify_types"] is None else f"{len(v['notify_types'])} type(s) de notification d'OdooGuard, "
    mods = f"modules Odoo {', '.join(v['modules'])}, " if v["modules"] else ""
    return {**v, "message": f"groupe « {v['label']} » enregistré : {nt}{mods}{len(v['events'])} type(s) "
                            f"d'événement de l'activité Odoo, canaux {', '.join(v['channels'])}"}


def job_group_delete(cfg: Config, params: dict) -> dict:
    name = str(params.get("name") or "")
    g = cfg.odoo_events.groups.get(name)
    if g is None:
        raise OdooGuardError(f"groupe inconnu : {name!r}", "usage")
    write_section(cfg.path, f"groupe:{name}", None)
    # Retiré aussi des types de notification qui lui étaient envoyés
    for cat, names in cfg.alerts.route_groups.items():
        if name in names:
            set_option(cfg.path, "alerts", f"groups_{cat}", ", ".join(n for n in names if n != name))
    return {"name": name, "message": f"groupe « {g.label} » supprimé"}


def job_group_test(cfg: Config, history, params: dict) -> dict:
    from odooguard import notify
    g = cfg.odoo_events.groups.get(str(params.get("name") or ""))
    if g is None:
        raise OdooGuardError("groupe inconnu", "usage")
    res = notify.send_to(cfg, "info", f"[{g.label}] message de test", "Message de test du groupe de destinataires "
                         f"« {g.label} » (activité Odoo). Si vous le recevez, ce canal fonctionne.",
                         channels=g.channels, emails=g.emails, chat_ids=g.telegram_chat_ids, history=history,
                         key=f"odoo-events-test:{g.name}")
    failed = {k: v for k, v in res.items() if v != "ok"}
    if failed:
        raise OdooGuardError("échec : " + " ; ".join(f"{k} : {v}" for k, v in failed.items()), "command")
    return {"message": f"message de test envoyé au groupe « {g.label} » ({', '.join(res)})"}
