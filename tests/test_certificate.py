"""Certificat HTTPS d'Odoo : contrôle TLS, redirection du port HTTP, renouvellement."""
import http.server
import json
import os
import sys
import re
import shutil
import ssl
import subprocess
import threading
import time

import pytest

from odooguard import certcheck, notify, settings
from odooguard import config as config_mod
from odooguard.history import History
from odooguard.util import OdooGuardError
from test_monitor import web  # noqa: F401 - fixture du tableau de bord

pytestmark = pytest.mark.skipif(shutil.which("openssl") is None, reason="openssl absent")


def make_cert(tmp_path, days=5, san="DNS:localhost,IP:127.0.0.1"):
    crt, key = tmp_path / "c.pem", tmp_path / "k.pem"
    subprocess.run(["openssl", "req", "-x509", "-newkey", "rsa:2048", "-nodes", "-keyout", str(key), "-out", str(crt),
                    "-days", str(days), "-subj", "/O=LNHC/CN=localhost", "-addext", f"subjectAltName={san}"],
                   check=True, capture_output=True)
    return str(crt), str(key)


class _Handler(http.server.BaseHTTPRequestHandler):
    location = ""

    def do_GET(self):  # noqa: N802
        if self.location:
            self.send_response(301)
            self.send_header("Location", self.location)
        else:
            self.send_response(200)
        self.end_headers()

    def log_message(self, *a):
        pass


def serve(handler, tls=None):
    srv = http.server.HTTPServer(("127.0.0.1", 0), handler)
    srv.handle_error = lambda *a: None  # connexions TLS fermées sans requête (sondes)
    if tls:
        ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
        ctx.load_cert_chain(*tls)
        srv.socket = ctx.wrap_socket(srv.socket, server_side=True)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    return srv


@pytest.fixture
def https(tmp_path):
    crt, key = make_cert(tmp_path)
    srv = serve(_Handler, (crt, key))
    yield f"https://127.0.0.1:{srv.server_address[1]}/", crt
    srv.shutdown()


def test_probe_self_signed(https, cfg):
    url, crt = https
    info = certcheck.probe(url)
    assert info["self_signed"] and info["name_ok"] and info["chain_ok"] is None
    assert "127.0.0.1" in info["san_ip"] and "localhost" in info["san_dns"]
    assert 4 < (info["not_after"] - time.time()) / 86400 <= 5
    assert info["sha256"] and info["tls"].startswith("TLS")
    level, msg = certcheck.evaluate(cfg, info, None)
    assert level == "critical" and "expire dans" in msg       # 5 jours < 7 (crit_days)
    # Chaîne : refusée sans l'autorité, acceptée avec le certificat comme autorité
    assert certcheck.probe(url, verify=True)["chain_ok"] is False
    assert certcheck.probe(url, verify=True, ca_file=crt)["chain_ok"] is True


def test_evaluate_levels(cfg):
    now = time.time()
    base = {"name_ok": True, "chain_ok": None, "self_signed": True, "host": "odoo", "issuer": "x"}
    assert certcheck.evaluate(cfg, {**base, "not_after": now + 90 * 86400}, None, now=now)[0] == "ok"
    assert certcheck.evaluate(cfg, {**base, "not_after": now + 15 * 86400}, None, now=now)[0] == "warning"
    lv, msg = certcheck.evaluate(cfg, {**base, "not_after": now - 86400}, None, now=now)
    assert lv == "critical" and "EXPIRÉ" in msg
    lv, msg = certcheck.evaluate(cfg, {**base, "not_after": now + 90 * 86400, "name_ok": False, "san_dns": ["a"]},
                                 {"state": "plain", "message": "port 8069 répond en HTTP clair (code 200)"}, now=now)
    assert lv == "warning" and "n'est pas dans le certificat" in msg and "HTTP clair" in msg
    assert certcheck.evaluate(cfg, None, None, "refusée", now=now)[0] == "critical"


def test_name_matches():
    info = {"san_dns": ["*.lnhc.local", "odoo.lnhc.local"], "san_ip": ["192.168.8.80"], "cn": "x"}
    assert certcheck.name_matches("odoo.lnhc.local", info)
    assert certcheck.name_matches("erp.lnhc.local", info)
    assert not certcheck.name_matches("a.b.lnhc.local", info)
    assert certcheck.name_matches("192.168.8.80", info)
    assert not certcheck.name_matches("192.168.8.81", info)
    assert certcheck.name_matches("odoo", {"san_dns": [], "san_ip": [], "cn": "odoo"})


def test_check_http_redirect_plain_closed():
    class Redirect(_Handler):
        location = "https://odoo.lnhc.local/web"
    r = serve(Redirect)
    p = serve(_Handler)
    try:
        assert certcheck.check_http(f"http://127.0.0.1:{r.server_address[1]}/")["state"] == "redirect"
        assert certcheck.check_http(f"http://127.0.0.1:{p.server_address[1]}/")["state"] == "plain"
    finally:
        r.shutdown()
        p.shutdown()
    port = p.server_address[1]
    p.server_close()
    assert certcheck.check_http(f"http://127.0.0.1:{port}/")["state"] == "closed"


