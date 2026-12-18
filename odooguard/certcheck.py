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

import hashlib
import http.client
import ipaddress
import logging
import os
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
KV_TEST = "cert_test_last"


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


def probe(url: str, *, verify: bool = False, ca_file: str = "", timeout: float = 10,
          connect: str | None = None) -> dict:
    """Connexion TLS à ``url`` (ou à ``connect`` sous le nom de ``url``) : certificat présenté."""
    parts = urlsplit(url)
    if parts.scheme != "https" or not parts.hostname:
        raise OdooGuardError(f"adresse HTTPS attendue : {url}", "usage")
    host, port = parts.hostname, parts.port or 443
    ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
    ctx.check_hostname = False
    ctx.verify_mode = ssl.CERT_NONE
    sni = None if _is_ip(host) else host
    addr = connect or host
    with socket.create_connection((addr, port), timeout=timeout) as sock:
        with ctx.wrap_socket(sock, server_hostname=sni) as tls:
            der = tls.getpeercert(binary_form=True)
            version = tls.version()
    if not der:
        raise OdooGuardError("aucun certificat présenté", "command")
    info = _openssl_fields(der)
    info.update(host=host, port=port, connect=addr, tls=version, name_ok=name_matches(host, info),
                chain_ok=None, chain_error="")
    if verify:
        vctx = ssl.create_default_context(cafile=ca_file or None)
        vctx.check_hostname = False  # le nom est contrôlé à part (message plus clair)
        try:
            with socket.create_connection((addr, port), timeout=timeout) as sock:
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
def evaluate(cfg, info: dict | None, http: dict | None, error: str = "", now: float | None = None,
             agent: dict | None = None, test: dict | None = None) -> tuple[str, str]:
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
    by_ip = not cfg.certificate.domain and _is_ip(str(info.get("host") or ""))
    if not info.get("name_ok") and not by_ip:  # par l'adresse IP : pas de nom à vérifier
        names = ", ".join(info.get("san_dns", []) + info.get("san_ip", [])) or info.get("cn") or "?"
        problems.append(("warning", f"le nom « {info.get('host')} » n'est pas dans le certificat ({names})"))
    if info.get("chain_ok") is False:
        problems.append(("critical", f"chaîne refusée : {info.get('chain_error')}"))
    if http and http.get("state") == "plain":
        problems.append(("warning", f"HTTP : {http['message']}"))
    if agent:
        if agent.get("method") == "certbot" and agent.get("authenticator") == "manual" and not agent.get("manual_hook"):
            problems.append(("warning", "renouvellement automatique impossible : validation DNS manuelle "
                                        "(passer à la validation DNS Cloudflare)"))
        mode = str(agent.get("credentials_mode") or "")
        if mode == "absent":
            problems.append(("warning", f"identifiants Cloudflare introuvables ({agent.get('credentials')}) : "
                                        "le renouvellement échouera"))
        elif len(mode) >= 3 and mode.isdigit() and mode[-2:] != "00":
            problems.append(("warning", f"identifiants Cloudflare lisibles par d'autres comptes "
                                        f"({agent.get('credentials')}, droits {mode} : chmod 600)"))
        disk = agent.get("not_after_ts")
        if disk and disk - info["not_after"] > 86400:
            problems.append(("warning", "certificat renouvelé sur le serveur mais pas encore servi "
                                        "(serveur web à recharger : bouton « Renouveler »)"))
    if test and test.get("ok") is False and agent and agent.get("method") == "certbot":
        problems.append(("warning", "essai à blanc du renouvellement en échec (jeton Cloudflare expiré ou "
                                    "révoqué ?) : " + str(test.get("message") or "")[:120]))
    if problems:
        level = "critical" if any(lv == "critical" for lv, _ in problems) else "warning"
        return level, " ; ".join(m for _, m in problems)[:300]
    kind = "autosigné" if info.get("self_signed") else "émis par " + (info.get("issuer") or "?")[:60]
    return "ok", f"valide encore {days:.0f} jour(s) ({kind})"


