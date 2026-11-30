"""Préparation automatique de la VM de test, à l'image de server01.

1. **Amorçage** (une seule fois, avec un compte et un mot de passe saisis dans le
   tableau de bord, jamais enregistrés) : OdooGuard se connecte en SSH par mot de
   passe, passe root (``su`` ou ``sudo``), installe l'agent et autorise sa clé.
2. **Préparation** (par l'agent, sans mot de passe, refaite avant chaque test de
   restauration) : inventaire de server01 (``sysinfo``, lecture seule), puis sur la
   VM : même système, PostgreSQL de même version, Odoo de MÊME version, mêmes
   bibliothèques Python, wkhtmltopdf, configuration d'Odoo sûre (ni crons, ni
   courriels), puis modules de server01 depuis la dernière sauvegarde des fichiers.
3. **Contrôle** : Odoo répond sur la VM.

L'agent refuse ``provision`` et ``agent-update`` ailleurs que sur la VM de test
(``ALLOW_TEST_DROP=yes`` et aucun archivage pgBackRest).
"""

from __future__ import annotations

import io
import logging
import os
import pty
import re
import select
import shlex
import signal
import socket
import subprocess
import tarfile
import threading
import time
import urllib.error
import urllib.request

from odooguard.config import Config, Target
from odooguard.remote import Agent
from odooguard.util import OdooGuardError

log = logging.getLogger("odooguard")

SERVER_DIR = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "server")
CONF_DIR = os.path.join(os.path.dirname(SERVER_DIR), "conf")
STANDARD_ADDONS = re.compile(r"/odoo/addons/?$|/\.local/share/Odoo/addons(/|$)")
SSH_OPTS = ["-o", "StrictHostKeyChecking=accept-new", "-o", "ConnectTimeout=15",
            "-o", "PubkeyAuthentication=no", "-o", "PreferredAuthentications=password,keyboard-interactive",
            "-o", "NumberOfPasswordPrompts=1"]


def test_target(cfg: Config) -> Target:
    t = cfg.target(cfg.restore_test.target)
    if t.is_production or t.host == cfg.source.host:
        raise OdooGuardError("la VM de test pointe sur la production : refusé", "usage")
    return t


def local_ip_towards(host: str) -> str:
    """Adresse d'OdooGuard vue par la VM (source de la route vers elle)."""
    with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as s:
        s.connect((host, 22))
        return s.getsockname()[0]


# ------------------------------------------------------------------ amorçage par mot de passe
_PROMPT = re.compile(r"(password|mot de passe|OGSUDO)[^:\n]*:$", re.I)
_AUTH_FAIL = re.compile(r"Permission denied|Échec d'authentification|Authentication failure|"
                        r"Sorry, try again|Désolé, essayez de nouveau|incorrect password", re.I)


def _run_pty(cmd: list[str], answers: list[str], timeout: float = 600) -> tuple[int, str]:
    """Lance ``cmd`` dans un pseudo-terminal et répond aux invites de mot de passe
    dans l'ordre (ssh, puis su/sudo). Les mots de passe ne sont jamais journalisés."""
    pid, fd = pty.fork()
    if pid == 0:  # enfant
        os.environ["LC_ALL"] = "C.UTF-8"
        try:
            os.execvp(cmd[0], cmd)
        finally:
            os._exit(127)
    out, buf, given, done = [], "", 0, False
    deadline = time.monotonic() + timeout
    try:
        while time.monotonic() < deadline:
            r, _, _ = select.select([fd], [], [], 1)
            if not r:
                continue
            try:
                data = os.read(fd, 4096)
            except OSError:  # EIO : l'enfant a fermé le terminal
                data = b""
            if not data:
                done = True
                break
            text = data.decode("utf-8", "replace")
            out.append(text)
            buf = (buf + text)[-300:]
            fail = _AUTH_FAIL.search(buf)
            if fail:
                raise OdooGuardError(f"mot de passe refusé ({fail.group(0)})", "usage")
            last = buf.rstrip(" ").splitlines()[-1] if buf.strip() else ""
            if _PROMPT.search(last):
                if given >= len(answers):
                    raise OdooGuardError("mot de passe redemandé : refusé ?", "usage")
                os.write(fd, (answers[given] + "\n").encode())
                given += 1
                buf = ""
        if not done:
            raise OdooGuardError("délai dépassé pendant l'amorçage de la VM", "command")
    finally:
        if not done:
            try:
                os.kill(pid, signal.SIGTERM)
            except ProcessLookupError:
                pass
        _, status = os.waitpid(pid, 0)
        os.close(fd)
    return os.waitstatus_to_exitcode(status), "".join(out)


