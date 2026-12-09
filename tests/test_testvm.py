"""Préparation automatique de la VM de test (odooguard.testvm, agent, odooguard-provision)."""

import io
import os
import re
import subprocess
import sys
import tarfile

import pytest

from odooguard import testvm
from odooguard.util import OdooGuardError

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
INV = {"os_id": "debian", "version_id": "12", "codename": "bookworm", "odoo": "17.0.20250110",
       "wkhtml_pkg": "wkhtmltox", "wkhtml_version": "1:0.12.6.1-3.bookworm",
       "addons_path": "/usr/lib/python3/dist-packages/odoo/addons, /var/lib/odoo/.local/share/Odoo/addons/17.0,"
                      "/usr/lib/python3/dist-packages/odoo/oca_17,/usr/lib/python3/dist-packages/odoo/lnhc",
       "apt_python": ["python3-pandas", "python3-yaml"], "pip": ["pyzk==0.9", "pandas==1.5.3"]}


def test_module_dirs_excludes_standard():
    assert testvm.module_dirs(INV["addons_path"]) == [
        "/usr/lib/python3/dist-packages/odoo/oca_17", "/usr/lib/python3/dist-packages/odoo/lnhc"]


def test_build_plan():
    files = testvm.build_plan(INV, "15")
    env = dict(l.split("=", 1) for l in files["plan.env"].decode().splitlines())
    assert env["ODOO_VERSION"] == "17.0.20250110" and env["ODOO_SERIES"] == "17.0"
    assert env["PG_VERSION"] == "15" and env["OS_VERSION_ID"] == "12" and env["ODOO_FALLBACK"] == "no"
    assert " " not in env["ADDONS_PATH"] and env["MODULE_DIRS"].endswith("/odoo/lnhc")
    assert files["pip.txt"].decode().splitlines() == ["pyzk==0.9", "pandas==1.5.3"]


def test_build_plan_needs_odoo_version():
    with pytest.raises(OdooGuardError, match="version d'Odoo"):
        testvm.build_plan({**INV, "odoo": ""}, "15")


def test_tar_roundtrip():
    data = testvm._tar({"plan.env": b"A=1\n", "pip.txt": b""})
    with tarfile.open(fileobj=io.BytesIO(data)) as t:
        assert sorted(t.getnames()) == ["pip.txt", "plan.env"]


def test_test_target_refuses_production(cfg):
    cfg.targets["testvm"].host = cfg.source.host
    with pytest.raises(OdooGuardError, match="production"):
        testvm.test_target(cfg)


def _fake(tmp_path, body):
    p = tmp_path / "fake.py"
    p.write_text(body)
    return [sys.executable, str(p)]


def test_run_pty_answers_prompts_in_order(tmp_path):
    cmd = _fake(tmp_path, "a = input(\"user@vm's password: \")\nb = input('Mot de passe : ')\n"
                          "print('OK' if (a, b) == ('pw1', 'root2') else 'MAUVAIS')\n")
    code, out = testvm._run_pty(cmd, ["pw1", "root2"], timeout=20)
    assert code == 0 and "OK" in out and "MAUVAIS" not in out
    assert "pw1" not in out.replace("pw1\r\n", "")  # pas d'écho journalisé au-delà du terminal


def test_run_pty_detects_refusal(tmp_path):
    cmd = _fake(tmp_path, "input(\"user@vm's password: \")\nprint('Permission denied, please try again.')\n"
                          "import time; time.sleep(5)\n")
    with pytest.raises(OdooGuardError, match="refusé"):
        testvm._run_pty(cmd, ["x"], timeout=20)


def test_run_pty_too_many_prompts(tmp_path):
    cmd = _fake(tmp_path, "input('Password: ')\ninput('Password: ')\n")
    with pytest.raises(OdooGuardError, match="redemandé"):
        testvm._run_pty(cmd, ["x"], timeout=20)


def test_bootstrap_validates_user(cfg):
    with pytest.raises(OdooGuardError, match="utilisateur"):
        testvm.bootstrap(cfg, "bad user;", "pw")
    with pytest.raises(OdooGuardError, match="mot de passe"):
        testvm.bootstrap(cfg, "hbadi", "")