def agent_status(cfg) -> dict:
    """État vu du serveur Odoo (verbe cert-status) : certificat du domaine supervisé."""
    from odooguard.remote import Agent
    st = Agent(cfg.source).call_json("cert-status", timeout=60)
    cert = pick(cfg, st)
    out = {k: st.get(k) for k in ("web", "certbot", "timer", "deploy_hook")}
    if "certs" not in st:  # agent d'avant la gestion de plusieurs certificats
        out["outdated"] = True
    if cert:
        out.update(cert)
        try:
            out["not_after_ts"] = ssl.cert_time_to_seconds(cert.get("not_after") or "")
        except ValueError:
            pass
    else:
        out["missing"] = True
    return out


def pick(cfg, st: dict) -> dict | None:
    """Certificat du domaine supervisé parmi ceux du serveur web (le seul s'il n'y en a qu'un)."""
    certs = st.get("certs")
    if certs is None:  # agent d'avant la gestion de plusieurs certificats
        certs = [st] if st.get("found") else []
    domain = cfg.certificate.domain
    if not domain:
        return certs[0] if len(certs) == 1 else None
    for c in certs:
        if name_matches(domain, {"san_dns": (c.get("names") or "").lower().split(), "san_ip": []}):
            return c
    return None


def collect(cfg, history, now: float | None = None, *, renew: bool = True) -> tuple[dict, dict]:
    """Retourne (composant, données pour le tableau de bord)."""
    from odooguard.monitor import _comp
    now = now or time.time()
    ce = cfg.certificate
    url = ce.effective_url(cfg.source.host)
    connect = ce.connect_host(cfg.source.host)
    http_url = ce.effective_http_url(cfg.source.host)
    data: dict = {"url": url, "domain": ce.domain, "connect": connect, "http_url": http_url, "checked_at": now}
    info, error = None, ""

    def look():
        return probe(url, verify=ce.verify, ca_file=ce.ca_file, connect=connect)
    try:
        info = look()
    except Exception as exc:  # noqa: BLE001 - jamais bloquant
        error = str(exc)[:200]
    http = check_http(http_url) if http_url else None
    agent = None
    try:
        agent = agent_status(cfg)
    except Exception as exc:  # noqa: BLE001 - agent ancien ou injoignable : contrôle réseau seul
        data["agent_error"] = _agent_error(exc, "cert-status")[:200]
    test = history.kv_get(KV_TEST)
    if (renew and agent and agent.get("method") == "certbot" and ce.test_days
            and now - float((test or {}).get("at") or 0) >= ce.test_days * 86400):
        test = test_renew(cfg, history, auto=True)  # jeton Cloudflare toujours valable ?
    if renew and info and ce.auto_renew and (info["not_after"] - now) / 86400 <= ce.renew_days:
        res = auto_renew(cfg, history, now, agent=agent)
        if res is not None:
            data["renew"] = res
            if res.get("renewed") or res.get("ok"):
                try:
                    info = look()
                except Exception as exc:  # noqa: BLE001
                    error = str(exc)[:200]
    level, message = evaluate(cfg, info, http, error, now, agent, test)
    if info:
        data.update({k: info.get(k) for k in ("not_after", "not_before", "subject", "issuer", "cn", "san_dns",
                                              "san_ip", "self_signed", "sha256", "tls", "name_ok", "chain_ok",
                                              "chain_error", "host")})
        data["days_left"] = round((info["not_after"] - now) / 86400, 1)
    data.update(error=error, http=http, level=level, message=message, agent=agent,
                last_renew=history.kv_get(KV_RENEW), last_test=test)
    return _comp(COMPONENT, level, LABEL, message), data


# ----------------------------------------------------------------- renouvellement
def _agent_error(exc: Exception, verb: str) -> str:
    text = str(exc)
    if "verbe inconnu" in text:
        return f"agent du serveur Odoo trop ancien : le mettre à jour (verbe « {verb} »)"
    return text[-400:]