def bootstrap(cfg: Config, user: str, password: str, root_password: str = "") -> dict:
    """Installe l'agent sur la VM de test avec un compte à mot de passe (une fois)."""
    t = test_target(cfg)
    if not re.fullmatch(r"[a-z_][a-z0-9_.-]{0,31}", user or ""):
        raise OdooGuardError("nom d'utilisateur SSH invalide", "usage")
    if not password:
        raise OdooGuardError("mot de passe SSH manquant", "usage")
    pub = t.ssh_key + ".pub"
    if not os.path.exists(pub):
        raise OdooGuardError(f"clé publique d'OdooGuard absente : {pub}", "config")
    og_ip = local_ip_towards(t.host)
    remote_dir = f"/tmp/odooguard-boot-{os.getpid()}"
    dest = f"{user}@{t.host}"
    files = [os.path.join(SERVER_DIR, f) for f in
             ("odooguard-agent", "odooguard-provision", "odooguard-testvm-bootstrap")]
    files += [os.path.join(CONF_DIR, "odooguard-agent.conf.example"), pub]
    for f in files:
        if not os.path.exists(f):
            raise OdooGuardError(f"fichier d'installation absent : {f}", "config")
    log.info("connexion à %s (empreinte SSH enregistrée à la première connexion)", dest)
    code, out = _run_pty(["ssh", *SSH_OPTS, dest, f"mkdir -m 700 {remote_dir}"], [password], timeout=120)
    if code != 0:
        raise OdooGuardError(f"connexion SSH à {dest} impossible : {out.strip()[-300:]}", "command")
    code, out = _run_pty(["scp", "-q", *SSH_OPTS, *files, f"{dest}:{remote_dir}/"], [password], timeout=300)
    if code != 0:
        raise OdooGuardError(f"copie des fichiers vers {dest} impossible : {out.strip()[-300:]}", "command")
    script = f"bash {remote_dir}/odooguard-testvm-bootstrap {og_ip}; rc=$?; rm -rf {remote_dir}; exit $rc"
    if user == "root":
        remote, answers, how = script, [password], "root"
    elif root_password:
        remote, answers, how = f"su -c {shlex.quote(script)} root", [password, root_password], "su"
    else:
        remote, answers, how = f"sudo -S -p OGSUDO: bash -c {shlex.quote(script)}", [password, password], "sudo"
    log.info("installation de l'agent (élévation : %s)", how)
    code, out = _run_pty(["ssh", "-tt", *SSH_OPTS, dest, remote], answers, timeout=600)
    if "AMORCAGE-OK" not in out:
        hint = (" ; si le compte n'a pas sudo, renseigner le mot de passe root" if how == "sudo" else "")
        raise OdooGuardError(f"amorçage échoué (code {code}) : {out.strip()[-400:]}{hint}", "command")
    log.info("agent installé ; clé d'OdooGuard autorisée depuis %s", og_ip)
    # vérification immédiate par la clé
    Agent(t).call("odoo-status", timeout=60, check=False)
    return {"bootstrap": "ok", "elevation": how, "odooguard_ip": og_ip}


# ------------------------------------------------------------------ préparation par l'agent
def _tar(files: dict[str, bytes]) -> bytes:
    bio = io.BytesIO()
    with tarfile.open(fileobj=bio, mode="w") as tar:
        for name, data in files.items():
            info = tarfile.TarInfo(name)
            info.size, info.mode, info.mtime = len(data), 0o644, int(time.time())
            tar.addfile(info, io.BytesIO(data))
    return bio.getvalue()


