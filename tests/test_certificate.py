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
    assert calls == [("cert-renew", ("--days=30",))]
    certcheck.collect(cfg, hist)
    assert len(calls) == 1                      # au plus une tentative toutes les 20 h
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
    assert "Renouveler maintenant" not in html                      # lecteur
    assert "<strong>12</strong> jour(s) restant(s)" in client("lea").get("/").text
    assert client("lea").post("/surveillance/certificat/renouveler", data={}).status_code in (400, 403)
    ada = client("ada")
    page = ada.get("/surveillance").text
    assert "Renouveler maintenant" in page and "hx-confirm=" in page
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
