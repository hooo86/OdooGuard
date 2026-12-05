"""Progression des sauvegardes en cours (affichée par le tableau de bord).

Chaque opération longue écrit ``<state_dir>/progress/<composant>.json`` :
phase, pourcentage, octets traités / total, vitesse, temps restant estimé.
Le fichier est remplacé atomiquement à chaque mise à jour, et supprimé à la
fin de l'opération (réussie ou non). Le service web le lit seulement.
"""

from __future__ import annotations

import json
import os
import re
import threading
import time

STALE_AFTER = 180  # sans mise à jour depuis 3 min : opération probablement interrompue


class Progress:
    def __init__(self, state_dir: str, component: str, label: str):
        self.dir = os.path.join(state_dir, "progress")
        os.makedirs(self.dir, exist_ok=True)
        self.path = os.path.join(self.dir, re.sub(r"[^a-z0-9_.-]", "_", component.lower()) + ".json")
        from odooguard.util import unit_of_pid
        self.data = {"component": component, "label": label, "started_at": time.time(),
                     "pid": os.getpid(), "unit": unit_of_pid(os.getpid()),
                     "phase": "", "percent": None, "bytes_done": None, "bytes_total": None,
                     "speed_bps": None, "eta_s": None, "files_done": None, "files_total": None}
        self._last = (time.time(), 0)
        self._phase_start = time.time()
        self._lock = threading.Lock()
        self._written = 0.0

    def update(self, *, phase: str | None = None, percent: float | None = None,
               bytes_done: float | None = None, bytes_total: float | None = None,
               speed_bps: float | None = None, eta_s: float | None = None, files_done: int | None = None,
               files_total: int | None = None, force: bool = False) -> None:
        with self._lock:
            now = time.time()
            if phase is not None and phase != self.data["phase"]:
                self.data.update(phase=phase, percent=None, bytes_done=None, bytes_total=None,
                                 speed_bps=None, eta_s=None, files_done=None, files_total=None)
                self._last = (now, 0)
                self._phase_start = now
                force = True
            if bytes_total:
                self.data["bytes_total"] = bytes_total
            if files_total:
                self.data["files_total"] = files_total
                self.data["files_done"] = files_done
                # Copie incrémentale : la plupart des fichiers sont déjà à destination ; le
                # pourcentage d'octets de rsync (rapporté au volume total) reste alors proche
                # de 0. La part des fichiers examinés est bien plus représentative.
                if percent is not None and files_done is not None and not self.data["bytes_total"]:
                    percent = max(percent, 100.0 * files_done / files_total)
            if bytes_done is not None:
                t0, b0 = self._last
                if speed_bps is None and now - t0 >= 5 and bytes_done >= b0:
                    inst = (bytes_done - b0) / (now - t0)
                    prev = self.data["speed_bps"]
                    speed_bps = inst if prev is None else 0.6 * prev + 0.4 * inst  # lissage
                    self._last = (now, bytes_done)
                self.data["bytes_done"] = bytes_done
                total = self.data["bytes_total"]
                if percent is None and total:
                    percent = 100.0 * bytes_done / total
            if percent is not None:
                self.data["percent"] = max(0.0, min(100.0, percent))
            if speed_bps is not None:
                self.data["speed_bps"] = speed_bps
            if eta_s is not None:
                self.data["eta_s"] = eta_s
            elif self.data["speed_bps"] and self.data["bytes_total"] and self.data["bytes_done"] is not None:
                self.data["eta_s"] = max(0.0, (self.data["bytes_total"] - self.data["bytes_done"])
                                         / self.data["speed_bps"])
            elif self.data["percent"] and self.data["percent"] >= 1:
                # Sans total connu : extrapolation à partir du pourcentage de la phase
                elapsed = now - self._phase_start
                self.data["eta_s"] = elapsed * (100 - self.data["percent"]) / self.data["percent"]
            if force or now - self._written >= 2:
                self._write(now)

    def _write(self, now: float) -> None:
        self.data["updated_at"] = now
        tmp = self.path + ".tmp"
        with open(tmp, "w", encoding="utf-8") as fh:
            json.dump(self.data, fh)
        os.chmod(tmp, 0o644)
        os.replace(tmp, self.path)
        self._written = now

    def close(self) -> None:
        try:
            os.remove(self.path)
        except FileNotFoundError:
            pass

    def __enter__(self):
        self._write(time.time())
        return self

    def __exit__(self, *exc):
        self.close()
        return False