def _send(agent: Agent, verb: str, payload: bytes | None = None, timeout: float = 7200,
          writer=None) -> str:
    """Envoie ``payload`` (ou ce qu'écrit ``writer(flux)``) à l'agent et journalise
    sa sortie au fil de l'eau."""
    cmd = agent._cmd(verb)
    proc = subprocess.Popen(cmd, stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.STDOUT)
    lines: list[str] = []

    def reader():
        assert proc.stdout is not None
        for raw in proc.stdout:
            line = raw.decode("utf-8", "replace").rstrip()
            lines.append(line)
            if line and not line.startswith("{"):
                log.info("%s", line)
    th = threading.Thread(target=reader, daemon=True)
    th.start()
    assert proc.stdin is not None
    try:
        if writer is not None:
            writer(proc.stdin)
        elif payload is not None:
            proc.stdin.write(payload)
    except BrokenPipeError:
        pass  # l'agent s'est arrêté : son message d'erreur suit
    finally:
        try:
            proc.stdin.close()
        except BrokenPipeError:
            pass
    try:
        code = proc.wait(timeout=timeout)
    except subprocess.TimeoutExpired:
        proc.kill()
        raise OdooGuardError(f"{verb} : délai dépassé", "command") from None
    th.join(timeout=30)
    if code != 0:
        raise OdooGuardError(f"{verb} en échec sur la VM : " + " | ".join(l for l in lines[-6:] if l), "command")
    return "\n".join(lines)


def _bundle_writer(files: dict[str, bytes], source: Target | None):
    """Écrit le plan puis, si ``source`` est donné, le paquet Odoo de server01
    (verbe odoo-package) sous ``odoo-pkg/``, en flux, sans fichier intermédiaire."""
    def write(stream):
        with tarfile.open(fileobj=stream, mode="w|") as out:
            for name, data in files.items():
                info = tarfile.TarInfo(name)
                info.size, info.mode, info.mtime = len(data), 0o644, int(time.time())
                out.addfile(info, io.BytesIO(data))
            if source is None:
                return
            src = subprocess.Popen(Agent(source)._cmd("odoo-package"), stdout=subprocess.PIPE,
                                   stderr=subprocess.PIPE)
            assert src.stdout is not None
            n = 0
            with tarfile.open(fileobj=src.stdout, mode="r|") as pkg:
                for m in pkg:
                    name = m.name.lstrip("./")
                    if not name or ".." in name.split("/"):
                        continue
                    m.name = "odoo-pkg/" + name
                    if m.islnk():
                        m.linkname = "odoo-pkg/" + m.linkname.lstrip("./")
                    out.addfile(m, pkg.extractfile(m) if m.isfile() else None)
                    n += 1
            err = src.stderr.read().decode(errors="replace") if src.stderr else ""
            if src.wait() != 0 or not n:
                raise OdooGuardError(f"paquet Odoo de server01 indisponible : {err.strip()[-300:]}", "command")
            log.info("paquet Odoo de server01 transmis (%d entrées)", n)
    return write


def agent_update(target: Target) -> None:
    files = {}
    for f in ("odooguard-agent", "odooguard-provision"):
        with open(os.path.join(SERVER_DIR, f), "rb") as fh:
            files[f] = fh.read()
    _send(Agent(target), "agent-update", _tar(files), timeout=300)


def module_dirs(addons_path: str) -> list[str]:
    """Dossiers de modules propres au LNHC (hors modules standard d'Odoo)."""
    return [p.strip() for p in addons_path.split(",")
            if p.strip().startswith("/") and not STANDARD_ADDONS.search(p.strip())]


def build_plan(inv: dict, pg_version: str, fallback: bool = False) -> dict[str, bytes]:
    odoo = inv.get("odoo") or ""
    if not odoo:
        raise OdooGuardError("version d'Odoo de server01 inconnue (agent de server01 à mettre à jour ?)", "command")
    series = ".".join(odoo.split(".")[:2])
    addons = inv.get("addons_path") or ""
    dirs = module_dirs(addons)
    plan = {
        "OS_ID": inv.get("os_id", ""), "OS_VERSION_ID": inv.get("version_id", ""),
        "CODENAME": inv.get("codename", ""), "PG_VERSION": pg_version,
        "ODOO_VERSION": odoo, "ODOO_SERIES": series,
        "WKHTML_PKG": inv.get("wkhtml_pkg", ""), "WKHTML_VERSION": inv.get("wkhtml_version", ""),
        "ADDONS_PATH": addons.replace(" ", ""), "MODULE_DIRS": " ".join(dirs),
        "ODOO_FALLBACK": "yes" if fallback else "no",
    }
    env = "".join(f"{k}={v}\n" for k, v in plan.items())
    return {"plan.env": env.encode(),
            "apt-python.txt": "\n".join(inv.get("apt_python") or []).encode(),
            "pip.txt": "\n".join(inv.get("pip") or []).encode()}