def _cert_args(cfg, st: dict | None) -> list[str]:
    cert = pick(cfg, st) if st and "certs" in st else (st if st and st.get("id") else None)
    return [f"--cert={cert['id']}"] if cert and cert.get("id") else []


def renew(cfg, history, *, force: bool = False, auto: bool = False, days: int | None = None,
          now: float | None = None) -> dict:
    """Renouvelle le certificat supervisé (agent, ou API Cloudflare), note et notifie le résultat."""
    from odooguard.remote import Agent
    now = now or time.time()
    days = int(days if days is not None else cfg.certificate.renew_days)
    agent = Agent(cfg.source)
    verb = "cert-status"
    try:
        st = agent.call_json("cert-status", timeout=120)
        cert = pick(cfg, st)
        if cfg.certificate.domain and not cert:
            raise OdooGuardError(f"aucun certificat du serveur web ne porte le nom {cfg.certificate.domain}", "usage")
        if (cert or st).get("method") == "cloudflare":
            verb = "cert-csr"
            res = cloudflare_renew(cfg, agent, cert or st, force=force, days=days, now=now)
        else:
            verb = "cert-renew"
            res = agent.call_json("cert-renew", *_cert_args(cfg, st), *(["--force"] if force else []),
                                  f"--days={days}", timeout=900)
        if not res:
            raise OdooGuardError("réponse vide de l'agent", "command")
        ok = res.get("ok", True) is not False and not res.get("errors")
        if not ok and not res.get("message"):
            res["message"] = " ; ".join(res.get("errors") or [])
    except Exception as exc:  # noqa: BLE001
        res, ok = {"renewed": False, "message": _agent_error(exc, verb)}, False
    return _finish(cfg, history, res, ok, action="cert-renew", auto=auto, force=force, now=now)


def test_renew(cfg, history, *, auto: bool = False) -> dict:
    """Essai à blanc du renouvellement certbot (serveur de test de Let's Encrypt)."""
    from odooguard.remote import Agent
    agent = Agent(cfg.source)
    try:
        st = agent.call_json("cert-status", timeout=120)
        res = agent.call_json("cert-test", *_cert_args(cfg, st), timeout=900)
    except Exception as exc:  # noqa: BLE001
        res = {"ok": False, "message": _agent_error(exc, "cert-test")}
    res = {**res, "at": time.time(), "auto": auto}
    history.kv_put(KV_TEST, res)
    return res


def dns_cloudflare(cfg, history, token: str) -> dict:
    """Validation certbot par l'API DNS Cloudflare : jeton transmis à l'agent, certificat redemandé."""
    from odooguard.remote import Agent
    agent = Agent(cfg.source)
    try:
        st = agent.call_json("cert-status", timeout=120)
        with tempfile.TemporaryFile() as fh:
            fh.write((token.strip() + "\n").encode())
            fh.seek(0)
            out = agent.stream_in("cert-dns-cloudflare", *_cert_args(cfg, st), source=fh)
        import json
        lines = [ln for ln in out.stdout.splitlines() if ln.startswith("{")]
        res = json.loads(lines[-1]) if lines else {"message": "réponse vide de l'agent"}
        ok = bool(lines) and res.get("ok", True) is not False and not res.get("errors")
    except Exception as exc:  # noqa: BLE001
        res, ok = {"renewed": False, "message": _agent_error(exc, "cert-dns-cloudflare")}, False
    return _finish(cfg, history, res, ok, action="cert-dns-cloudflare")


