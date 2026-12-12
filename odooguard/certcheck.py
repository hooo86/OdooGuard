"""Certificat HTTPS d'Odoo : contrôle depuis OdooGuard et renouvellement automatique.

Contrôle (à chaque relevé de surveillance, toutes les 5 minutes) fait **depuis
OdooGuard, par le réseau**, comme un navigateur :

* connexion TLS à l'adresse HTTPS d'Odoo ([certificate] url, par défaut
  ``https://<hôte du serveur Odoo>/``) : date d'expiration, nom (SAN) correspondant
  à l'adresse, autosigné ou non, chaîne de confiance si ``verify = yes`` ;
* port HTTP 8069 : doit rediriger vers HTTPS (ou être fermé) ; s'il sert encore
  Odoo en clair, avertissement.

Composant ``certificat:odoo`` (catégorie de notification « certificat ») :
avertissement sous ``warn_days`` jours, critique sous ``crit_days`` jours, expiré,
nom ne correspondant pas ou chaîne refusée.

Renouvellement : quand il reste ``renew_days`` jours ou moins, OdooGuard demande à
l'agent du serveur Odoo (verbe ``cert-renew``) de renouveler, au plus une fois
toutes les 20 heures : certbot s'il gère le certificat, sinon régénération du
certificat autosigné (même clé, même nom, mêmes SAN). L'ancien certificat est
conservé à côté (« _avant_renouvellement_<date> »), la configuration du serveur
web est testée avant rechargement. Chaque tentative est notifiée et auditée.
"""

from __future__ import annotations

import http.client
import ipaddress
import logging
import socket
import ssl
import subprocess
import tempfile
import time
from urllib.parse import urlsplit

from odooguard.util import OdooGuardError

log = logging.getLogger("odooguard")

COMPONENT = "certificat:odoo"
LABEL = "Certificat HTTPS d'Odoo"
RENEW_EVERY = 20 * 3600  # au plus une tentative automatique toutes les 20 h
KV_RENEW = "cert_renew_last"


# ----------------------------------------------------------------- lecture
def _openssl_fields(der: bytes) -> dict:
    """Champs du certificat (openssl : présent sur toute Debian)."""
    with tempfile.NamedTemporaryFile(suffix=".der") as fh:
        fh.write(der)
        fh.flush()
        out = subprocess.run(
            ["openssl", "x509", "-inform", "DER", "-in", fh.name, "-noout", "-enddate", "-startdate",
             "-subject", "-issuer", "-fingerprint", "-sha256", "-ext", "subjectAltName",
             "-nameopt", "utf8,sep_comma_plus"],
            capture_output=True, text=True, timeout=20)
    if out.returncode != 0:
        raise OdooGuardError(f"certificat illisible : {out.stderr.strip()[:200]}", "command")
    info: dict = {"san_dns": [], "san_ip": []}
    lines = out.stdout.splitlines()
    for i, line in enumerate(lines):
        if line.startswith("notAfter="):
            info["not_after"] = ssl.cert_time_to_seconds(line.split("=", 1)[1].strip())
        elif line.startswith("notBefore="):
            info["not_before"] = ssl.cert_time_to_seconds(line.split("=", 1)[1].strip())
        elif line.startswith("subject="):
            info["subject"] = line.split("=", 1)[1].strip()
        elif line.startswith("issuer="):
            info["issuer"] = line.split("=", 1)[1].strip()
        elif "Fingerprint=" in line:
            info["sha256"] = line.split("=", 1)[1].strip()
        elif "Subject Alternative Name" in line and i + 1 < len(lines):
            for part in lines[i + 1].split(","):
                kind, _, val = part.strip().partition(":")
                if kind == "DNS":
                    info["san_dns"].append(val.strip().lower())
                elif kind == "IP Address":
                    info["san_ip"].append(val.strip())
    info["self_signed"] = info.get("subject") == info.get("issuer")
    cn = [p.split("=", 1)[1] for p in (info.get("subject") or "").split(",") if p.strip().startswith("CN=")]
    info["cn"] = cn[0] if cn else ""
    return info


def name_matches(host: str, info: dict) -> bool:
    """Nom ou adresse IP présent dans le certificat (SAN, à défaut le CN)."""
    host = host.lower().rstrip(".")
    try:
        ip = ipaddress.ip_address(host)
    except ValueError:
        ip = None
    if ip is not None:
        return any(_same_ip(ip, v) for v in info.get("san_ip", []))
    names = info.get("san_dns") or ([info["cn"].lower()] if info.get("cn") else [])
    for n in names:
        if n == host:
            return True
        if n.startswith("*.") and "." in host and host.split(".", 1)[1] == n[2:]:
            return True
    return False