def test_collect_auto_renew_once(https, cfg, monkeypatch):
    url, _ = https
    cfg.certificate.enabled, cfg.certificate.url, cfg.certificate.http_url = True, url, "-"
    calls = []
    monkeypatch.setattr("odooguard.remote.Agent.call_json",
                        lambda self, verb, *a, **k: calls.append((verb, a)) or
                        {"renewed": False, "method": "selfsigned", "message": "pas encore à renouveler"})
    sent = []
    monkeypatch.setattr(notify, "dispatch", lambda *a, **k: sent.append(k.get("category")) or {})
    hist = History(cfg.history_db)
    comp, data = certcheck.collect(cfg, hist)
    assert comp["name"] == "certificat:odoo" and comp["level"] == "critical"
    assert data["days_left"] <= 5 and data["renew"]["method"] == "selfsigned"
    assert calls == [("cert-status", ()), ("cert-status", ()), ("cert-renew", ("--days=30",))]
    certcheck.collect(cfg, hist)
    assert [c for c in calls if c[0] == "cert-renew"] == [("cert-renew", ("--days=30",))]  # au plus toutes les 20 h
    assert sent == []                           # rien renouvelé, sans erreur : pas de message
    assert hist.audit_recent(5)[0]["action"] == "cert-renew"
    # Échec : notifié (catégorie certificat)
    monkeypatch.setattr("odooguard.remote.Agent.call_json",
                        lambda self, *a, **k: (_ for _ in ()).throw(OdooGuardError("verbe inconnu : cert-renew")))
    res = certcheck.renew(cfg, hist)
    assert not res["ok"] and "trop ancien" in res["message"] and sent == ["certificat"]
    assert notify.category_of("certificat:odoo") == "certificat"


def test_settings_validation_and_save(cfg):
    v = settings.validate_certificate({"enabled": True, "url": "https://odoo.lnhc.local/", "http_url": "-",
                                       "warn_days": "30", "crit_days": "10", "renew_days": "35",
                                       "auto_renew": True})
    assert v["url"] == "https://odoo.lnhc.local/" and v["renew_days"] == 35
    for bad in ({"url": "http://x/"}, {"url": "https://x/\"><script>"}, {"warn_days": "5", "crit_days": "9"},
                {"http_url": "ftp://x"}, {"ca_file": "relatif.pem"}):
        with pytest.raises(OdooGuardError):
            settings.validate_certificate({"warn_days": "21", "crit_days": "7", "renew_days": "30", **bad})
    settings.job_certificate_save(cfg, {**v, "warn_days": 30, "crit_days": 10, "renew_days": 35})
    c = config_mod.load(cfg.path)
    assert c.certificate.url == "https://odoo.lnhc.local/" and c.certificate.warn_days == 30
    assert c.certificate.effective_http_url("h") == "" and c.certificate.auto_renew
    assert c.certificate.effective_url("192.168.8.80") == "https://odoo.lnhc.local/"
    assert config_mod.CertificateSettings().effective_http_url("192.168.8.80") == "http://192.168.8.80:8069/"


def test_surveillance_certificate_page(web, cfg):
    client, hist = web
    st = {"generated_at": time.time(), "overall": "ok", "rpo": {}, "components": [],
          "monitor": {"collected_at": time.time(), "storage": [], "services": [], "failed_units": {},
                      "certificate": {"checked_at": time.time(), "url": "https://192.168.8.80/", "connect": "192.168.8.80", "level": "warning",
                                      "message": "expire dans 12 jour(s)", "not_after": time.time() + 12 * 86400,
                                      "days_left": 12.0, "subject": "CN=odoo<b>", "issuer": "CN=odoo<b>",
                                      "self_signed": True, "san_dns": ["odoo"], "san_ip": [], "name_ok": False,
                                      "tls": "TLSv1.3", "chain_ok": None,
                                      "http": {"state": "redirect", "message": "port 8069 redirigé vers https://x/"},
                                      "last_renew": {"at": time.time(), "auto": True, "ok": False,
                                                     "message": "certbot : erreur"}}}}
    with open(cfg.status_file, "w") as fh:
        json.dump(st, fh)
    html = client("lea").get("/certificat").text
    assert "Certificat HTTPS d'Odoo" in html and "expire dans 12 jour(s)" in html
    assert "CN=odoo&lt;b&gt;" in html and "autosigné" in html and "n'y figure pas" in html
    assert "Renouveler maintenant</button>" not in html             # lecteur
    dash = client("lea").get("/").text
    assert "Certificat HTTPS" in dash and "12 j" in dash and 'href="/certificat"' in dash
    assert client("lea").post("/certificat/renouveler", data={}).status_code in (400, 403)
    ada = client("ada")
    page = ada.get("/certificat").text
    assert "Renouveler maintenant</button>" in page and "hx-confirm=" in page
    tok = re.search(r'name="csrf" value="([^"]+)"', page).group(1)
    r = ada.post("/certificat/renouveler", data={"csrf": tok, "force": "on"}, follow_redirects=False)
    assert r.status_code == 303 and hist.jobs_recent(1)[0]["kind"] == "cert-renew"
    assert json.loads(hist.jobs_recent(1)[0]["params"]) == {"force": True}
    r = ada.post("/certificat/save", data={"csrf": tok, "enabled": "on", "url": "https://odoo.lnhc.local/",
                                                    "http_url": "", "warn_days": "21", "crit_days": "7",
                                                    "renew_days": "30", "auto_renew": "on"}, follow_redirects=False)
    assert r.status_code == 303 and hist.jobs_recent(1)[0]["kind"] == "certificate-save"
    r = ada.post("/certificat/save", data={"csrf": tok, "url": "http://x/", "warn_days": "21",
                                                    "crit_days": "7", "renew_days": "30"})
    assert r.status_code == 200 and "adresse HTTPS d&#39;Odoo" in r.text


# ------------------------------------------------------------------ Cloudflare
PEM = "-----BEGIN CERTIFICATE-----\nMIIBszCCAVmgAwIBAgIUQ==\n-----END CERTIFICATE-----"