def _finish(cfg, history, res: dict, ok: bool, *, action: str, auto: bool = False, force: bool = False,
            now: float | None = None) -> dict:
    """Note (historique, audit) et notifie le résultat d'un renouvellement ou d'une installation."""
    from odooguard import notify
    from odooguard.audit import Auditor
    res = {**res, "at": now or time.time(), "auto": auto, "ok": ok}
    history.kv_put(KV_RENEW, res)
    Auditor(history, cfg.audit_log).record(action, cfg.source.host, "success" if ok else "failure",
                                           auto=auto, force=force, method=res.get("method"),
                                           renewed=res.get("renewed"), message=str(res.get("message"))[:300])
    if res.get("renewed"):
        title, level = "certificat HTTPS d'Odoo renouvelé", "ok"
    elif ok:
        title, level = "certificat HTTPS d'Odoo : rien à renouveler", "info"
    else:
        title, level = "ÉCHEC du renouvellement du certificat HTTPS d'Odoo", "critical"
    body = "\n".join(f"{k} : {v}" for k, v in (
        ("Méthode", res.get("method")), ("Fichier", res.get("file")), ("Noms", " ".join(res.get("hostnames") or [])),
        ("Expiration avant", res.get("before")), ("Expiration après", res.get("after")),
        ("Détail", res.get("message"))) if v)
    if not auto or not ok or res.get("renewed"):
        try:
            notify.dispatch(cfg, level, title, body, key="cert-renew", history=history, category="certificat")
        except Exception as exc:  # noqa: BLE001
            log.warning("notification du renouvellement : %s", exc)
    return res


# ----------------------------------------------------------------- Cloudflare (Origin CA)
CF_VALIDITY = (7, 30, 90, 365, 730, 1095, 5475)
KV_CSR = "cert_csr"


def cloudflare_token(cfg) -> str:
    try:
        with open(cfg.certificate.cloudflare_token_file, encoding="utf-8") as fh:
            return fh.read().strip()
    except OSError:
        return ""


def cloudflare_issue(cfg, token: str, csr: str, hostnames: list[str]) -> tuple[str, dict]:
    """Demande un certificat d'origine à Cloudflare (POST /certificates) ; renvoie (PEM, résultat)."""
    import json
    import urllib.error
    import urllib.request
    ce = cfg.certificate
    body = json.dumps({"hostnames": hostnames, "requested_validity": ce.cloudflare_validity,
                       "request_type": "origin-rsa", "csr": csr}).encode()
    headers = {"Content-Type": "application/json", "User-Agent": "odooguard"}
    if ce.cloudflare_auth == "origin_ca_key":
        headers["X-Auth-User-Service-Key"] = token
    else:
        headers["Authorization"] = f"Bearer {token}"
    proxy = ce.https_proxy or cfg.alerts.https_proxy
    opener = urllib.request.build_opener(*([urllib.request.ProxyHandler({"https": proxy})] if proxy else []))
    req = urllib.request.Request(ce.cloudflare_api.rstrip("/") + "/certificates", data=body, headers=headers,
                                 method="POST")
    try:
        with opener.open(req, timeout=60) as resp:
            payload = json.loads(resp.read().decode() or "{}")
    except urllib.error.HTTPError as exc:  # le jeton ne figure jamais dans le message
        try:
            payload = json.loads(exc.read().decode() or "{}")
        except ValueError:
            payload = {}
        errs = "; ".join(f"{e.get('code')} {e.get('message')}" for e in payload.get("errors") or [])
        hint = " (jeton refusé : droit « Zone - SSL and Certificates - Edit » requis)" if exc.code in (401, 403) else ""
        raise OdooGuardError(f"API Cloudflare : HTTP {exc.code} {errs}{hint}"[:400], "command") from None
    except (OSError, ValueError) as exc:
        raise OdooGuardError(f"API Cloudflare injoignable : {exc}"[:300], "command") from None
    result = payload.get("result") or {}
    pem = result.get("certificate") or ""
    if not payload.get("success") or "BEGIN CERTIFICATE" not in pem:
        errs = "; ".join(f"{e.get('code')} {e.get('message')}" for e in payload.get("errors") or [])
        raise OdooGuardError(f"API Cloudflare : demande refusée {errs}"[:400], "command")
    return pem, result