def _same_ip(ip, text: str) -> bool:
    try:
        return ipaddress.ip_address(text) == ip
    except ValueError:
        return False


def probe(url: str, *, verify: bool = False, ca_file: str = "", timeout: float = 10) -> dict:
    """Connexion TLS à ``url`` : certificat présenté et sa validité."""
    parts = urlsplit(url)
    if parts.scheme != "https" or not parts.hostname:
        raise OdooGuardError(f"adresse HTTPS attendue : {url}", "usage")
    host, port = parts.hostname, parts.port or 443
    ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
    ctx.check_hostname = False
    ctx.verify_mode = ssl.CERT_NONE
    sni = None if _is_ip(host) else host
    with socket.create_connection((host, port), timeout=timeout) as sock:
        with ctx.wrap_socket(sock, server_hostname=sni) as tls:
            der = tls.getpeercert(binary_form=True)
            version = tls.version()
    if not der:
        raise OdooGuardError("aucun certificat présenté", "command")
    info = _openssl_fields(der)
    info.update(host=host, port=port, tls=version, name_ok=name_matches(host, info),
                chain_ok=None, chain_error="")
    if verify:
        vctx = ssl.create_default_context(cafile=ca_file or None)
        vctx.check_hostname = False  # le nom est contrôlé à part (message plus clair)
        try:
            with socket.create_connection((host, port), timeout=timeout) as sock:
                with vctx.wrap_socket(sock, server_hostname=sni):
                    pass
            info["chain_ok"] = True
        except ssl.SSLCertVerificationError as exc:
            info["chain_ok"] = False
            info["chain_error"] = exc.verify_message or str(exc)
    return info


def _is_ip(host: str) -> bool:
    try:
        ipaddress.ip_address(host)
        return True
    except ValueError:
        return False


def check_http(url: str, timeout: float = 8) -> dict:
    """Port HTTP d'Odoo : redirigé vers HTTPS, fermé, ou encore servi en clair."""
    parts = urlsplit(url)
    host, port = parts.hostname or "", parts.port or 80
    try:
        conn = http.client.HTTPConnection(host, port, timeout=timeout)
        conn.request("GET", parts.path or "/", headers={"User-Agent": "odooguard"})
        resp = conn.getresponse()
        location = resp.getheader("Location") or ""
        conn.close()
    except ConnectionRefusedError:
        return {"state": "closed", "message": f"port {port} fermé"}
    except (OSError, http.client.HTTPException) as exc:
        return {"state": "error", "message": f"port {port} : {exc}"[:200]}
    if 300 <= resp.status < 400 and location.lower().startswith("https://"):
        return {"state": "redirect", "message": f"port {port} redirigé vers {location[:120]}"}
    if 300 <= resp.status < 400:
        return {"state": "plain", "message": f"port {port} redirige vers {location[:120] or '?'} (pas HTTPS)"}
    return {"state": "plain", "message": f"port {port} répond en HTTP clair (code {resp.status})"}


# ----------------------------------------------------------------- évaluation
def evaluate(cfg, info: dict | None, http: dict | None, error: str = "", now: float | None = None) -> tuple[str, str]:
    """Niveau et message du composant certificat."""
    ce = cfg.certificate
    now = now or time.time()
    if error:
        return "critical", f"connexion HTTPS impossible : {error}"[:300]
    days = (info["not_after"] - now) / 86400
    problems: list[tuple[str, str]] = []
    if days <= 0:
        problems.append(("critical", f"EXPIRÉ depuis {-days:.0f} jour(s)"))
    elif days <= ce.crit_days:
        problems.append(("critical", f"expire dans {days:.0f} jour(s)"))
    elif days <= ce.warn_days:
        problems.append(("warning", f"expire dans {days:.0f} jour(s)"))
    if not info.get("name_ok"):
        names = ", ".join(info.get("san_dns", []) + info.get("san_ip", [])) or info.get("cn") or "?"
        problems.append(("warning", f"le nom « {info.get('host')} » n'est pas dans le certificat ({names})"))
    if info.get("chain_ok") is False:
        problems.append(("critical", f"chaîne refusée : {info.get('chain_error')}"))
    if http and http.get("state") == "plain":
        problems.append(("warning", f"HTTP : {http['message']}"))
    if problems:
        level = "critical" if any(lv == "critical" for lv, _ in problems) else "warning"
        return level, " ; ".join(m for _, m in problems)[:300]
    kind = "autosigné" if info.get("self_signed") else "émis par " + (info.get("issuer") or "?")[:60]
    return "ok", f"valide encore {days:.0f} jour(s) ({kind})"


