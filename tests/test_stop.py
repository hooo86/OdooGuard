"""Arrêt d'une tâche en cours : travaux du tableau de bord, services systemd, processus."""

import os
import signal
import subprocess
import sys
import time

import pytest

from odooguard import jobs
from odooguard.history import History
from odooguard.util import OdooGuardError, Result


def test_cancel_queued_and_running(cfg):
    h = History(cfg.history_db)
    a = h.job_create("ada", "admin", "restore-test", {})
    assert h.job_request_cancel(a, "ada") == "cancelled"
    assert h.job_get(a)["status"] == "cancelled" and "avant son démarrage" in h.job_get(a)["error"]
    b = h.job_create("ada", "admin", "restore-test", {})
    h.job_claim()
    assert h.job_request_cancel(b, "bob") == "cancel-requested" and h.job_get(b)["cancel_requested"] == "bob"
    assert h.job_request_cancel(a, "ada") == "cancelled"  # déjà fini : inchangé
    assert h.job_request_cancel(999, "x") == "absent"


def test_claim_control_jobs_only(cfg):
    h = History(cfg.history_db)
    h.job_create("ada", "admin", "restore-test", {})
    stop = h.job_create("ada", "operateur", "task-stop", {"pid": 1})
    assert h.job_claim(kinds=jobs.CONTROL_JOBS)["id"] == stop
    assert h.job_claim(kinds=jobs.CONTROL_JOBS) is None


def test_stoppable_units():
    ok = ["odooguard-backup-db@full.service", "odooguard-copy.service", "odooguard-verify@quick.service",
          "odooguard-self-backup.service", "odooguard-restore-test.service", "odooguard-backup-files.service"]
    ko = ["odooguard-walreceiver.service", "odooguard-web.service", "odooguard-jobs.service", "sshd.service",
          "odooguard-backup-db@x.service", "odooguard-copy.service; rm"]
    assert all(jobs.STOPPABLE_UNIT.match(u) for u in ok) and not any(jobs.STOPPABLE_UNIT.match(u) for u in ko)


def test_stop_task_systemd_unit(cfg, monkeypatch):
    h = History(cfg.history_db)
    jobs._state_dir[0] = cfg.state_dir
    rid = h.start("copy:nas1", "copy")
    pid = os.getpid()
    calls = []
    import odooguard.util as util
    monkeypatch.setattr(util, "unit_of_pid", lambda p: "odooguard-copy.service")
    monkeypatch.setattr(util, "run", lambda cmd, **k: calls.append(cmd) or Result(0, "", "", 0))
    r = jobs.stop_task(h, pid, "ada")
    assert calls == [["sudo", "-n", "/usr/bin/systemctl", "stop", "--no-block", "odooguard-copy.service"]]
    assert "interrompue" in r["message"]
    monkeypatch.setattr(util, "unit_of_pid", lambda p: "odooguard-walreceiver.service")
    with pytest.raises(OdooGuardError, match="ne peut pas"):
        jobs.stop_task(h, pid, "ada")
    with pytest.raises(OdooGuardError, match="introuvable"):
        jobs.stop_task(h, 424242, "ada")  # pid inconnu : refusé (pas de signal à n'importe qui)
    h.finish(rid, "success")


def test_stop_task_plain_process(cfg, monkeypatch):
    """Tâche lancée à la main (sans systemd) : signal d'arrêt au processus."""
    h = History(cfg.history_db)
    jobs._state_dir[0] = cfg.state_dir
    proc = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(60)"])
    import odooguard.util as util
    monkeypatch.setattr(util, "unit_of_pid", lambda p: "")
    with h._conn() as c:
        c.execute("INSERT INTO runs(component, kind, started_at, status, pid) VALUES ('files','snapshot',?,'running',?)",
                  (time.time(), proc.pid))
    jobs.stop_task(h, proc.pid, "ada")
    assert proc.wait(timeout=10) == -signal.SIGTERM


def test_worker_stops_running_job(cfg, monkeypatch):
    """Vrai service des travaux (processus enfant par travail) : arrêt d'un travail long."""
    from odooguard import restoretest

    def long_run(self, **kw):
        time.sleep(120)
    monkeypatch.setattr(restoretest.RestoreTester, "run", long_run)
    h = History(cfg.history_db)
    jid = h.job_create("ada", "operateur", "restore-test", {})
    wpid = os.fork()
    if wpid == 0:
        try:
            jobs.worker(cfg, History(cfg.history_db), interval=0.2)
        finally:
            os._exit(0)
    try:
        deadline = time.time() + 20
        while time.time() < deadline and not (h.job_get(jid) or {}).get("pid"):
            time.sleep(0.2)
        job = h.job_get(jid)
        assert job["status"] == "running" and job["pid"]
        # une commande d'arrêt est traitée pendant que le travail long tourne
        assert h.job_request_cancel(jid, "ada") == "cancel-requested"
        while time.time() < deadline and h.job_get(jid)["status"] == "running":
            time.sleep(0.2)
        job = h.job_get(jid)
        assert job["status"] == "cancelled" and job["error"] == "arrêté par ada"
        with pytest.raises(ProcessLookupError):
            for _ in range(50):
                os.kill(job["pid"], 0)
                time.sleep(0.1)
        assert "travail arrêté (ada)" in open(job["log_path"]).read()
    finally:
        os.kill(wpid, signal.SIGKILL)
        os.waitpid(wpid, 0)