def install_pem(cfg, cert_pem: str, key_pem: str = "", cert_id: str = "") -> dict:
    """Envoie le certificat (et la clé si fournie) à l'agent : vérification, copie, rechargement."""
    from odooguard.remote import Agent
    if not cert_id:
        cert_id = (_cert_args(cfg, Agent(cfg.source).call_json("cert-status", timeout=120)) or ["="])[0].split("=", 1)[1]
    data = cert_pem.strip() + "\n" + (key_pem.strip() + "\n" if key_pem else "")
    with tempfile.TemporaryFile() as fh:
        fh.write(data.encode())
        fh.seek(0)
        out = Agent(cfg.source).stream_in("cert-install", *([f"--cert={cert_id}"] if cert_id else []),
                                          *(["--with-key"] if key_pem else []), source=fh)
    import json
    lines = [ln for ln in out.stdout.splitlines() if ln.startswith("{")]
    if not lines:
        raise OdooGuardError("réponse vide de l'agent (cert-install)", "command")
    return json.loads(lines[-1])


def cloudflare_renew(cfg, agent, st: dict, *, force: bool, days: int, now: float) -> dict:
    """Nouvelle clé et demande sur le serveur Odoo, certificat émis par Cloudflare, installation."""
    left = (ssl.cert_time_to_seconds(st["not_after"]) - now) / 86400 if st.get("not_after") else 0
    if not force and left > days:
        return {"renewed": False, "method": "cloudflare", "file": st.get("file"), "before": st.get("not_after"),
                "message": f"pas encore à renouveler (expire dans {left:.0f} jours, seuil {days})"}
    token = cloudflare_token(cfg)
    if not token:
        raise OdooGuardError("certificat Cloudflare : jeton d'API non configuré (Réglages → Surveillance, "
                             "carte Certificat), ou renouveler à la main (demande CSR puis certificat collé)", "usage")
    csr = agent.call_json("cert-csr", *([f"--cert={st['id']}"] if st.get("id") else []), timeout=120)
    hostnames = cfg.certificate.cloudflare_hostnames or (csr.get("names") or "").split()
    if not hostnames or not csr.get("csr"):
        raise OdooGuardError("demande de certificat (CSR) vide", "command")
    pem, meta = cloudflare_issue(cfg, token, csr["csr"], hostnames)
    res = install_pem(cfg, pem, cert_id=st.get("id") or "")
    res.update(method="cloudflare", hostnames=hostnames, cloudflare_id=meta.get("id"),
               cloudflare_expires=meta.get("expires_on"))
    return res


def request_csr(cfg, history) -> dict:
    """Renouvellement à la main : nouvelle clé gardée sur le serveur Odoo et demande (CSR) à copier."""
    from odooguard.remote import Agent
    try:
        agent = Agent(cfg.source)
        csr = agent.call_json("cert-csr", *_cert_args(cfg, agent.call_json("cert-status", timeout=120)), timeout=120)
    except Exception as exc:  # noqa: BLE001
        raise OdooGuardError(_agent_error(exc, "cert-csr"), "command") from None
    if not csr.get("csr"):
        raise OdooGuardError("demande de certificat (CSR) vide", "command")
    data = {"csr": csr["csr"], "names": csr.get("names", ""), "at": time.time()}
    history.kv_put(KV_CSR, data)
    return {**data, "message": f"demande créée pour {data['names']} : la copier dans Cloudflare "
                               "(SSL/TLS → Serveur d'origine → Créer un certificat → « Utiliser ma clé privée et ma CSR »)"}


def install_manual(cfg, history, cert_pem: str, key_pem: str = "") -> dict:
    """Certificat collé dans le tableau de bord (et sa clé si elle a été générée par Cloudflare)."""
    try:
        res = install_pem(cfg, cert_pem, key_pem)
        ok = True
    except Exception as exc:  # noqa: BLE001
        res, ok = {"renewed": False, "message": _agent_error(exc, "cert-install")}, False
    res = _finish(cfg, history, res, ok, action="cert-install")
    if ok and res.get("new_key") and not key_pem:
        history.kv_put(KV_CSR, None)  # demande consommée
    return res