def web_check(target: Target, timeout: int = 180) -> str:
    if not target.odoo_url:
        return "adresse web d'Odoo non renseignée (Réglages → VM de test) : non testé"
    url = target.odoo_url.rstrip("/") + "/web/database/selector"
    deadline, last = time.monotonic() + timeout, ""
    while time.monotonic() < deadline:
        try:
            with urllib.request.urlopen(url, timeout=30) as r:
                if r.status == 200:
                    return f"Odoo répond : {url}"
                last = f"HTTP {r.status}"
        except urllib.error.HTTPError as exc:
            last = f"HTTP {exc.code}"
        except (urllib.error.URLError, OSError) as exc:
            last = str(getattr(exc, "reason", exc))
        time.sleep(5)
    raise OdooGuardError(f"Odoo ne répond pas sur {url} : {last}", "command")


def prepare(cfg: Config, auditor, *, fallback: bool = False, modules: bool = True) -> dict:
    """Met la VM de test à l'image de server01 (idempotent, sans mot de passe)."""
    from odooguard.restore import Restorer
    t = test_target(cfg)
    log.info("inventaire de server01 (lecture seule)")
    inv = Agent(cfg.source).call_json("sysinfo", timeout=300)
    log.info("server01 : %s %s, Odoo %s, PostgreSQL %s, %d paquets python3-*, %d bibliothèques pip",
             inv.get("os_id"), inv.get("version_id"), inv.get("odoo"), cfg.source.pg_version,
             len(inv.get("apt_python") or []), len(inv.get("pip") or []))
    log.info("mise à jour de l'agent de la VM de test")
    try:
        agent_update(t)
    except OdooGuardError as exc:
        text = str(exc)
        if "verbe inconnu" in text or "Permission denied" in text or "host key" in text.lower():
            raise OdooGuardError("la VM de test n'a pas encore l'agent à jour : lancer une fois "
                                 "« Préparer la VM » avec un compte et son mot de passe "
                                 f"(Réglages → VM de test). Détail : {text[-200:]}", "usage") from None
        raise
    try:
        vm_odoo = Agent(t).call_json("sysinfo", timeout=300).get("odoo", "")
    except OdooGuardError:
        vm_odoo = ""
    # Version absente ou différente : le paquet installé sur server01 est repris tel quel
    # (les anciennes versions ne sont plus téléchargeables sur nightly.odoo.com).
    source = cfg.source if vm_odoo != inv.get("odoo") else None
    if source is not None:
        log.info("Odoo %s sur la VM, %s sur server01 : reprise du paquet de server01",
                 vm_odoo or "absent", inv.get("odoo"))
    out = _send(Agent(t), "provision",
                writer=_bundle_writer(build_plan(inv, cfg.source.pg_version, fallback), source))
    summary = next((l for l in reversed(out.splitlines()) if l.startswith("{")), "{}")
    dirs = [d for d in module_dirs(inv.get("addons_path") or "")]
    pushed = []
    if modules and dirs:
        backed = [d for d in dirs if any(d == s or d.startswith(s.rstrip("/") + "/") for s in cfg.file_sources)]
        missing = sorted(set(dirs) - set(backed))
        if missing:
            log.warning("modules non sauvegardés (absents de file_sources) : %s", ", ".join(missing))
        if backed:
            log.info("modules de server01 depuis la dernière sauvegarde des fichiers : %s", ", ".join(backed))
            Restorer(cfg, auditor).push_files(target_name=t.name, when=None, paths=backed,
                                              force=True, confirm=None)
            pushed = backed
    Agent(t).call("odoo-start", timeout=120, check=False)
    import json
    res = json.loads(summary)
    res.update(modules=pushed, odoo_production=inv.get("odoo"), web=web_check(t))
    log.info("%s", res["web"])
    res["message"] = (f"VM de test prête : Odoo {res.get('odoo')} (server01 : {inv.get('odoo')}), "
                      f"{res.get('changes', 0)} changement(s), {res.get('warnings', 0)} avertissement(s), "
                      f"{len(pushed)} dossier(s) de modules")
    return res