def read_all(state_dir: str) -> list[dict]:
    d = os.path.join(state_dir, "progress")
    out = []
    try:
        names = sorted(os.listdir(d))
    except FileNotFoundError:
        return out
    now = time.time()
    for n in names:
        if not n.endswith(".json"):
            continue
        try:
            with open(os.path.join(d, n), encoding="utf-8") as fh:
                p = json.load(fh)
        except (OSError, ValueError):
            continue
        age = now - p.get("updated_at", 0)
        from odooguard.util import pid_alive
        orphan = (age > 6 * 3600  # reste d'une opération tuée sans nettoyage
                  or (p.get("pid") and not pid_alive(p["pid"]))  # processus terminé (arrêt, redémarrage)
                  # ancienne carte sans numéro de processus, figée depuis 15 min
                  or (not p.get("pid") and age > 900))
        if orphan:
            try:
                os.remove(os.path.join(d, n))
            except OSError:
                pass
            continue
        p["stale"] = age > STALE_AFTER
        p["elapsed_s"] = now - p.get("started_at", now)
        out.append(p)
    return out


# ------------------------------------------------------------------ analyse des sorties
RSYNC_PROGRESS_RE = re.compile(
    r"^\s*(\d[\d,.'\u00a0\u202f]*)\s+(\d{1,3})%\s+([\d.,]+)([kMGT]?B)/s\s+(\d+:\d{2}:\d{2})")
RSYNC_CHK_RE = re.compile(r"(?:to|ir)-chk=(\d+)/(\d+)")
_UNITS = {"B": 1, "kB": 1024, "MB": 1024**2, "GB": 1024**3, "TB": 1024**4}


def parse_rsync_progress(line: str) -> dict | None:
    """Ligne de « rsync --info=progress2 » : octets, %, vitesse, temps."""
    m = RSYNC_PROGRESS_RE.match(line)
    if not m:
        return None
    # Séparateur des milliers selon la langue du système : « 8,123,456 » (anglais),
    # « 8.123.456 » (français : rsync prend le point quand la virgule est décimale)...
    done = float(re.sub(r"\D", "", m.group(1)))
    pct = float(m.group(2))
    speed = float(m.group(3).replace(",", ".")) * _UNITS.get(m.group(4), 1)
    # Pas de total déduit du pourcentage (arrondi à l'unité : trop imprécis au début)
    out = {"bytes_done": done, "percent": pct, "speed_bps": speed}
    chk = RSYNC_CHK_RE.search(line)
    if chk:  # « to-chk=reste/total » : fichiers restant à examiner (liste complète connue)
        left, total = int(chk.group(1)), int(chk.group(2))
        if total:
            out.update(files_done=total - left, files_total=total)
    return out


def parse_restic_status(line: str) -> dict | None:
    """Ligne JSON « status » de « restic backup --json »."""
    if not line.startswith("{"):
        return None
    try:
        msg = json.loads(line)
    except ValueError:
        return None
    if msg.get("message_type") != "status":
        return None
    elapsed = msg.get("seconds_elapsed") or 0
    done = msg.get("bytes_done") or 0
    return {"percent": 100.0 * (msg.get("percent_done") or 0.0), "bytes_done": done,
            "bytes_total": msg.get("total_bytes"),
            "speed_bps": done / elapsed if elapsed else None,
            "eta_s": msg.get("seconds_remaining")}