@pytest.mark.parametrize("script", ["odooguard-agent", "odooguard-provision", "odooguard-testvm-bootstrap"])
def test_server_scripts_syntax(script):
    assert subprocess.run(["bash", "-n", os.path.join(ROOT, "server", script)]).returncode == 0


def _provision(tmp_path, plan: str):
    d = tmp_path / "plan"
    d.mkdir()
    (d / "plan.env").write_text(plan)
    return subprocess.run(["bash", os.path.join(ROOT, "server", "odooguard-provision"), str(d)],
                          capture_output=True, text=True, timeout=60)


def test_provision_rejects_unknown_key(tmp_path):
    r = _provision(tmp_path, "EVIL=1\n")
    assert r.returncode == 1 and "clé inconnue" in r.stdout and '"provision": "failed"' in r.stdout


def test_provision_rejects_shell_values(tmp_path):
    r = _provision(tmp_path, "OS_ID=debian;rm -rf /\n")
    assert r.returncode == 1 and "valeur invalide" in r.stdout


def test_provision_refuses_other_os(tmp_path):
    r = _provision(tmp_path, "OS_ID=autre\nOS_VERSION_ID=99\nPG_VERSION=15\nODOO_VERSION=17.0.1\nODOO_SERIES=17.0\n")
    assert r.returncode == 1 and "réinstaller la VM" in r.stdout


def test_agent_provision_refused_without_test_flag(tmp_path):
    conf = tmp_path / "agent.conf"
    conf.write_text("ALLOW_TEST_DROP=no\n")
    env = {**os.environ, "SSH_ORIGINAL_COMMAND": "provision"}
    script = (tmp_path / "agent")
    script.write_text(open(os.path.join(ROOT, "server", "odooguard-agent")).read()
                      .replace("CONF=/etc/odooguard-agent.conf", f"CONF={conf}"))
    r = subprocess.run(["bash", str(script)], env=env, capture_output=True, text=True, timeout=30)
    assert r.returncode == 1 and "réservé à la VM de test" in r.stderr


@pytest.mark.skipif(subprocess.run(["dpkg", "-s", "hostname"], capture_output=True).returncode != 0,
                    reason="dpkg ou le paquet hostname absent")
def test_save_odoo_package_into_mirror(cfg, tmp_path, monkeypatch):
    """odoo-package (appliqué ici au petit paquet « hostname ») -> .deb rangé dans le miroir
    (donc dans les instantanés), valide, sans /etc ; puis envoyé dans le plan."""
    agent = open(os.path.join(ROOT, "server", "odooguard-agent")).read()
    block = agent.split("\nodoo-package)\n", 1)[1].split("\n    ;;\n", 1)[0]
    block = re.sub(r"\bodoo\b", "hostname", block)
    run = tmp_path / "run.sh"
    run.write_text("#!/bin/bash\nset -euo pipefail\nlog(){ :; }; die(){ echo \"$*\" >&2; exit 1; }\n" + block)

    class FakeAgent:
        def __init__(self, t):
            pass

        def _cmd(self, verb):
            assert verb == "odoo-package"
            return ["bash", str(run)]
    monkeypatch.setattr(testvm, "Agent", FakeAgent)
    version = subprocess.run(["dpkg-query", "-W", "-f=${Version}", "hostname"],
                             capture_output=True, text=True).stdout
    deb = testvm.save_odoo_package(cfg, version)
    assert deb.startswith(os.path.join(cfg.mirror_dir, "_paquets"))
    content = subprocess.run(["dpkg-deb", "-c", deb], capture_output=True, text=True).stdout
    assert "usr/bin/hostname" in content and " ./etc/" not in content
    assert testvm.save_odoo_package(cfg, version) == deb  # déjà sauvegardé : réutilisé
    buf = io.BytesIO()
    testvm._bundle_writer({"plan.env": b"A=1\n"}, deb)(buf)
    buf.seek(0)
    with tarfile.open(fileobj=buf) as t:
        assert sorted(t.getnames()) == ["odoo.deb", "plan.env"]


def test_odoo_deb_path_rejects_bad_version(cfg):
    with pytest.raises(OdooGuardError):
        testvm.odoo_deb_path(cfg, "17.0;rm -rf /")


