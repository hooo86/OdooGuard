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
import tempfile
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


def test_target(cfg: Config, name: str | None = None) -> Target:
    """VM de test visée (défaut : la VM de test par défaut, [restore_test] target)."""
    name = name or cfg.restore_test.target
    if name not in cfg.targets:
        raise OdooGuardError(f"VM de test inconnue : {name!r}", "usage")
    t = cfg.target(name)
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


def bootstrap(cfg: Config, user: str, password: str, root_password: str = "", target_name: str | None = None) -> dict:
    """Installe l'agent sur la VM de test avec un compte à mot de passe (une fois)."""
    t = test_target(cfg, target_name)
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
             ("odooguard-agent", "odooguard-provision", "odooguard-odoo", "odooguard-testvm-bootstrap")]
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


def _bundle_writer(files: dict[str, bytes], deb: str | None):
    """Écrit le plan puis, si besoin, le paquet Odoo (``odoo.deb``) dans le flux tar."""
    def write(stream):
        with tarfile.open(fileobj=stream, mode="w|") as out:
            for name, data in files.items():
                info = tarfile.TarInfo(name)
                info.size, info.mode, info.mtime = len(data), 0o644, int(time.time())
                out.addfile(info, io.BytesIO(data))
            if deb:
                out.add(deb, arcname="odoo.deb", recursive=False)
    return write


# ------------------------------------------------------------------ paquet Odoo sauvegardé
# Le paquet Odoo de server01 est reconstitué (verbe odoo-package) et rangé DANS le miroir
# des fichiers : il entre donc dans chaque instantané restic et dans les copies NAS.
# La version exacte d'Odoo reste ainsi réinstallable même si server01 est détruit et
# qu'elle n'est plus téléchargeable chez Odoo.
PACKAGES_SUBDIR = "_paquets"
KEEP_PACKAGES = 3


def packages_dir(cfg: Config) -> str:
    return os.path.join(cfg.mirror_dir, PACKAGES_SUBDIR)


def odoo_deb_path(cfg: Config, version: str) -> str:
    if not re.fullmatch(r"[0-9A-Za-z.+~:-]+", version or ""):
        raise OdooGuardError(f"version d'Odoo invalide : {version!r}", "usage")
    return os.path.join(packages_dir(cfg), f"odoo_{version.replace(':', '%3a')}_all.deb")


def save_odoo_package(cfg: Config, version: str | None = None) -> str:
    """Reconstitue le paquet Odoo installé sur server01 et le range dans le miroir
    (si cette version n'y est pas déjà). Renvoie le chemin du .deb."""
    if version is None:
        version = Agent(cfg.source).call_json("sysinfo", timeout=300).get("odoo", "")
    dest = odoo_deb_path(cfg, version)
    if os.path.exists(dest):
        return dest
    os.makedirs(packages_dir(cfg), exist_ok=True)
    work = tempfile.mkdtemp(prefix="odoo-package-", dir=cfg.staging_dir if os.path.isdir(cfg.staging_dir) else None)
    try:
        root = os.path.join(work, "pkg")
        os.makedirs(root)
        src = subprocess.Popen(Agent(cfg.source)._cmd("odoo-package"), stdout=subprocess.PIPE,
                               stderr=subprocess.PIPE)
        tar = subprocess.run(["tar", "-x", "-C", root, "--no-same-owner", "-f", "-"], stdin=src.stdout,
                             capture_output=True)
        assert src.stdout is not None and src.stderr is not None
        src.stdout.close()
        err = src.stderr.read().decode(errors="replace")
        if src.wait() != 0 or tar.returncode != 0:
            raise OdooGuardError("reconstitution du paquet Odoo de server01 impossible : "
                                 f"{(err or tar.stderr.decode(errors='replace')).strip()[-300:]}", "command")
        tmp = dest + ".tmp"
        res = subprocess.run(["dpkg-deb", "-Zxz", "--root-owner-group", "--build", root, tmp],
                             capture_output=True, text=True)
        if res.returncode != 0:
            raise OdooGuardError(f"construction du paquet Odoo impossible : {res.stderr.strip()[-300:]}", "command")
        got = subprocess.run(["dpkg-deb", "-f", tmp, "Version"], capture_output=True, text=True).stdout.strip()
        if got != version:
            os.remove(tmp)
            raise OdooGuardError(f"paquet reconstitué en version {got}, {version} attendue", "command")
        os.replace(tmp, dest)
        log.info("paquet Odoo %s sauvegardé : %s (%d Mio)", version, dest, os.path.getsize(dest) >> 20)
    finally:
        subprocess.run(["rm", "-rf", work], check=False)
    old = sorted((f for f in os.listdir(packages_dir(cfg)) if f.startswith("odoo_") and f.endswith(".deb")),
                 key=lambda f: os.path.getmtime(os.path.join(packages_dir(cfg), f)), reverse=True)
    for f in old[KEEP_PACKAGES:]:
        os.remove(os.path.join(packages_dir(cfg), f))
    return dest