class PhasedEstimate:
    """Avancement d'une opération en étapes (restauration), estimé d'après la durée de
    chaque étape lors de la dernière exécution réussie et, pendant un transfert, d'après
    le volume transféré la dernière fois et le débit mesuré.

    ``reference`` : {"<étape>_s": durée, "transfer_bytes": volume} de la dernière fois.
    Sans référence : barre indéterminée, débit et volume seuls ; la durée de chaque étape
    est enregistrée (``timings()``) pour estimer la suivante."""

    def __init__(self, progress: "Progress", phases: list[tuple[str, str]], reference: dict | None):
        self.p = progress
        self.phases = phases
        self.ref = reference or {}
        known = all(self.ref.get(f"{k}_s") is not None for k, _ in phases)
        # une étape très courte la dernière fois (0 s) reste une étape connue : 1 s minimum
        self.expected = {k: max(float(self.ref.get(f"{k}_s") or 0), 1.0) for k, _ in phases}
        self.total = sum(self.expected.values()) if known else 0.0
        self.current = None
        self.t_phase = time.monotonic()
        self.t0 = time.monotonic()
        self.durations: dict[str, float] = {}
        self.bytes = 0
        self._stop = threading.Event()
        if self.total:
            self.p.data["expected_s"] = round(self.total)
        self._thread = threading.Thread(target=self._tick, daemon=True)
        self._thread.start()

    def phase(self, key: str) -> None:
        now = time.monotonic()
        if self.current:
            self.durations[self.current] = round(now - self.t_phase, 1)
        self.current, self.t_phase = key, now
        self._frac = None
        label = dict(self.phases)[key]
        exp = self.expected.get(key) if self.total else None
        self._label = label + (f" (habituellement ≈ {_fmt_min(exp)})" if exp else "")
        self.p.update(phase=self._label,
                      bytes_total=self.ref.get("transfer_bytes") if key == "transfer" else None, force=True)
        self.refresh()

    def add_bytes(self, n: int) -> None:
        self.bytes += n

    def set_fraction(self, frac: float, detail: str = "") -> None:
        """Avancement réel de l'étape en cours (0..1), quand l'outil le publie (restic check)."""
        self._frac = max(0.0, min(frac, 1.0))
        if detail:
            self.p.data["phase"] = f"{self._label} — {detail}"
        self.refresh(force=True)  # mesure réelle : affichée tout de suite

    def refresh(self, force: bool = False) -> None:
        if not self.current:
            return
        now = time.monotonic()
        keys = [k for k, _ in self.phases]
        idx = keys.index(self.current)
        in_phase = now - self.t_phase
        kw: dict = {}
        if self.current == "transfer":
            kw["bytes_done"] = self.bytes
        if not self.total:
            real = getattr(self, "_frac", None)
            if real is not None and real > 0.02:
                kw.update(percent=100.0 * real, eta_s=in_phase * (1 - real) / real)
            self.p.update(force=force, **kw)
            return
        exp = self.expected[self.current]
        done_before = sum(self.expected[k] for k in keys[:idx])
        later = sum(self.expected[k] for k in keys[idx + 1:])
        ref_bytes = self.ref.get("transfer_bytes")
        speed = self.p.data.get("speed_bps")
        real = getattr(self, "_frac", None)
        if self.current == "transfer" and ref_bytes and speed:
            frac = min(self.bytes / ref_bytes, 0.99)
            remain_phase = max(0.0, (ref_bytes - self.bytes) / speed)
        elif real is not None and real > 0.02:
            # avancement réel : extrapolation sur le temps déjà passé dans l'étape
            frac = min(real, 0.99)
            remain_phase = in_phase * (1 - real) / real
        else:
            frac = min(in_phase / exp, 0.95) if exp else 0.95
            # étape plus longue que d'habitude : on ne promet pas une fin imminente
            remain_phase = max(exp - in_phase, exp * 0.05)
        percent = 100.0 * (done_before + frac * exp) / self.total
        self.p.update(percent=min(percent, 99.0), eta_s=remain_phase + later, force=force, **kw)

    def _tick(self) -> None:
        while not self._stop.wait(3):
            try:
                self.refresh()
            except Exception:  # noqa: BLE001 - l'affichage ne doit jamais interrompre l'opération
                pass

    def timings(self) -> dict:
        """Durées mesurées (à enregistrer comme référence de la prochaine fois)."""
        if self.current and self.current not in self.durations:
            self.durations[self.current] = round(time.monotonic() - self.t_phase, 1)
        out = {f"{k}_s": v for k, v in self.durations.items()}
        out["total_s"] = round(time.monotonic() - self.t0, 1)
        if self.bytes:
            out["transfer_bytes"] = self.bytes
        return out

    def stop(self) -> None:
        self._stop.set()


def _fmt_min(seconds: float) -> str:
    m = round(seconds / 60)
    if m < 1:
        return f"{round(seconds)} s"
    return f"{m} min" if m < 90 else f"{m // 60} h {m % 60:02d}"