def test_inventory_falls_back_to_backup(cfg, monkeypatch):
    """server01 en panne : inventaire tiré de son export dans la sauvegarde des fichiers."""
    from odooguard.files import mirror_path

    class DeadAgent:
        def __init__(self, t):
            pass

        def call_json(self, *a, **k):
            raise OdooGuardError("ssh: connect to host 192.168.8.80 port 22: No route to host", "command")
    monkeypatch.setattr(testvm, "Agent", DeadAgent)
    d = mirror_path(cfg, "/var/lib/odooguard-export")
    os.makedirs(d)
    open(os.path.join(d, "system.txt"), "w").write("debian: 12.8\n")
    open(os.path.join(d, "odoo-version.txt"), "w").write("17.0.20250108\n")
    open(os.path.join(d, "pip-freeze-system.txt"), "w").write("pandas==1.5.3\n")
    open(os.path.join(d, "odoo-conf-public.txt"), "w").write("addons_path = /a/odoo/addons,/x/lnhc\n")
    open(os.path.join(d, "dpkg-packages.tsv"), "w").write(
        "python3-yaml\t6.0\tinstall ok installed\nwkhtmltox\t1:0.12.6.1-3.bookworm\tinstall ok installed\n"
        "python3-old\t1\tdeinstall ok config-files\n")
    inv = testvm.inventory(cfg)
    assert inv["odoo"] == "17.0.20250108" and inv["os_id"] == "debian" and inv["version_id"] == "12"
    assert inv["apt_python"] == ["python3-yaml"] and inv["wkhtml_pkg"] == "wkhtmltox"
    assert inv["pip"] == ["pandas==1.5.3"] and "sauvegarde" in inv["source"]
    assert testvm.module_dirs(inv["addons_path"]) == ["/x/lnhc"]


def test_prepare_pushes_modules_without_prompt(cfg, monkeypatch):
    """Préparation automatique : modules réinstallés sans confirmation interactive."""
    import odooguard.restore as restore_mod
    cfg.file_sources = ["/usr/lib/python3/dist-packages/odoo/lnhc", "/var/lib/odooguard-export"]
    inv = {**INV, "source": "server01 (en direct)"}
    monkeypatch.setattr(testvm, "inventory", lambda c: inv)
    monkeypatch.setattr(testvm, "agent_update", lambda t: None)
    monkeypatch.setattr(testvm, "web_check", lambda t: "Odoo répond")
    monkeypatch.setattr(testvm, "_send", lambda *a, **k: '{"provision": "ok", "warnings": 0, "changes": 2, "odoo": "17.0.20250110"}')

    class FakeAgent:
        def __init__(self, t):
            pass

        def call_json(self, *a, **k):
            return {"odoo": "17.0.20250110"}

        def call(self, *a, **k):
            return None
    monkeypatch.setattr(testvm, "Agent", FakeAgent)
    pushed = {}

    def push_files(self, **kw):
        restore_mod.confirm_destructive(action="x", expected=kw["target_name"], force=kw["force"],
                                        confirm=kw["confirm"], description="d")
        pushed.update(kw)
    monkeypatch.setattr(restore_mod.Restorer, "push_files", push_files)
    monkeypatch.setattr("sys.stdin.isatty", lambda: False, raising=False)
    res = testvm.prepare(cfg, None)
    assert pushed["paths"] == ["/usr/lib/python3/dist-packages/odoo/lnhc"] and pushed["confirm"] == "testvm"
    assert res["modules"] == ["/usr/lib/python3/dist-packages/odoo/lnhc"] and "prête" in res["message"]


def test_copy_kind():
    assert testvm.copy_kind("ogtest_LNHC_Prod_2025_20261201_1600") == "test automatique"
    assert testvm.copy_kind("LNHC_Prod_2025_copie_20261122_1600") == "copie (assistant)"
    assert testvm.copy_kind("LNHC_Prod_2025_avant_restauration_20261201-101010").startswith("ancienne")
    assert testvm.copy_kind("LNHC_Prod_2025_restauree_20261201_101010").startswith("restaurée")