class _CF(http.server.BaseHTTPRequestHandler):
    seen: list = []
    status = 200

    def do_POST(self):  # noqa: N802
        body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
        _CF.seen.append((self.path, dict(self.headers), body))
        if self.status == 200:
            out = {"success": True, "errors": [], "result": {"id": "42", "certificate": PEM,
                                                              "expires_on": "2041-12-12", "hostnames": body["hostnames"]}}
        else:
            out = {"success": False, "errors": [{"code": 10000, "message": "Authentication error"}]}
        data = json.dumps(out).encode()
        self.send_response(self.status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def log_message(self, *a):
        pass


@pytest.fixture
def cf_api(cfg):
    _CF.seen, _CF.status = [], 200
    srv = serve(_CF)
    cfg.certificate.cloudflare_api = f"http://127.0.0.1:{srv.server_address[1]}/client/v4"
    yield _CF
    srv.shutdown()


def test_cloudflare_issue(cfg, cf_api):
    pem, meta = certcheck.cloudflare_issue(cfg, "jeton-secret", "CSR", ["*.lnhc.dz", "lnhc.dz"])
    assert pem == PEM and meta["id"] == "42"
    path, headers, body = cf_api.seen[0]
    assert path == "/client/v4/certificates" and headers["Authorization"] == "Bearer jeton-secret"
    assert body == {"hostnames": ["*.lnhc.dz", "lnhc.dz"], "requested_validity": 5475,
                    "request_type": "origin-rsa", "csr": "CSR"}
    cfg.certificate.cloudflare_auth = "origin_ca_key"
    certcheck.cloudflare_issue(cfg, "v1.0-cle", "CSR", ["lnhc.dz"])
    assert cf_api.seen[1][1]["X-Auth-User-Service-Key"] == "v1.0-cle" and "Authorization" not in cf_api.seen[1][1]
    cf_api.status = 403
    with pytest.raises(OdooGuardError) as err:
        certcheck.cloudflare_issue(cfg, "jeton-secret", "CSR", ["lnhc.dz"])
    assert "HTTP 403" in str(err.value) and "Authentication error" in str(err.value)
    assert "jeton-secret" not in str(err.value)


def test_cloudflare_renew_flow(cfg, cf_api, monkeypatch):
    hist = History(cfg.history_db)
    soon = time.strftime("%b %d %H:%M:%S %Y GMT", time.gmtime(time.time() + 10 * 86400))
    calls, installed = [], []

    def call_json(self, verb, *a, **k):
        calls.append(verb)
        if verb == "cert-status":
            return {"found": True, "method": "cloudflare", "not_after": soon, "file": "/etc/ssl/o.pem",
                    "names": "*.lnhc.dz lnhc.dz"}
        if verb == "cert-csr":
            return {"csr": "-----BEGIN CERTIFICATE REQUEST-----", "names": "*.lnhc.dz lnhc.dz"}
        raise AssertionError(verb)

    def stream_in(self, verb, *a, source):
        installed.append((verb, a, source.read().decode()))
        from odooguard.util import Result
        return Result(0, json.dumps({"renewed": True, "file": "/etc/ssl/o.pem", "after": "Dec 12 2041",
                                     "new_key": True, "message": "certificat installé"}), "", 0)
    monkeypatch.setattr("odooguard.remote.Agent.call_json", call_json)
    monkeypatch.setattr("odooguard.remote.Agent.stream_in", stream_in)
    monkeypatch.setattr(notify, "dispatch", lambda *a, **k: {})
    # Sans jeton : échec explicite, rien demandé à Cloudflare
    res = certcheck.renew(cfg, hist)
    assert not res["ok"] and "jeton d'API non configuré" in res["message"] and not cf_api.seen
    settings.write_secret_file(cfg.certificate.cloudflare_token_file, "jeton-cloudflare-0123456789")
    res = certcheck.renew(cfg, hist)
    assert res["ok"] and res["renewed"] and res["method"] == "cloudflare" and res["cloudflare_id"] == "42"
    assert calls[0] == "cert-status" and "cert-csr" in calls
    assert installed == [("cert-install", (), PEM + "\n")]
    assert cf_api.seen[-1][2]["hostnames"] == ["*.lnhc.dz", "lnhc.dz"]
    # Échéance lointaine : rien à faire sans --force
    far = time.strftime("%b %d %H:%M:%S %Y GMT", time.gmtime(time.time() + 900 * 86400))
    monkeypatch.setattr("odooguard.remote.Agent.call_json",
                        lambda self, verb, *a, **k: {"method": "cloudflare", "not_after": far, "names": "x.dz"})
    res = certcheck.renew(cfg, hist)
    assert res["ok"] and not res["renewed"] and "pas encore" in res["message"]


def test_cloudflare_settings_and_paste(cfg):
    v = settings.validate_cloudflare({"cloudflare_auth": "token", "cloudflare_validity": "365",
                                      "cloudflare_hostnames": "*.LNHC.dz, lnhc.dz"})
    assert v["cloudflare_hostnames"] == ["*.lnhc.dz", "lnhc.dz"] and v["cloudflare_validity"] == 365
    for bad in ({"cloudflare_validity": "100"}, {"cloudflare_auth": "x"}, {"cloudflare_hostnames": "a b;c"},
                {"https_proxy": "ftp://x"}):
        with pytest.raises(OdooGuardError):
            settings.validate_cloudflare(bad)
    settings.job_certificate_save(cfg, settings.validate_certificate(
        {"enabled": True, "url": "https://odoo.lnhc.dz/", "warn_days": "21", "crit_days": "7", "renew_days": "30",
         "auto_renew": True}))
    cfg = config_mod.load(cfg.path)
    tok = settings.stash_secret(cfg, "jeton-cloudflare-0123456789")
    settings.job_cloudflare_save(cfg, {**v, "token_token": tok})
    c = config_mod.load(cfg.path)
    assert c.certificate.url == "https://odoo.lnhc.dz/"               # réglage du premier formulaire gardé
    assert c.certificate.cloudflare_validity == 365 and c.certificate.cloudflare_hostnames == ["*.lnhc.dz", "lnhc.dz"]
    assert certcheck.cloudflare_token(c) == "jeton-cloudflare-0123456789"
    assert oct(__import__("os").stat(c.certificate.cloudflare_token_file).st_mode & 0o777) == "0o600"
    assert "jeton-cloudflare" not in open(c.path).read()
    cert, key = settings.validate_cert_paste("texte\r\n" + PEM + "\nfin", "")
    assert cert == PEM and key == ""
    k = "-----BEGIN PRIVATE KEY-----\nAAAA\n-----END PRIVATE KEY-----"
    assert settings.validate_cert_paste(PEM, "x\n" + k)[1] == k
    with pytest.raises(OdooGuardError):
        settings.validate_cert_paste("pas un certificat")
    with pytest.raises(OdooGuardError):
        settings.validate_cert_paste(PEM, "-----BEGIN ENCRYPTED PRIVATE KEY-----\nAA\n-----END ENCRYPTED PRIVATE KEY-----")


def test_cloudflare_web_forms(web, cfg):
    client, hist = web
    hist.kv_put(certcheck.KV_CSR, {"csr": "-----BEGIN CERTIFICATE REQUEST-----\nXYZ", "names": "*.lnhc.dz", "at": time.time()})
    with open(cfg.status_file, "w") as fh:  # certificat d'origine Cloudflare : section affichée
        json.dump({"generated_at": time.time(), "overall": "ok", "rpo": {}, "components": [],
                   "monitor": {"collected_at": time.time(), "storage": [], "services": [], "failed_units": {},
                               "certificate": {"checked_at": time.time(), "level": "ok", "message": "ok",
                                               "issuer": "CN=CloudFlare Origin Certificate",
                                               "agent": {"method": "cloudflare"}}}}, fh)
    assert "Générer la demande" not in client("lea").get("/certificat").text
    ada = client("ada")
    page = ada.get("/certificat").text
    assert "Certificat d'origine Cloudflare (Origin CA)" in page and "BEGIN CERTIFICATE REQUEST-----\nXYZ" in page
    assert "Générer une nouvelle demande" in page and 'name="token"' in page and "non configuré" in page
    tok = re.search(r'name="csrf" value="([^"]+)"', page).group(1)
    r = ada.post("/certificat/csr", data={"csrf": tok}, follow_redirects=False)
    assert r.status_code == 303 and hist.jobs_recent(1)[0]["kind"] == "cert-csr"
    k = "-----BEGIN PRIVATE KEY-----\nAAAA\n-----END PRIVATE KEY-----"
    r = ada.post("/certificat/installer", data={"csrf": tok, "cert": PEM, "key": k},
                 follow_redirects=False)
    job = hist.jobs_recent(1)[0]
    params = json.loads(job["params"])
    assert r.status_code == 303 and job["kind"] == "cert-install" and params["cert"] == PEM
    assert "PRIVATE KEY" not in job["params"] and re.fullmatch(r"[0-9a-f]{32}", params["key_token"])
    assert settings.take_secret(cfg, params["key_token"]) == k
    r = ada.post("/certificat/installer", data={"csrf": tok, "cert": "n'importe quoi"})
    assert r.status_code == 200 and "bloc PEM complet" in r.text
    r = ada.post("/certificat/cloudflare", data={"csrf": tok, "cloudflare_auth": "token",
                                                              "cloudflare_validity": "5475", "token": "jeton-0123456789abcdefghij"},
                 follow_redirects=False)
    job = hist.jobs_recent(1)[0]
    assert r.status_code == 303 and job["kind"] == "cloudflare-save" and "jeton-0123" not in job["params"]


def test_domain_pick_and_targeted_renew(cfg, monkeypatch):
    st = {"certs": [{"id": "odoo.lnhc.dz", "names": "odoo.lnhc.dz", "method": "certbot"},
                    {"id": "odoo.lnhc-dz.com", "names": "odoo.lnhc-dz.com www.lnhc-dz.com", "method": "certbot",
                     "authenticator": "manual", "manual_hook": False}]}
    assert certcheck.pick(cfg, st) is None                       # deux certificats, pas de domaine
    cfg.certificate.domain = "odoo.lnhc-dz.com"
    assert certcheck.pick(cfg, st)["id"] == "odoo.lnhc-dz.com"
    assert cfg.certificate.effective_url("192.168.8.80") == "https://odoo.lnhc-dz.com/"
    assert cfg.certificate.connect_host("192.168.8.80") == "192.168.8.80"
    calls = []
    monkeypatch.setattr("odooguard.remote.Agent.call_json",
                        lambda self, verb, *a, **k: calls.append((verb, a)) or (
                            st if verb == "cert-status" else {"id": "odoo.lnhc-dz.com", "renewed": True,
                                                              "message": "certificat renouvelé"}))
    monkeypatch.setattr(notify, "dispatch", lambda *a, **k: {})
    res = certcheck.renew(cfg, History(cfg.history_db), force=True)
    assert res["ok"] and calls[-1] == ("cert-renew", ("--cert=odoo.lnhc-dz.com", "--force", "--days=30"))
    cfg.certificate.domain = "autre.lnhc-dz.com"
    res = certcheck.renew(cfg, History(cfg.history_db))
    assert not res["ok"] and "aucun certificat" in res["message"]
    # Validation manuelle : avertissement
    now = time.time()
    info = {"not_after": now + 60 * 86400, "name_ok": True, "chain_ok": None, "self_signed": False, "issuer": "LE"}
    lv, msg = certcheck.evaluate(cfg, info, None, now=now, agent=st["certs"][1])
    assert lv == "warning" and "validation DNS manuelle" in msg
    lv, msg = certcheck.evaluate(cfg, info, None, now=now, agent={"method": "certbot", "not_after_ts": now + 90 * 86400})
    assert lv == "warning" and "pas encore servi" in msg


def test_probe_connects_to_server_under_domain(https):
    url, _ = https
    port = url.rsplit(":", 1)[1].strip("/")
    info = certcheck.probe(f"https://localhost:{port}/", connect="127.0.0.1")
    assert info["host"] == "localhost" and info["connect"] == "127.0.0.1" and info["name_ok"]


def test_dns_cloudflare_and_test_jobs(cfg, monkeypatch):
    cfg.certificate.domain = "odoo.lnhc-dz.com"
    st = {"certs": [{"id": "odoo.lnhc-dz.com", "names": "odoo.lnhc-dz.com", "method": "certbot"}]}
    sent = []
    monkeypatch.setattr("odooguard.remote.Agent.call_json",
                        lambda self, verb, *a, **k: st if verb == "cert-status" else
                        {"id": "odoo.lnhc-dz.com", "ok": False, "message": "essai à blanc en échec : DNS"})

    def stream_in(self, verb, *a, source):
        sent.append((verb, a, source.read().decode()))
        from odooguard.util import Result
        return Result(0, json.dumps({"id": "odoo.lnhc-dz.com", "renewed": True, "authenticator": "dns-cloudflare",
                                     "message": "validation DNS Cloudflare en place"}), "", 0)
    monkeypatch.setattr("odooguard.remote.Agent.stream_in", stream_in)
    monkeypatch.setattr(notify, "dispatch", lambda *a, **k: {})
    hist = History(cfg.history_db)
    res = certcheck.dns_cloudflare(cfg, hist, "jeton-dns-0123456789abcdef")
    assert res["ok"] and sent == [("cert-dns-cloudflare", ("--cert=odoo.lnhc-dz.com",), "jeton-dns-0123456789abcdef\n")]
    assert "jeton-dns" not in json.dumps(hist.audit_recent(5))
    res = certcheck.test_renew(cfg, hist)
    assert res["ok"] is False and hist.kv_get(certcheck.KV_TEST)["message"].startswith("essai à blanc en échec")


def test_certificate_page_forms(web, cfg):
    client, hist = web
    ada = client("ada")
    page = ada.get("/certificat").text
    assert "Aucun domaine supervisé" in page and "Let's Encrypt validé par le DNS Cloudflare" not in page
    assert "Origin CA" not in page                                # ni certbot manuel, ni origine Cloudflare
    assert 'href="/reglages" aria-current="page"' in page
    assert "/certificat" in ada.get("/reglages").text and "Certificat HTTPS" not in ada.get("/surveillance").text
    tok = re.search(r'name="csrf" value="([^"]+)"', page).group(1)
    r = ada.post("/certificat/save", data={"csrf": tok, "enabled": "on", "domain": "odoo.lnhc-dz.com", "warn_days": "21",
                                           "crit_days": "7", "renew_days": "30", "auto_renew": "on"},
                 follow_redirects=False)
    assert r.status_code == 303 and json.loads(hist.jobs_recent(1)[0]["params"])["domain"] == "odoo.lnhc-dz.com"
    r = ada.post("/certificat/save", data={"csrf": tok, "domain": "pas un domaine", "warn_days": "21",
                                           "crit_days": "7", "renew_days": "30"})
    assert r.status_code == 200 and "domaine invalide" in r.text
    r = ada.post("/certificat/tester", data={"csrf": tok}, follow_redirects=False)
    assert r.status_code == 303 and hist.jobs_recent(1)[0]["kind"] == "cert-test"
    r = ada.post("/certificat/dns-cloudflare", data={"csrf": tok, "token": "jeton-dns-0123456789abcdef"},
                 follow_redirects=False)
    job = hist.jobs_recent(1)[0]
    assert r.status_code == 303 and job["kind"] == "cert-dns-cloudflare" and "jeton-dns" not in job["params"]
    r = ada.post("/certificat/dns-cloudflare", data={"csrf": tok, "token": "x"})
    assert r.status_code == 200 and "jeton Cloudflare invalide" in r.text
    assert client("lea").post("/certificat/tester", data={}).status_code in (400, 403)


def test_weekly_dry_run_and_credentials(https, cfg, monkeypatch):
    url, _ = https
    cfg.certificate.url, cfg.certificate.http_url = url, "-"
    cfg.certificate.auto_renew = False
    st = {"certs": [{"id": "odoo.lnhc-dz.com", "names": "localhost", "method": "certbot",
                     "authenticator": "dns-cloudflare", "credentials": "/root/.secrets/cloudflare.ini",
                     "credentials_mode": "600", "not_after": "Mar 12 07:27:47 2027 GMT"}]}
    calls = []
    verdict = {"ok": True, "message": "essai à blanc réussi"}
    monkeypatch.setattr("odooguard.remote.Agent.call_json",
                        lambda self, verb, *a, **k: calls.append((verb, a)) or (st if verb == "cert-status" else dict(verdict)))
    hist = History(cfg.history_db)
    certcheck.collect(cfg, hist)
    assert ("cert-test", ("--cert=odoo.lnhc-dz.com",)) in calls  # premier relevé : essai à blanc
    n = len(calls)
    certcheck.collect(cfg, hist)
    assert all(v != "cert-test" for v, _ in calls[n:])            # pas avant 7 jours
    # Échec de l'essai (jeton révoqué) : avertissement
    hist.kv_put(certcheck.KV_TEST, {"ok": False, "at": 0, "message": "Cloudflare : Invalid API token"})
    verdict.update(ok=False, message="essai à blanc en échec : Invalid API token")
    comp, data = certcheck.collect(cfg, hist)
    assert comp["level"] in ("warning", "critical") and "jeton Cloudflare" in comp["message"]
    assert data["last_test"]["auto"] is True
    # Identifiants lisibles par tous
    now = time.time()
    info = {"not_after": now + 80 * 86400, "name_ok": True, "chain_ok": None, "self_signed": False, "issuer": "LE"}
    lv, msg = certcheck.evaluate(cfg, info, None, now=now, agent={**st["certs"][0], "credentials_mode": "644"})
    assert lv == "warning" and "chmod 600" in msg
    assert certcheck.evaluate(cfg, info, None, now=now, agent=st["certs"][0])[0] == "ok"


def test_certificate_page_dns_cloudflare_in_place(web, cfg):
    client, hist = web
    st = {"generated_at": time.time(), "overall": "ok", "rpo": {}, "components": [],
          "monitor": {"collected_at": time.time(), "storage": [], "services": [], "failed_units": {},
                      "certificate": {"checked_at": time.time(), "url": "https://odoo.lnhc-dz.com/", "level": "ok",
                                      "message": "valide encore 89 jour(s)", "issuer": "CN=YE1,O=Let's Encrypt,C=US",
                                      "agent": {"method": "certbot", "authenticator": "dns-cloudflare",
                                                "credentials": "/root/.secrets/cloudflare.ini",
                                                "credentials_mode": "600", "file": "/etc/letsencrypt/live/x/fullchain.pem"},
                                      "last_test": {"at": time.time(), "auto": True, "ok": True,
                                                    "message": "essai à blanc réussi"}}}}
    with open(cfg.status_file, "w") as fh:
        json.dump(st, fh)
    page = client("ada").get("/certificat").text
    assert "DNS Cloudflare, par l&#39;API (automatique)" in page and "/root/.secrets/cloudflare.ini" in page
    assert "droits 600" in page and "Essai à blanc" in page and "automatique · " in page
    assert "Mettre en place et renouveler" not in page
    assert "DNS Cloudflare" in client("lea").get("/").text


def test_domain_wins_over_ip_url(cfg):
    ce = cfg.certificate
    ce.domain, ce.url = "odoo.lnhc-dz.com", "https://192.168.8.80/"
    assert ce.effective_url("192.168.8.80") == "https://odoo.lnhc-dz.com/"
    assert ce.connect_host("x") == "192.168.8.80"
    ce.url = "https://192.168.8.80:8443/"
    assert ce.effective_url("h") == "https://odoo.lnhc-dz.com:8443/"
    # Sans domaine, contrôle par l'adresse IP : pas de nom à vérifier
    ce.domain, ce.url = "", ""
    now = time.time()
    info = {"not_after": now + 80 * 86400, "name_ok": False, "host": "192.168.8.80", "chain_ok": None,
            "self_signed": False, "issuer": "LE", "san_dns": ["odoo.lnhc.dz"]}
    assert certcheck.evaluate(cfg, info, None, now=now)[0] == "ok"
    ce.domain = "odoo.lnhc-dz.com"
    assert certcheck.evaluate(cfg, {**info, "host": "odoo.lnhc-dz.com"}, None, now=now)[0] == "warning"


def test_outdated_agent_reported(cfg, monkeypatch):
    cfg.certificate.domain = "odoo.lnhc-dz.com"
    monkeypatch.setattr("odooguard.remote.Agent.call_json",
                        lambda self, verb, *a, **k: {"found": True, "method": "certbot", "names": "odoo.lnhc.dz"})
    st = certcheck.agent_status(cfg)
    assert st["missing"] and st["outdated"]


def test_acknowledged_alert_keeps_overall_ok(web, cfg):
    from odooguard import status as status_mod
    client, hist = web
    comps = [{"name": "db", "level": "ok", "message": ""},
             {"name": "certificat:odoo", "level": "warning", "group": "monitor", "message": "nom"}]
    hist.alert_put("certificat:odoo", level="warning", message="nom", first_seen=time.time(), last_sent=time.time(),
                   sent_count=1, resolved_at=None)
    st = status_mod.apply_acks({"components": [dict(c) for c in comps]}, hist)
    assert st["overall"] == "warning"
    hist.alert_ack("certificat:odoo", "ada")
    st = status_mod.apply_acks({"components": [dict(c) for c in comps]}, hist)
    assert st["overall"] == "ok" and st["overall_raw"] == "warning" and st["components"][1]["acked"]
    # Aggravation : l'acquittement ne vaut plus
    worse = [comps[0], {**comps[1], "level": "critical"}]
    assert status_mod.apply_acks({"components": [dict(c) for c in worse]}, hist)["overall"] == "critical"
    # Tableau de bord : pris en compte sans attendre le prochain relevé
    with open(cfg.status_file, "w") as fh:
        json.dump({"generated_at": time.time(), "overall": "warning", "rpo": {}, "components": comps,
                   "monitor": {}}, fh)
    html = client("lea").get("/").text
    hero = html.split("État global", 1)[1][:600]
    assert "1 alerte(s) acquittée(s)" in hero and "Avertissement" not in hero


# ------------------------------------------------------------------ certificat d'OdooGuard lui-même
def test_self_cert(cfg, tmp_path, monkeypatch):
    import subprocess
    crt, key = tmp_path / "og.crt", tmp_path / "og.key"
    subprocess.run(["openssl", "req", "-x509", "-newkey", "rsa:2048", "-nodes", "-days", "3650",
                    "-keyout", str(key), "-out", str(crt), "-subj", "/CN=odooguard.lnhc.dz",
                    "-addext", "subjectAltName=DNS:odooguard.lnhc.dz,IP:192.168.8.81"],
                   check=True, capture_output=True)
    cfg.web.certfile = str(crt)
    comp, data = certcheck.self_cert(cfg)
    assert comp["name"] == "certificat:odooguard" and comp["level"] == "ok"
    assert data["self_signed"] and "autosigné" in comp["message"] and len(data["sha1"]) == 40
    assert "odooguard.lnhc.dz" in data["names"] and "192.168.8.81" in data["ips"]
    # Let's Encrypt bientôt expiré, minuteur certbot arrêté
    now = time.time()
    real = certcheck._openssl_fields
    monkeypatch.setattr(certcheck, "_openssl_fields", lambda der: {
        **real(der), "issuer": "CN=E6,O=Let's Encrypt,C=US", "self_signed": False, "not_after": now + 5 * 86400})
    monkeypatch.setattr(certcheck, "_timer_active", lambda unit: "inactive")
    comp, data = certcheck.self_cert(cfg, now)
    assert comp["level"] == "critical" and "certbot.timer : inactive" in comp["message"]
    from odooguard import notify
    assert notify.category_of(comp["name"]) == "certificat"
    cfg.web.certfile = str(tmp_path / "absent.crt")
    assert certcheck.self_cert(cfg) is None


def test_self_cert_on_page(web):
    client, _ = web
    html = client("ada").get("/certificat").text
    assert "Tableau de bord OdooGuard" in html and "Obtenir le certificat" in html


# ------------------------------------------------------------------ renouvellement du certificat d'OdooGuard
HELPER = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "server", "odooguard-webcert-helper")