def inventory(cfg: Config) -> dict:
    """Inventaire de server01 : en direct (sysinfo) ou, si server01 ne répond pas,
    depuis son export dans la dernière sauvegarde des fichiers."""
    try:
        inv = Agent(cfg.source).call_json("sysinfo", timeout=300)
        if inv.get("odoo"):
            inv["source"] = "server01 (en direct)"
            return inv
    except OdooGuardError as exc:
        log.warning("server01 ne répond pas (%s) : inventaire tiré de la dernière sauvegarde",
                    str(exc).splitlines()[-1][:200])
    from odooguard.files import mirror_path
    d = mirror_path(cfg, "/var/lib/odooguard-export")

    def read(name):
        try:
            with open(os.path.join(d, name), encoding="utf-8", errors="replace") as fh:
                return fh.read()
        except OSError:
            return ""
    pkgs = {}
    for line in read("dpkg-packages.tsv").splitlines():
        parts = line.split("\t")
        if len(parts) >= 3 and "installed" in parts[2] and not parts[2].startswith("deinstall"):
            pkgs[parts[0]] = parts[1]
    debian = re.search(r"debian:\s*(\d+)", read("system.txt"))
    addons = re.search(r"addons_path\s*=\s*(.+)", read("odoo-conf-public.txt"))
    wk = next((p for p in ("wkhtmltox", "wkhtmltopdf") if p in pkgs), "")
    inv = {"os_id": "debian" if debian else "", "version_id": debian.group(1) if debian else "",
           "codename": "", "odoo": read("odoo-version.txt").strip() or pkgs.get("odoo", ""),
           "wkhtml_pkg": wk, "wkhtml_version": pkgs.get(wk, ""),
           "addons_path": addons.group(1).strip() if addons else "",
           "apt_python": sorted(p for p in pkgs if p.startswith("python3-")),
           "pip": [l for l in read("pip-freeze-system.txt").splitlines() if "==" in l],
           "source": f"dernière sauvegarde ({d})"}
    if not inv["odoo"]:
        raise OdooGuardError("server01 injoignable et aucun inventaire dans la sauvegarde des fichiers", "command")
    return inv


def agent_update(target: Target) -> None:
    files = {}
    for f in ("odooguard-agent", "odooguard-provision", "odooguard-odoo"):
        with open(os.path.join(SERVER_DIR, f), "rb") as fh:
            files[f] = fh.read()
    out = _send(Agent(target), "agent-update", _tar(files), timeout=300)
    if '"helper": true' not in out:
        # Ancien agent : il ne connaît que deux fichiers ; le nouvel agent, maintenant en
        # place, installe odooguard-odoo au second envoi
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