def auto_renew(cfg, history, now: float, agent: dict | None = None) -> dict | None:
    """Renouvellement automatique : au plus une tentative toutes les 20 heures."""
    last = history.kv_get(KV_RENEW) or {}
    if last.get("auto") and now - float(last.get("at") or 0) < RENEW_EVERY:
        return None
    return renew(cfg, history, auto=True, now=now)


# ------------------------------------------------------------------ certificat d'OdooGuard lui-même
SELF_COMPONENT = "certificat:odooguard"
SELF_LABEL = "Certificat HTTPS d'OdooGuard"


def _timer_active(unit: str) -> str:
    try:
        r = subprocess.run(["systemctl", "is-active", unit], capture_output=True, text=True, timeout=10)
        return r.stdout.strip() or "inconnu"
    except Exception:  # noqa: BLE001
        return "inconnu"


WEBCERT_HELPER = "/usr/local/sbin/odooguard-webcert-helper"
KV_SELF_RENEW = "webcert_renew_last"
KV_SELF_TEST = "webcert_test_last"


def webcert_helper(*args: str, input: str | None = None, timeout: float = 900) -> dict:
    """odooguard-webcert-helper (root par sudo, liste blanche) ; renvoie son JSON."""
    import json
    from odooguard.util import run
    res = run(["sudo", "-n", WEBCERT_HELPER, *args], check=False, input=input, timeout=timeout)
    lines = [ln for ln in res.stdout.splitlines() if ln.startswith("{")]
    data = json.loads(lines[-1]) if lines else {}
    if res.returncode != 0 or not data.get("ok"):
        raise OdooGuardError("certificat d'OdooGuard : " + (data.get("error") or (res.stderr or res.stdout)[-300:]
                                                           or "programme d'assistance absent (install-phase3.sh)"),
                             "command")
    return data


def _self_record(history, key: str, action: str, res: dict, auto: bool, ok: bool) -> dict:
    entry = {"at": time.time(), "auto": auto, "ok": ok, "message": str(res.get("message") or res.get("error") or "")[:400],
             "renewed": bool(res.get("renewed"))}
    if history is not None:
        history.kv_put(key, entry)
        history.audit(action, "odooguard", "success" if ok else "failure",
                      {"auto": auto, "message": entry["message"]})
    return entry


def self_renew(cfg, history, *, force: bool = False, auto: bool = False) -> dict:
    try:
        res = webcert_helper("renew", *(["--force"] if force else []))
    except OdooGuardError as exc:
        _self_record(history, KV_SELF_RENEW, "webcert-renew", {"message": str(exc)}, auto, False)
        raise
    _self_record(history, KV_SELF_RENEW, "webcert-renew", res, auto, True)
    return {"ok": True, **res}


def self_test(cfg, history, *, auto: bool = False) -> dict:
    try:
        res = webcert_helper("test")
    except OdooGuardError as exc:
        res = {"passed": False, "message": str(exc)}
    entry = _self_record(history, KV_SELF_TEST, "webcert-test", res, auto, bool(res.get("passed")))
    return {"ok": True, "passed": entry["ok"], "message": entry["message"]}


def self_token(cfg, history, token: str) -> dict:
    res = webcert_helper("token", input=token, timeout=60)
    if history is not None:
        history.audit("webcert-token", "odooguard", "success", {})
    test = self_test(cfg, history)
    return {"ok": True, "message": res.get("message", "jeton enregistré") + " ; " + test["message"]}


def self_obtain(cfg, history, domain: str, token: str) -> dict:
    res = webcert_helper("obtain", domain, input=token or "", timeout=900)
    _self_record(history, KV_SELF_RENEW, "webcert-obtain", res, False, True)
    return {"ok": True, **res}