def _helper(tmp_path, *args, stdin="", certbot_out="", certbot_rc=0):
    fake = tmp_path / "certbot"
    fake.write_text(f"#!/bin/sh\necho \"$@\" >> {tmp_path}/certbot.args\nprintf '%s\\n' {json.dumps(certbot_out)}\nexit {certbot_rc}\n")
    fake.chmod(0o755)
    env = {**os.environ, "ODOOGUARD_WEBCERT_TESTROOT": str(tmp_path / "root"), "ODOOGUARD_WEBCERT_CERTBOT": str(fake)}
    r = subprocess.run([sys.executable, "-I", HELPER, *args], input=stdin, capture_output=True, text=True, env=env)
    return r.returncode, json.loads(r.stdout.strip().splitlines()[-1])


def test_webcert_helper(tmp_path):
    rc, d = _helper(tmp_path, "status")
    assert rc == 0 and d["domain"] is None and d["credentials_mode"] is None
    rc, d = _helper(tmp_path, "renew")
    assert rc == 2 and "aucun certificat Let's Encrypt" in d["error"]
    rc, d = _helper(tmp_path, "token", stdin="court")
    assert rc == 2 and "jeton Cloudflare invalide" in d["error"]
    rc, d = _helper(tmp_path, "token", stdin="A" * 40 + "\n")
    creds = tmp_path / "root/etc/letsencrypt/odooguard-web-cloudflare.ini"
    assert rc == 0 and oct(creds.stat().st_mode & 0o777) == "0o600" and "A" * 40 in creds.read_text()
    rc, d = _helper(tmp_path, "token", "x")
    assert rc == 2
    for bad in (["obtain"], ["obtain", "../x"], ["obtain", "*.lnhc-dz.com"], ["obtain", "A.B"], ["renew", "--now"], ["nope"]):
        assert _helper(tmp_path, *bad)[0] == 2, bad
    web = tmp_path / "root/etc/odooguard/web"
    web.mkdir(parents=True)
    (web / "letsencrypt.domain").write_text("odooguard.lnhc-dz.com\n")
    rc, d = _helper(tmp_path, "renew", certbot_out="Certificate not yet due for renewal")
    assert rc == 0 and d["renewed"] is False and "pas encore" in d["message"]
    rc, d = _helper(tmp_path, "renew", "--force", certbot_out="Congratulations, all renewals succeeded")
    assert rc == 0 and d["renewed"] is True
    args = (tmp_path / "certbot.args").read_text()
    assert "--cert-name odooguard.lnhc-dz.com" in args and "--force-renewal" in args
    rc, d = _helper(tmp_path, "test", certbot_out="Error: Unable to determine zone_id", certbot_rc=1)
    assert rc == 0 and d["passed"] is False and "zone_id" in d["message"]
    rc, d = _helper(tmp_path, "test", certbot_out="The dry run was successful.")
    assert d["passed"] is True
    rc, d = _helper(tmp_path, "renew", certbot_out="Failed to renew", certbot_rc=1)
    assert rc == 2 and "Failed to renew" in d["error"]


