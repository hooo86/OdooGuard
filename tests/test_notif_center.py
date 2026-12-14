"""Centre de notifications (cloche en haut à droite) et suppression sans rechargement manuel."""
import re

from test_monitor import web  # noqa: F401 - fixture


def _csrf(html):
    return re.search(r'name="csrf" value="([^"]+)"', html).group(1)


def _count(html):
    m = re.search(r'<span id="notif-badge"([^>]*)>([^<]*)</span>', html)
    return None if not m or re.search(r"\shidden\b", m.group(1)) else m.group(2)


def test_bell_unread_panel_and_clear(web):  # noqa: F811
    client, hist = web
    for i, lvl in enumerate(("critical", "warning", "ok")):
        hist.notification_log(f"k{i}", lvl, f"Titre <{i}>", {"telegram": "ok"}, "corps")
    hist.alert_put("db", level="critical", message="sauvegarde trop ancienne", sent_count=1)
    lea = client("lea")
    html = lea.get("/").text
    assert 'id="notif-center"' in html and _count(html) == "3"
    panel = lea.get("/notif-center/panel", headers={"HX-Request": "true"}).text
    assert "Titre &lt;0&gt;" in panel and "Alertes en cours" in panel and "nouveau" in panel
    assert "Acquitter</button>" not in panel                      # lecteur
    assert 'hx-swap-oob="true"' in panel                          # compteur remis à zéro
    assert _count(lea.get("/").text) is None                      # tout est vu
    panel = lea.get("/notif-center/panel").text
    assert "nouveau" not in panel                                 # plus de « nouveau »
    hist.notification_log("k9", "warning", "Encore une", {}, "x")
    assert _count(lea.get("/notif-center/badge").text) == "1"
    r = lea.post("/notif-center/clear", data={"csrf": _csrf(lea.get("/notif-center/panel").text)})
    assert "Aucune notification." in r.text and "Titre" not in r.text
    assert len(hist.notifications(50)) == 4                       # journal conservé
    ada = client("ada")
    panel = ada.get("/notif-center/panel").text
    assert "Acquitter</button>" in panel and "Encore une" in panel  # « vider » est propre à chacun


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
    assert anon.post("/notif-center/clear", data={}, follow_redirects=False).status_code in (303, 400, 401, 403)