def self_cert(cfg, now: float | None = None, history=None, *, auto_test: bool = False) -> tuple[dict, dict] | None:
    """Certificat servi par le tableau de bord (fichier local). None s'il n'y en a pas
    (tableau de bord en HTTP). Let's Encrypt : le minuteur certbot doit être actif, et
    un essai à blanc a lieu tous les test_days jours (auto_test)."""
    now = now or time.time()
    path = cfg.web.certfile
    if not path or not os.path.exists(path):
        return None
    ce = cfg.certificate
    try:
        pem = open(path, encoding="ascii", errors="replace").read()
        der = ssl.PEM_cert_to_DER_cert(pem[:pem.index("-----END CERTIFICATE-----") + 25])
        info = _openssl_fields(der)
    except Exception as exc:  # noqa: BLE001
        comp = {"name": SELF_COMPONENT, "level": "warning", "label": SELF_LABEL, "group": "monitor",
                "message": f"certificat illisible ({path}) : {exc}"[:300]}
        return comp, {"path": path, "error": str(exc)[:300]}
    days = (info["not_after"] - now) / 86400
    issuer = info.get("issuer") or ""
    le = "let's encrypt" in issuer.lower()
    timer = _timer_active("certbot.timer") if le else None
    data = {"path": path, "days_left": round(days, 1), "not_after": info["not_after"],
            "subject": info.get("subject"), "issuer": issuer, "names": info.get("san_dns") or [],
            "ips": info.get("san_ip") or [], "self_signed": info.get("self_signed"),
            "letsencrypt": le, "timer": timer, "sha1": hashlib.sha1(der).hexdigest().upper()}
    level, msg = "ok", f"expire dans {days:.0f} jour(s)"
    if days <= 0:
        level, msg = "critical", "certificat EXPIRÉ : le tableau de bord et les scripts Windows sont refusés"
    elif days <= ce.crit_days:
        level, msg = "critical", f"expire dans {days:.0f} jour(s)"
    elif days <= ce.warn_days:
        level, msg = "warning", f"expire dans {days:.0f} jour(s)"
    worse = lambda a, b: max(a, b, key=lambda x: ("ok", "warning", "critical").index(x))  # noqa: E731
    if history is not None:
        if le and auto_test and ce.test_days > 0:
            last = history.kv_get(KV_SELF_TEST) or {}
            if now - float(last.get("at") or 0) >= ce.test_days * 86400:
                self_test(cfg, history, auto=True)
        # Secours : certbot.timer renouvelle à 30 jours ; si le certificat atteint renew_days
        # sans l'avoir été (minuteur arrêté, échec), OdooGuard relance le renouvellement
        # (au plus une tentative toutes les 20 h).
        if le and auto_test and ce.auto_renew and days <= ce.renew_days:
            last = history.kv_get(KV_SELF_RENEW) or {}
            if now - float(last.get("at") or 0) >= RENEW_EVERY:
                try:
                    self_renew(cfg, history, auto=True)
                except OdooGuardError as exc:
                    log.warning("renouvellement automatique du certificat d'OdooGuard : %s", exc)
        data["last_renew"] = history.kv_get(KV_SELF_RENEW)
        data["last_test"] = history.kv_get(KV_SELF_TEST)
    if le and timer != "active":
        level = worse(level, "warning")
        msg += f" ; renouvellement automatique arrêté (certbot.timer : {timer})"
    elif le:
        msg += ", renouvellement automatique par certbot"
    lr = data.get("last_renew") or {}
    if le and lr and not lr.get("ok") and days <= ce.renew_days:
        level = worse(level, "warning")
        msg += " ; dernier renouvellement en échec : " + str(lr.get("message"))[:200]
    lt = data.get("last_test") or {}
    if le and lt and not lt.get("ok"):
        level = worse(level, "warning")
        msg += " ; dernier essai à blanc en échec : " + str(lt.get("message"))[:200]
    elif info.get("self_signed"):
        msg += " (autosigné)"
    comp = {"name": SELF_COMPONENT, "level": level, "label": SELF_LABEL, "group": "monitor",
            "message": msg, "days_left": data["days_left"]}
    data.update(level=level, message=msg, checked_at=now)
    return comp, data