def test_list_and_drop_copies(cfg, monkeypatch):
    from odooguard.history import History
    h = History(cfg.history_db)
    state = {"dbs": [{"name": "ogtest_A", "size": 10, "filestore": 5, "neutralized": True, "closed": False},
                     {"name": "LNHC_Prod_2025_copie_X", "size": 20, "filestore": 7, "neutralized": True, "closed": False}],
             "orphans": [{"name": "VIEUX", "filestore": 100}]}
    calls = []

    class FakeAgent:
        def __init__(self, t):
            pass

        def call_json(self, verb, *a, **k):
            assert verb == "db-list-copies"
            return {"databases": list(state["dbs"]), "orphans": list(state["orphans"])}

        def call(self, verb, name, **k):
            calls.append((verb, name))
            state["dbs"] = [d for d in state["dbs"] if d["name"] != name]
            state["orphans"] = [o for o in state["orphans"] if o["name"] != name]
    monkeypatch.setattr(testvm, "Agent", FakeAgent)
    monkeypatch.setattr(testvm, "agent_update", lambda t: None)
    msg = testvm.list_copies(cfg, h)["message"]
    assert "2 base(s) et 1 dossier" in msg
    assert h.kv_get(testvm.kv_copies("testvm"))["databases"][1]["kind"] == "copie (assistant)"
    res = testvm.drop_copies(cfg, h, ["LNHC_Prod_2025_copie_X", "VIEUX", "INCONNUE"])
    assert calls == [("db-drop-copy", "LNHC_Prod_2025_copie_X"), ("db-drop-copy", "VIEUX")]
    assert res["dropped"] == ["LNHC_Prod_2025_copie_X", "VIEUX"] and "INCONNUE" in res["message"]
    assert [d["name"] for d in h.kv_get(testvm.kv_copies("testvm"))["databases"]] == ["ogtest_A"]  # liste actualisée
    with pytest.raises(OdooGuardError, match="aucune"):
        testvm.drop_copies(cfg, h, [])


def test_agent_drop_copy_refused_without_test_flag(tmp_path):
    conf = tmp_path / "agent.conf"
    conf.write_text("ALLOW_TEST_DROP=no\n")
    script = tmp_path / "agent"
    script.write_text(open(os.path.join(ROOT, "server", "odooguard-agent")).read()
                      .replace("CONF=/etc/odooguard-agent.conf", f"CONF={conf}"))
    for cmd in ("db-drop-copy LNHC_Prod_2025", "db-list-copies"):
        r = subprocess.run(["bash", str(script)], env={**os.environ, "SSH_ORIGINAL_COMMAND": cmd},
                           capture_output=True, text=True, timeout=30)
        assert r.returncode == 1 and "réservé à la VM de test" in r.stderr


def test_modules_pushed_at_restore_point(cfg, monkeypatch):
    """Base restaurée à un instant passé : modules de la sauvegarde des fichiers de cet instant."""
    import datetime as _dt
    import odooguard.restore as restore_mod
    cfg.file_sources = ["/usr/lib/python3/dist-packages/odoo/lnhc"]
    seen = {}
    monkeypatch.setattr(restore_mod.Restorer, "push_files", lambda self, **kw: seen.update(kw))
    when = _dt.datetime(2026, 12, 5, 16, 0, tzinfo=_dt.timezone.utc)
    pushed = testvm.push_modules(cfg, None, testvm.test_target(cfg), when, inv=INV)
    assert pushed == ["/usr/lib/python3/dist-packages/odoo/lnhc"] and seen["when"] == when
    testvm.push_modules(cfg, None, testvm.test_target(cfg), None, inv=INV)
    assert seen["when"] is None  # sans instant : dernière sauvegarde


def _copies_state(cfg, h, dbs):
    h.kv_put(testvm.kv_copies("testvm"), {"ts": 1, "databases": dbs, "orphans": []})