def test_self_renew_and_test(cfg, monkeypatch):
    from odooguard.history import History
    hist = History(cfg.history_db)
    calls = []

    def helper(*args, input=None, timeout=900):
        calls.append(args)
        if args[0] == "test":
            return {"ok": True, "passed": False, "message": "essai à blanc en échec : jeton refusé"}
        if args[0] == "renew":
            return {"ok": True, "renewed": True, "message": "renouvelé"}
        raise certcheck.OdooGuardError("certbot : erreur", "command")
    monkeypatch.setattr(certcheck, "webcert_helper", helper)
    res = certcheck.self_renew(cfg, hist, force=True)
    assert res["renewed"] and calls[-1] == ("renew", "--force") and hist.kv_get(certcheck.KV_SELF_RENEW)["ok"]
    res = certcheck.self_test(cfg, hist)
    assert res["ok"] and res["passed"] is False and hist.kv_get(certcheck.KV_SELF_TEST)["ok"] is False
    with pytest.raises(certcheck.OdooGuardError):
        certcheck.self_obtain(cfg, hist, "odooguard.lnhc-dz.com", "")
    assert [a["action"] for a in hist.audit_recent(5)][:2] == ["webcert-test", "webcert-renew"]


def test_self_cert_auto_test_and_failure(cfg, tmp_path, monkeypatch):
    from odooguard.history import History
    hist = History(cfg.history_db)
    crt = tmp_path / "og.crt"
    subprocess.run(["openssl", "req", "-x509", "-newkey", "rsa:2048", "-nodes", "-days", "80",
                    "-keyout", str(tmp_path / "k"), "-out", str(crt), "-subj", "/CN=odooguard.lnhc-dz.com"],
                   check=True, capture_output=True)
    cfg.web.certfile = str(crt)
    real = certcheck._openssl_fields
    monkeypatch.setattr(certcheck, "_openssl_fields", lambda der: {**real(der), "issuer": "CN=E6,O=Let's Encrypt,C=US",
                                                                   "self_signed": False})
    monkeypatch.setattr(certcheck, "_timer_active", lambda unit: "active")
    tests = []
    monkeypatch.setattr(certcheck, "webcert_helper", lambda *a, **k: tests.append(a) or
                        {"ok": True, "passed": False, "message": "essai à blanc en échec : jeton refusé"})
    comp, data = certcheck.self_cert(cfg, None, hist, auto_test=True)
    assert tests == [("test",)] and comp["level"] == "warning" and "jeton refusé" in comp["message"]
    certcheck.self_cert(cfg, None, hist, auto_test=True)
    assert len(tests) == 1  # pas de nouvel essai avant test_days


