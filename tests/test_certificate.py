"""Certificat HTTPS d'Odoo : contrôle TLS, redirection du port HTTP, renouvellement."""
import http.server
import json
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
    assert calls == [("cert-status", ()), ("cert-renew", ("--days=30",))]
    certcheck.collect(cfg, hist)
    assert len(calls) == 2                      # au plus une tentative toutes les 20 h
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
                      "certificate": {"checked_at": time.time(), "url": "https://192.168.8.80/", "level": "warning",
                                      "message": "expire dans 12 jour(s)", "not_after": time.time() + 12 * 86400,
                                      "days_left": 12.0, "subject": "CN=odoo<b>", "issuer": "CN=odoo<b>",
                                      "self_signed": True, "san_dns": ["odoo"], "san_ip": [], "name_ok": False,
                                      "tls": "TLSv1.3", "chain_ok": None,
                                      "http": {"state": "redirect", "message": "port 8069 redirigé vers https://x/"},
                                      "last_renew": {"at": time.time(), "auto": True, "ok": False,
                                                     "message": "certbot : erreur"}}}}
    with open(cfg.status_file, "w") as fh:
        json.dump(st, fh)
    html = client("lea").get("/surveillance").text
    assert "Certificat HTTPS d'Odoo" in html and "expire dans 12 jour(s)" in html
    assert "CN=odoo&lt;b&gt;" in html and "autosigné" in html and "n'y figure pas" in html
    assert "Renouveler maintenant</button>" not in html             # lecteur
    assert "<strong>12</strong> jour(s) restant(s)" in client("lea").get("/").text
    assert client("lea").post("/surveillance/certificat/renouveler", data={}).status_code in (400, 403)
    ada = client("ada")
    page = ada.get("/surveillance").text
    assert "Renouveler maintenant</button>" in page and "hx-confirm=" in page
    tok = re.search(r'name="csrf" value="([^"]+)"', page).group(1)
    r = ada.post("/surveillance/certificat/renouveler", data={"csrf": tok, "force": "on"}, follow_redirects=False)
    assert r.status_code == 303 and hist.jobs_recent(1)[0]["kind"] == "cert-renew"
    assert json.loads(hist.jobs_recent(1)[0]["params"]) == {"force": True}
    r = ada.post("/surveillance/certificat", data={"csrf": tok, "enabled": "on", "url": "https://odoo.lnhc.local/",
                                                    "http_url": "", "warn_days": "21", "crit_days": "7",
                                                    "renew_days": "30", "auto_renew": "on"}, follow_redirects=False)
    assert r.status_code == 303 and hist.jobs_recent(1)[0]["kind"] == "certificate-save"
    r = ada.post("/surveillance/certificat", data={"csrf": tok, "url": "http://x/", "warn_days": "21",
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
    assert calls[-2:] == ["cert-status", "cert-csr"]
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
    assert "Générer la demande" not in client("lea").get("/surveillance").text
    ada = client("ada")
    page = ada.get("/surveillance").text
    assert "Renouvellement d'un certificat Cloudflare" in page and "BEGIN CERTIFICATE REQUEST-----\nXYZ" in page
    assert "Générer une nouvelle demande" in page and 'name="token"' in page and "non configuré" in page
    tok = re.search(r'name="csrf" value="([^"]+)"', page).group(1)
    r = ada.post("/surveillance/certificat/csr", data={"csrf": tok}, follow_redirects=False)
    assert r.status_code == 303 and hist.jobs_recent(1)[0]["kind"] == "cert-csr"
    k = "-----BEGIN PRIVATE KEY-----\nAAAA\n-----END PRIVATE KEY-----"
    r = ada.post("/surveillance/certificat/installer", data={"csrf": tok, "cert": PEM, "key": k},
                 follow_redirects=False)
    job = hist.jobs_recent(1)[0]
    params = json.loads(job["params"])
    assert r.status_code == 303 and job["kind"] == "cert-install" and params["cert"] == PEM
    assert "PRIVATE KEY" not in job["params"] and re.fullmatch(r"[0-9a-f]{32}", params["key_token"])
    assert settings.take_secret(cfg, params["key_token"]) == k
    r = ada.post("/surveillance/certificat/installer", data={"csrf": tok, "cert": "n'importe quoi"})
    assert r.status_code == 200 and "bloc PEM complet" in r.text
    r = ada.post("/surveillance/certificat/cloudflare", data={"csrf": tok, "cloudflare_auth": "token",
                                                              "cloudflare_validity": "5475", "token": "jeton-0123456789abcdefghij"},
                 follow_redirects=False)
    job = hist.jobs_recent(1)[0]
    assert r.status_code == 303 and job["kind"] == "cloudflare-save" and "jeton-0123" not in job["params"]