def test_neutralize_copy(cfg, monkeypatch):
    from odooguard.history import History
    h = History(cfg.history_db)
    _copies_state(cfg, h, [{"name": "COPIE", "neutralized": False}])
    calls = []

    class FakeAgent:
        def __init__(self, t):
            pass

        def call_json(self, verb, *a, **k):
            calls.append((verb, *a))
            if verb == "neutralize":
                return {"neutralized": a[0], "orphan_assets": "", "snapshot": {
                    "reversible": True, "changed": {"ir_cron": 12, "ir_mail_server": 1}}}
            return {"databases": [{"name": "COPIE", "neutralized": True, "reversible": True}], "orphans": []}
    monkeypatch.setattr(testvm, "Agent", FakeAgent)
    monkeypatch.setattr(testvm, "agent_update", lambda t: None)
    res = testvm.neutralize_copy(cfg, h, "COPIE")
    assert calls[0] == ("neutralize", "COPIE") and res["reversible"]
    assert "réversible (changements notés : ir_cron (12), ir_mail_server (1))" in res["message"]
    assert h.kv_get(testvm.kv_copies("testvm"))["databases"][0]["reversible"] is True
    with pytest.raises(OdooGuardError, match="absente de la dernière liste"):
        testvm.neutralize_copy(cfg, h, "AUTRE")


def test_switchover(cfg, monkeypatch):
    from odooguard import config as config_mod
    from odooguard import notify
    from odooguard.history import History
    h = History(cfg.history_db)
    _copies_state(cfg, h, [{"name": "LNHC_Prod_2025_copie_X", "neutralized": True, "reversible": True},
                           {"name": "VIEILLE", "neutralized": True, "reversible": False}])
    calls, sent = [], []

    class FakeAgent:
        def __init__(self, t):
            self.t = t

        def call(self, verb, *a, **k):
            calls.append((self.t.name, verb))
            raise OdooGuardError("ssh: connect to host 192.168.8.80 port 22: No route to host", "command")

        def call_json(self, verb, *a, **k):
            calls.append((self.t.name, verb, *a))
            if verb == "db-unneutralize":
                return {"restored": {"ir_cron": 12}, "notes": []}
            if verb == "db-promote":
                return {"promoted": a[1], "previous": ""}
            return {"production": True}
    monkeypatch.setattr(testvm, "Agent", FakeAgent)
    monkeypatch.setattr(testvm, "agent_update", lambda t: None)
    monkeypatch.setattr(notify, "dispatch", lambda *a, **k: sent.append(a[1:3]))
    with pytest.raises(OdooGuardError, match="sans instantané"):
        testvm.switchover(cfg, h, "VIEILLE")
    res = testvm.switchover(cfg, h, "LNHC_Prod_2025_copie_X", rename_to="LNHC_Prod_2025",
                            base_url="https://odoo.lnhc.dz", actor="ada")
    assert calls == [("odoo", "odoo-stop"),
                     ("testvm", "db-unneutralize", "LNHC_Prod_2025_copie_X", "--base-url=https://odoo.lnhc.dz"),
                     ("testvm", "db-promote", "LNHC_Prod_2025_copie_X", "LNHC_Prod_2025"),
                     ("testvm", "vm-set-production")]
    assert "injoignable" in res["steps"][0] and res["db"] == "LNHC_Prod_2025"
    sw = h.kv_get("switchover")
    assert sw["active"] and sw["db"] == "LNHC_Prod_2025" and sw["by"] == "ada"
    assert sent and sent[0][0] == "critical"
    fresh = config_mod.load(cfg.path)
    assert fresh.targets["testvm"].is_production  # plus jamais de copie de test dessus
    with pytest.raises(OdooGuardError, match="production"):
        testvm.test_target(fresh, "testvm")


def test_agent_switch_verbs_refused_on_production(tmp_path):
    conf = tmp_path / "agent.conf"
    conf.write_text("ALLOW_TEST_DROP=no\n")
    script = tmp_path / "agent"
    script.write_text(open(os.path.join(ROOT, "server", "odooguard-agent")).read()
                      .replace("CONF=/etc/odooguard-agent.conf", f"CONF={conf}"))
    for cmd in ("db-unneutralize LNHC_Prod_2025", "vm-set-production"):
        r = subprocess.run(["bash", str(script)], env={**os.environ, "SSH_ORIGINAL_COMMAND": cmd},
                           capture_output=True, text=True, timeout=30)
        assert r.returncode == 1 and "réservé à la VM de test" in r.stderr
    for cmd, msg in (("odoo-events LNHC=abc", "horodatage invalide"), ("odoo-events --model=Bad", "modèle invalide")):
        r = subprocess.run(["bash", str(script)], env={**os.environ, "SSH_ORIGINAL_COMMAND": cmd},
                           capture_output=True, text=True, timeout=30)
        assert r.returncode == 1 and msg in r.stderr