def test_webcert_routes(web, monkeypatch):
    client, hist = web
    ada = client("ada")
    html = ada.get("/certificat").text
    assert "Obtenir le certificat" in html
    tok = re.search(r'name="csrf" value="([^"]+)"', html).group(1)
    r = ada.post("/certificat/odooguard/obtenir", data={"csrf": tok, "domain": "pas un nom", "token": ""})
    assert "nom de domaine invalide" in r.text and not hist.jobs_recent(1)
    r = ada.post("/certificat/odooguard/jeton", data={"csrf": tok, "token": "x y"})
    assert "jeton Cloudflare invalide" in r.text
    ada.post("/certificat/odooguard/renouveler", data={"csrf": tok, "force": "on"})
    job = hist.jobs_recent(1)[0]
    assert job["kind"] == "webcert-renew" and json.loads(job["params"]) == {"force": True}
    ada.post("/certificat/odooguard/obtenir", data={"csrf": tok, "domain": "odooguard.lnhc-dz.com", "token": "B" * 40})
    job = hist.jobs_recent(1)[0]
    params = json.loads(job["params"])
    assert job["kind"] == "webcert-obtain" and params["domain"] == "odooguard.lnhc-dz.com"
    assert "B" * 40 not in job["params"] and re.fullmatch(r"[0-9a-f]{32}", params["token_token"])
    lea = client("lea")
    lea.post("/certificat/odooguard/renouveler", data={"csrf": tok})
    assert hist.jobs_recent(1)[0]["kind"] == "webcert-obtain"