def push_modules(cfg: Config, auditor, t: Target, when=None, inv: dict | None = None) -> list[str]:
    """Modules du LNHC copiés sur la VM depuis la sauvegarde des fichiers À L'INSTANT ``when``
    (le plus proche, antérieur) : le code des modules correspond à celui de la base restaurée
    à cet instant. Sans ``when`` : la dernière sauvegarde."""
    from odooguard.restore import Restorer
    from odooguard.util import fmt_time
    inv = inv or inventory(cfg)
    dirs = module_dirs(inv.get("addons_path") or "")
    backed = [d for d in dirs if any(d == s or d.startswith(s.rstrip("/") + "/") for s in cfg.file_sources)]
    missing = sorted(set(dirs) - set(backed))
    if missing:
        log.warning("modules non sauvegardés (absents de file_sources) : %s", ", ".join(missing))
    if not backed:
        return []
    log.info("modules de server01 %s : %s",
             f"tels qu'au {fmt_time(when)} (même instant que la base)" if when else "depuis la dernière sauvegarde",
             ", ".join(backed))
    Restorer(cfg, auditor).push_files(target_name=t.name, when=when, paths=backed, force=True, confirm=t.name)
    return backed


def prepare(cfg: Config, auditor, *, fallback: bool = False, modules: bool = True,
            target_name: str | None = None, when=None) -> dict:
    """Met la VM de test à l'image de server01 (idempotent, sans mot de passe).
    ``when`` : instant de la base qui sera restaurée (modules pris à ce même instant)."""
    from odooguard.restore import Restorer
    t = test_target(cfg, target_name)
    log.info("inventaire de server01 (lecture seule)")
    inv = inventory(cfg)
    log.info("server01 (%s) : %s %s, Odoo %s, PostgreSQL %s, %d paquets python3-*, %d bibliothèques pip",
             inv["source"], inv.get("os_id"), inv.get("version_id"), inv.get("odoo"), cfg.source.pg_version,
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
    # Version absente ou différente : paquet de server01 SAUVEGARDÉ par OdooGuard (les
    # anciennes versions ne sont plus téléchargeables ; server01 peut être en panne).
    deb = None
    if vm_odoo != inv.get("odoo"):
        deb = odoo_deb_path(cfg, inv["odoo"])
        if not os.path.exists(deb):
            try:
                deb = save_odoo_package(cfg, inv["odoo"])
            except OdooGuardError as exc:
                log.warning("paquet Odoo %s absent des sauvegardes et server01 indisponible (%s) : "
                            "téléchargement chez Odoo tenté", inv["odoo"], str(exc)[:200])
                deb = None
        if deb:
            log.info("Odoo %s sur la VM, %s sur server01 : installation du paquet sauvegardé (%s)",
                     vm_odoo or "absent", inv["odoo"], os.path.basename(deb))
    out = _send(Agent(t), "provision",
                writer=_bundle_writer(build_plan(inv, cfg.source.pg_version, fallback), deb))
    summary = next((l for l in reversed(out.splitlines()) if l.startswith("{")), "{}")
    pushed = push_modules(cfg, auditor, t, when, inv) if modules else []
    Agent(t).call("odoo-start", timeout=120, check=False)
    import json
    res = json.loads(summary)
    # Texte des avertissements de la préparation (rapport du test, page de détail)
    res["warning_lines"] = [l.split("[!!]", 1)[1].strip() for l in out.splitlines() if "[!!]" in l][:20]
    res.update(modules=pushed, odoo_production=inv.get("odoo"), web=web_check(t))
    log.info("%s", res["web"])
    res["message"] = (f"{t.label or t.name} prête : Odoo {res.get('odoo')} (server01 : {inv.get('odoo')}), "
                      f"{res.get('changes', 0)} changement(s), {res.get('warnings', 0)} avertissement(s), "
                      f"{len(pushed)} dossier(s) de modules")
    return res


# ------------------------------------------------------------------ bases de la VM de test
KV_COPIES = "testvm:copies"


def kv_copies(name: str) -> str:
    return f"{KV_COPIES}:{name}"


def copy_kind(name: str) -> str:
    if name.startswith("ogtest_"):
        return "test automatique"
    if "_avant_restauration_" in name:
        return "ancienne base (renommée)"
    if "_restauree_" in name:
        return "restaurée (mise en production non faite)"
    if "_copie_" in name:
        return "copie (assistant)"
    return "autre"


def _agent_ready(t: Target) -> Agent:
    """Agent de la VM de test à jour (verbes de gestion des copies)."""
    try:
        agent_update(t)
    except OdooGuardError as exc:
        if "verbe inconnu" in str(exc):
            raise OdooGuardError("l'agent de la VM de test est trop ancien : lancer une fois « Préparer la VM » "
                                 "avec un compte et son mot de passe (Réglages → VM de test)", "usage") from None
        raise
    return Agent(t)


def list_copies(cfg: Config, history, target_name: str | None = None) -> dict:
    t = test_target(cfg, target_name)
    data = _agent_ready(t).call_json("db-list-copies", timeout=900)
    for d in data.get("databases", []):
        d["kind"] = copy_kind(d["name"])
    data["ts"] = time.time()
    history.kv_put(kv_copies(t.name), data)
    total = sum((d.get("size") or 0) + (d.get("filestore") or 0) for d in data.get("databases", [])) + \
        sum(o.get("filestore") or 0 for o in data.get("orphans", []))
    from odooguard.util import fmt_size
    msg = (f"{len(data.get('databases', []))} base(s) et {len(data.get('orphans', []))} dossier(s) de pièces "
           f"jointes orphelin(s) sur {t.label or t.name}, {fmt_size(total)} au total")
    log.info("%s", msg)
    return {"message": msg}


def drop_copies(cfg: Config, history, names: list[str], target_name: str | None = None) -> dict:
    t = test_target(cfg, target_name)
    if not names:
        raise OdooGuardError("aucune base sélectionnée", "usage")
    known = history.kv_get(kv_copies(t.name)) or {}
    allowed = {d["name"] for d in known.get("databases", [])} | {o["name"] for o in known.get("orphans", [])}
    agent = _agent_ready(t)
    dropped, errors = [], []
    for n in names:
        if n not in allowed:
            errors.append(f"{n} : absente de la dernière liste (actualiser)")
            continue
        try:
            agent.call("db-drop-copy", n, timeout=1800)
            dropped.append(n)
            log.info("supprimée sur la VM de test : %s", n)
        except OdooGuardError as exc:
            errors.append(f"{n} : {str(exc).splitlines()[-1][:200]}")
    list_copies(cfg, history, t.name)
    msg = f"{len(dropped)} supprimée(s) sur {t.label or t.name}" + (f" ; échecs : {' ; '.join(errors)}" if errors else "")
    if errors and not dropped:
        raise OdooGuardError(msg, "command")
    return {"message": msg, "dropped": dropped}


# ------------------------------------------------------------------ neutralisation et bascule
def _copy_info(history, t: Target, name: str) -> dict:
    known = history.kv_get(kv_copies(t.name)) or {}
    info = next((d for d in known.get("databases", []) if d.get("name") == name), None)
    if info is None:
        raise OdooGuardError(f"{name} : absente de la dernière liste des bases de {t.label or t.name} "
                             "(actualiser la liste)", "usage")
    return info


def neutralize_copy(cfg: Config, history, name: str, target_name: str | None = None) -> dict:
    """Neutralise une base de la VM de test (réversible : voir switchover)."""
    t = test_target(cfg, target_name)
    _copy_info(history, t, name)
    res = _agent_ready(t).call_json("neutralize", name, timeout=1800)
    snap = res.get("snapshot") or {}
    list_copies(cfg, history, t.name)
    msg = f"« {name} » neutralisée sur {t.label or t.name} : courriels, tâches planifiées et paiements coupés"
    if snap.get("reversible"):
        changed = ", ".join(f"{k} ({v})" for k, v in (snap.get("changed") or {}).items())
        msg += f" ; réversible (changements notés : {changed or 'aucun'})"
    else:
        msg += " ; NON réversible (agent ou Odoo sans instantané : la bascule devra tout réactiver)"
    if res.get("orphan_assets"):
        msg += f" ; règles d'interface orphelines désactivées : {res['orphan_assets']}"
    return {"message": msg, "db": name, "reversible": bool(snap.get("reversible"))}


def switchover(cfg: Config, history, name: str, target_name: str | None = None, *, rename_to: str = "",
               stop_source: bool = True, base_url: str = "", legacy: bool = False, actor: str = "") -> dict:
    """Bascule de la production sur une base de la VM de test (server01 en panne).

    1. Odoo arrêté sur server01 s'il répond (sinon : deux productions enverraient des courriels) ;
    2. fin de la neutralisation (état d'avant rétabli, bandeau retiré, base ouverte à Odoo) ;
    3. renommage éventuel sous le nom de production (l'ancienne base est renommée, jamais supprimée) ;
    4. VM protégée comme une production (plus de suppression de base, ni de test de restauration) ;
    5. OdooGuard : la VM devient une cible de production, bandeau sur le tableau de bord.
    """
    from odooguard import notify, settings
    from odooguard.restore import validate_db_name
    t = test_target(cfg, target_name)
    info = _copy_info(history, t, name)
    if info.get("neutralized") and not info.get("reversible") and not legacy:
        raise OdooGuardError(f"{name} a été neutralisée sans instantané (ancienne version) : cocher le "
                             "rétablissement générique, ou refaire la restauration", "usage")
    if rename_to:
        validate_db_name(rename_to)
    if base_url and not re.match(r"^https?://[A-Za-z0-9.:/_-]+$", base_url):
        raise OdooGuardError(f"adresse publique invalide : {base_url!r}", "usage")
    steps: list[str] = []
    agent = _agent_ready(t)
    if stop_source:
        try:
            Agent(cfg.source).call("odoo-stop", timeout=120)
            steps.append(f"Odoo arrêté sur {cfg.source.host}")
        except OdooGuardError as exc:
            steps.append(f"{cfg.source.host} injoignable ({str(exc).splitlines()[-1][:120]}) : s'assurer qu'Odoo "
                         "n'y redémarre pas")
        log.info("%s", steps[-1])
    args = [name] + (["--legacy"] if legacy else []) + ([f"--base-url={base_url}"] if base_url else [])
    res = agent.call_json("db-unneutralize", *args, timeout=1800)
    restored = ", ".join(f"{k} ({v})" for k, v in (res.get("restored") or {}).items())
    steps.append("fin de la neutralisation : " + (restored or "rien à rétablir") +
                 ("" if not res.get("notes") else " ; " + " ; ".join(res["notes"])))
    log.info("%s", steps[-1])
    final = name
    if rename_to and rename_to != name:
        r = agent.call_json("db-promote", name, rename_to, timeout=1800)
        final = rename_to
        steps.append(f"base renommée {name} → {rename_to}" +
                     (f" (ancienne {rename_to} conservée sous {r['previous']})" if r.get("previous") else ""))
        log.info("%s", steps[-1])
    agent.call_json("vm-set-production", timeout=120)
    steps.append(f"{t.label or t.name} protégée comme une production (plus aucune suppression de base)")
    log.info("%s", steps[-1])
    note = settings.mark_target_production(cfg, t.name)
    if note:
        steps.append(note)
    record = {"active": True, "vm": t.name, "vm_label": t.label or t.name, "host": t.host, "db": final,
              "odoo_url": t.odoo_url, "base_url": base_url, "at": time.time(), "by": actor or "?",
              "source_host": cfg.source.host, "steps": steps}
    history.kv_put("switchover", record)
    msg = (f"production basculée sur {t.label or t.name} ({t.host}), base {final} : rediriger les utilisateurs "
           f"vers {base_url or t.odoo_url or t.host}")
    notify.dispatch(cfg, "critical", f"bascule de la production sur {t.label or t.name}",
                    msg + "\n\n" + "\n".join(f"- {s}" for s in steps) +
                    "\n\nÀ faire : tableau de bord, bandeau « Production basculée ».",
                    key="switchover", history=history, category="services")
    return {"message": msg, "steps": steps, "db": final, "vm": t.name}