def collect(cfg, history, now: float | None = None, *, renew: bool = True) -> tuple[dict, dict]:
    """Retourne (composant, données pour le tableau de bord)."""
    from odooguard.monitor import _comp
    now = now or time.time()
    ce = cfg.certificate
    url = ce.effective_url(cfg.source.host)
    http_url = ce.effective_http_url(cfg.source.host)
    data: dict = {"url": url, "http_url": http_url, "checked_at": now}
    info, error = None, ""
    try:
        info = probe(url, verify=ce.verify, ca_file=ce.ca_file)
    except Exception as exc:  # noqa: BLE001 - jamais bloquant
        error = str(exc)[:200]
    http = check_http(http_url) if http_url else None
    if renew and info and ce.auto_renew and (info["not_after"] - now) / 86400 <= ce.renew_days:
        res = auto_renew(cfg, history, now)
        if res is not None:
            data["renew"] = res
            if res.get("renewed"):
                try:
                    info = probe(url, verify=ce.verify, ca_file=ce.ca_file)
                except Exception as exc:  # noqa: BLE001
                    error = str(exc)[:200]
    level, message = evaluate(cfg, info, http, error, now)
    if info:
        data.update({k: info.get(k) for k in ("not_after", "not_before", "subject", "issuer", "cn", "san_dns",
                                              "san_ip", "self_signed", "sha256", "tls", "name_ok", "chain_ok",
                                              "chain_error")})
        data["days_left"] = round((info["not_after"] - now) / 86400, 1)
    data.update(error=error, http=http, level=level, message=message,
                last_renew=history.kv_get(KV_RENEW))
    return _comp(COMPONENT, level, LABEL, message), data


# ----------------------------------------------------------------- renouvellement
def renew(cfg, history, *, force: bool = False, auto: bool = False, days: int | None = None,
          now: float | None = None) -> dict:
    """Demande le renouvellement à l'agent du serveur Odoo, note et notifie le résultat."""
    from odooguard import notify
    from odooguard.audit import Auditor
    from odooguard.remote import Agent
    now = now or time.time()
    args = ["--force"] if force else []
    args.append(f"--days={int(days if days is not None else cfg.certificate.renew_days)}")
    try:
        res = Agent(cfg.source).call_json("cert-renew", *args, timeout=600)
        if not res:
            raise OdooGuardError("réponse vide de l'agent", "command")
        ok = True
    except Exception as exc:  # noqa: BLE001
        text = str(exc)
        if "verbe inconnu" in text:
            text = "agent du serveur Odoo trop ancien : le mettre à jour (verbe « cert-renew »)"
        res = {"renewed": False, "message": text[-400:]}
        ok = False
    res["at"] = now
    res["auto"] = auto
    res["ok"] = ok
    history.kv_put(KV_RENEW, res)
    Auditor(history, cfg.audit_log).record("cert-renew", cfg.source.host, "success" if ok else "failure",
                                           auto=auto, force=force, method=res.get("method"),
                                           renewed=res.get("renewed"), message=str(res.get("message"))[:300])
    if res.get("renewed"):
        title, level = "certificat HTTPS d'Odoo renouvelé", "ok"
    elif ok:
        title, level = "certificat HTTPS d'Odoo : rien à renouveler", "info"
    else:
        title, level = "ÉCHEC du renouvellement du certificat HTTPS d'Odoo", "critical"
    body = "\n".join(f"{k} : {v}" for k, v in (
        ("Méthode", res.get("method")), ("Fichier", res.get("file")), ("Expiration avant", res.get("before")),
        ("Expiration après", res.get("after")), ("Détail", res.get("message"))) if v)
    if not auto or not ok or res.get("renewed"):
        try:
            notify.dispatch(cfg, level, title, body, key="cert-renew", history=history, category="certificat")
        except Exception as exc:  # noqa: BLE001
            log.warning("notification du renouvellement : %s", exc)
    return res


def auto_renew(cfg, history, now: float) -> dict | None:
    """Renouvellement automatique : au plus une tentative toutes les 20 heures."""
    last = history.kv_get(KV_RENEW) or {}
    if last.get("auto") and now - float(last.get("at") or 0) < RENEW_EVERY:
        return None
    return renew(cfg, history, auto=True, now=now)