def test_dashboard_odooguard_cert_widget(web, cfg):
    client, hist = web
    now = time.time()
    own = {"checked_at": now, "level": "warning", "message": "expire dans 15 jour(s) ; dernier essai à blanc en échec",
           "not_after": now + 15 * 86400, "days_left": 15.0, "issuer": "CN=E6,O=Let's Encrypt,C=US",
           "names": ["odooguard.lnhc-dz.com"], "ips": [], "self_signed": False, "letsencrypt": True,
           "timer": "inactive", "sha1": "AB" * 20, "path": "/x",
           "last_test": {"at": now, "auto": True, "ok": False, "message": "jeton refusé"}}
    st = {"generated_at": now, "overall": "warning", "rpo": {},
          "components": [{"name": "certificat:odooguard", "level": "warning", "group": "monitor", "message": own["message"]}],
          "monitor": {"collected_at": now, "storage": [], "services": [], "failed_units": {}, "certificate_self": own}}
    with open(cfg.status_file, "w") as fh:
        json.dump(st, fh)
    dash = client("lea").get("/").text
    assert "Certificat d'OdooGuard" in dash and "15 j" in dash and "minuteur inactive" in dash
    assert "Renouveler</button>" not in dash                       # lecteur : pas de bouton
    ada = client("ada")
    dash = ada.get("/").text
    assert 'hx-post="/certificat/odooguard/renouveler"' in dash and "hx-confirm=" in dash
    tok = re.search(r'name="csrf" value="([^"]+)"', dash).group(1)
    ada.post("/certificat/odooguard/renouveler", data={"csrf": tok, "force": "on"})
    job = hist.jobs_recent(1)[0]
    assert job["kind"] == "webcert-renew" and json.loads(job["params"]) == {"force": True}
    own.update(letsencrypt=False, self_signed=True, issuer="CN=odooguard")
    with open(cfg.status_file, "w") as fh:
        json.dump(st, fh)
    dash = ada.get("/").text
    assert "Obtenir un certificat reconnu" in dash and "autosigné" in dash


