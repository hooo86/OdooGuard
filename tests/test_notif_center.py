"""Barre haute : tiroir de notifications, menu du compte, profil ; suppression sans rechargement."""
import re

from test_monitor import web  # noqa: F401 - fixture


def _csrf(html):
    return re.search(r'name="csrf" value="([^"]+)"', html).group(1)


def _count(html):
    m = re.search(r'<span id="notif-badge"([^>]*)>([^<]*)</span>', html)
    return None if not m or re.search(r"\shidden\b", m.group(1)) else m.group(2)


def test_bell_unread_tabs_and_mark_read(web):  # noqa: F811
    client, hist = web
    for i, lvl in enumerate(("critical", "warning", "ok")):
        hist.notification_log(f"k{i}", lvl, f"Titre <{i}>", {"telegram": "ok"}, "corps")
    hist.alert_put("db", level="critical", message="sauvegarde trop ancienne", sent_count=1)
    lea = client("lea")
    html = lea.get("/").text
    assert 'id="notif-toggle"' in html and 'id="notif-drawer"' in html and _count(html) == "3"
    assert "1 problème en cours" in html                          # pastille de la barre haute
    panel = lea.get("/notif-center/panel", headers={"HX-Request": "true"}).text
    assert "Titre &lt;0&gt;" in panel and "sauvegarde trop ancienne" in panel and "nouveau" in panel
    assert "Non lues (3)" in panel and "Alertes (1)" in panel and "3 sur 3" in panel
    assert "Acquitter</button>" not in panel                      # lecteur
    assert _count(lea.get("/").text) == "3"                       # ouvrir ne marque pas comme lu
    alerts = lea.get("/notif-center/panel?tab=alerts").text
    assert "sauvegarde trop ancienne" in alerts and "Titre" not in alerts
    r = lea.post("/notif-center/seen", data={"csrf": _csrf(panel), "tab": "unread"},
                 headers={"HX-Request": "true"})
    assert "Aucune notification non lue." in r.text and 'hx-swap-oob="true"' in r.text
    assert _count(r.text) is None and _count(lea.get("/").text) is None
    assert "nouveau" not in lea.get("/notif-center/panel").text.split("drawer-feed")[1]
    hist.notification_log("k9", "warning", "Encore une", {}, "x")
    assert _count(lea.get("/notif-center/badge").text) == "1"
    assert len(hist.notifications(50)) == 4                       # journal conservé
    ada = client("ada")
    panel = ada.get("/notif-center/panel").text
    assert "Acquitter</button>" in panel and "Non lues (4)" in panel  # « lu » est propre à chacun


def test_top_bar_user_menu(web):  # noqa: F811
    client, _ = web
    lea, ada = client("lea").get("/").text, client("ada").get("/").text
    assert 'id="user-menu"' in lea and 'href="/profil"' in lea and 'action="/logout"' in lea
    assert 'href="/utilisateurs"' not in lea.split('id="user-menu"')[1]  # réservé aux admins
    menu = ada.split('id="user-menu"')[1]
    assert 'href="/notifications"' in menu and 'href="/utilisateurs"' in menu
    assert "Surveillance interrompue" in lea                       # aucun état régénéré dans le test


def test_profile_password_change(web, cfg):  # noqa: F811
    from odooguard import settings
    from odooguard.web import auth
    client, hist = web
    lea = client("lea")
    page = lea.get("/profil").text
    assert "Changer mon mot de passe" in page
    tok = _csrf(page)
    r = lea.post("/profil/password", data={"csrf": tok, "current": "faux", "password": "x" * 12,
                                           "password2": "x" * 12})
    assert r.status_code == 400 and "mot de passe actuel incorrect" in r.text
    r = lea.post("/profil/password", data={"csrf": tok, "current": "motdepasse-solide",
                                           "password": "nouveau-mdp-123", "password2": "autre-mdp-1234"})
    assert "diffèrent" in r.text
    r = lea.post("/profil/password", data={"csrf": tok, "current": "motdepasse-solide",
                                           "password": "nouveau-mdp-123", "password2": "nouveau-mdp-123"},
                 follow_redirects=False)
    assert r.status_code == 303 and r.headers["location"].startswith("/jobs/")
    job = hist.job_get(int(r.headers["location"].rsplit("/", 1)[1]))
    assert job["kind"] == "password-self" and job["user"] == "lea" and "nouveau-mdp" not in job["params"]
    import json
    settings.job_password_self(cfg, json.loads(job["params"]), "lea")
    accounts = auth.read_accounts(cfg.web.users_file)
    assert auth.verify_password("nouveau-mdp-123", accounts["lea"]["hash"]) and accounts["lea"]["role"] == "lecteur"
    assert lea.post("/profil/password", data={"current": "x"}, follow_redirects=False).status_code != 303  # sans CSRF


def test_bell_ack_refreshes(web):  # noqa: F811
    client, hist = web
    hist.alert_put("db", level="critical", message="x", sent_count=1)
    ada = client("ada")
    tok = _csrf(ada.get("/").text)
    r = ada.post("/alerts/ack", data={"csrf": tok, "key": "db"}, headers={"HX-Request": "true"})
    assert r.headers.get("HX-Refresh") == "true" and hist.alerts_active()[0]["ack_by"] == "ada"


def test_delete_notification_refreshes_page(web):  # noqa: F811
    """Avant : HX-Redirect vers /alerts#notifications depuis /alerts = simple changement d'ancre,
    la ligne restait affichée jusqu'à l'actualisation."""
    client, hist = web
    hist.notification_log("k", "warning", "À supprimer", {}, "x")
    nid = hist.notifications(1)[0]["id"]
    ada = client("ada")
    tok = _csrf(ada.get("/alerts").text)
    r = ada.post("/alerts/delete", data={"csrf": tok, "ids": str(nid), "back": "/alerts#notifications"},
                 headers={"HX-Request": "true"})
    assert r.headers.get("HX-Refresh") == "true" and "HX-Redirect" not in r.headers
    assert not hist.notifications(10)
    r = ada.post("/alerts/delete", data={"csrf": tok, "ids": "1"}, follow_redirects=False)
    assert r.status_code == 303                                   # sans htmx : redirection classique


def test_panel_requires_login(web):  # noqa: F811
    client, _ = web
    anon = client("inconnu")  # connexion refusée
    r = anon.get("/notif-center/panel", follow_redirects=False)
    assert r.status_code == 303 and r.headers["location"] == "/login"
    assert anon.post("/notif-center/seen", data={}, follow_redirects=False).status_code in (303, 400, 401, 403)
    assert anon.get("/profil", follow_redirects=False).status_code == 303
