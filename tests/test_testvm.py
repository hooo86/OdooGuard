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
def test_odoo_package_rebuilds_installable_deb(tmp_path, monkeypatch):
    """odoo-package (appliqué ici au petit paquet « hostname ») -> flux -> deb valide, sans /etc."""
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
    buf = io.BytesIO()
    testvm._bundle_writer({"plan.env": b"A=1\n"}, testvm.Target("odoo", "x"))(buf)
    buf.seek(0)
    with tarfile.open(fileobj=buf) as t:
        names = t.getnames()
        t.extractall(tmp_path / "out", filter="fully_trusted")
    assert "plan.env" in names and "odoo-pkg/DEBIAN/control" in names
    assert not any(n.startswith("odoo-pkg/etc") for n in names)
    control = (tmp_path / "out/odoo-pkg/DEBIAN/control").read_text()
    assert "Status:" not in control and "Package: hostname" in control
    deb = tmp_path / "x.deb"
    r = subprocess.run(["dpkg-deb", "-Zgzip", "-z1", "--root-owner-group", "--build",
                        str(tmp_path / "out/odoo-pkg"), str(deb)], capture_output=True, text=True)
    assert r.returncode == 0, r.stderr