def test_self_cert_fallback_renew(cfg, tmp_path, monkeypatch):
    from odooguard.history import History
    hist = History(cfg.history_db)
    crt = tmp_path / "og.crt"
    subprocess.run(["openssl", "req", "-x509", "-newkey", "rsa:2048", "-nodes", "-days", "20",
                    "-keyout", str(tmp_path / "k"), "-out", str(crt), "-subj", "/CN=odooguard.lnhc-dz.com"],
                   check=True, capture_output=True)
    cfg.web.certfile = str(crt)
    real = certcheck._openssl_fields
    monkeypatch.setattr(certcheck, "_openssl_fields", lambda der: {**real(der), "issuer": "CN=E6,O=Let's Encrypt,C=US",
                                                                   "self_signed": False})
    monkeypatch.setattr(certcheck, "_timer_active", lambda unit: "inactive")
    calls = []

    def helper(*args, **kw):
        calls.append(args)
        if args[0] == "renew":
            raise certcheck.OdooGuardError("certbot : Failed to renew", "command")
        return {"ok": True, "passed": True, "message": "ok"}
    monkeypatch.setattr(certcheck, "webcert_helper", helper)
    comp, data = certcheck.self_cert(cfg, None, hist, auto_test=True)
    assert ("renew",) in calls and comp["level"] == "warning"
    assert "dernier renouvellement en échec" in comp["message"] and data["last_renew"]["auto"] is True
    n = len(calls)
    certcheck.self_cert(cfg, None, hist, auto_test=True)
    assert ("renew",) not in calls[n:]  # au plus une tentative toutes les 20 h
