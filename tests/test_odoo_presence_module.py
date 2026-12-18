"""Module Odoo odooguard_presence (sonde de présence) : structure et garde-fous, sans Odoo."""
import ast
import csv
import importlib.util
import os
import sys
import types

ROOT = os.path.join(os.path.dirname(__file__), "..", "odoo", "odooguard_presence")


def _load_presence_helpers(monkeypatch):
    """Charge models/odooguard_presence.py avec un faux paquet « odoo »."""
    fake = types.ModuleType("odoo")
    fields = types.SimpleNamespace(Many2one=lambda *a, **k: None, Datetime=lambda *a, **k: None,
                                   Char=lambda *a, **k: None)
    models = types.SimpleNamespace(Model=object, AbstractModel=object)
    fake.fields, fake.models = fields, models
    monkeypatch.setitem(sys.modules, "odoo", fake)
    spec = importlib.util.spec_from_file_location("og_presence", os.path.join(ROOT, "models", "odooguard_presence.py"))
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def test_manifest_and_access():
    man = ast.literal_eval(open(os.path.join(ROOT, "__manifest__.py"), encoding="utf-8").read().split("\n", 1)[1])
    assert man["version"].startswith("17.0.") and man["depends"] == ["mail"]
    assert man["installable"] and not man["application"]
    for f in man["data"]:
        assert os.path.exists(os.path.join(ROOT, f))
    rows = list(csv.DictReader(open(os.path.join(ROOT, "security", "ir.model.access.csv"), encoding="utf-8")))
    assert rows == [{"id": "access_odooguard_presence_admin", "name": "odooguard.presence admin",
                     "model_id:id": "model_odooguard_presence", "group_id:id": "base.group_system",
                     "perm_read": "1", "perm_write": "0", "perm_create": "0", "perm_unlink": "0"}]
    for name in ("__init__.py", "models/__init__.py", "models/ir_http.py", "models/ir_websocket.py",
                 "models/odooguard_presence.py"):
        compile(open(os.path.join(ROOT, name), encoding="utf-8").read(), name, "exec")


def test_overrides_never_break_odoo():
    """Chaque surcharge note la présence dans un try puis appelle toujours le code d'Odoo."""
    http = open(os.path.join(ROOT, "models", "ir_http.py"), encoding="utf-8").read()
    ws = open(os.path.join(ROOT, "models", "ir_websocket.py"), encoding="utf-8").read()
    assert "def _pre_dispatch(cls, rule, args)" in http and "return super()._pre_dispatch(rule, args)" in http
    assert "return super()._update_bus_presence(*args, **kwargs)" in ws
    for text in (http, ws):
        t = text.index("try:")
        assert t < text.index("record_", t) < text.index("except Exception") < text.index("return super()")


def test_throttle_and_errors_swallowed(monkeypatch):
    p = _load_presence_helpers(monkeypatch)
    assert p._due("P", 2, "http", now=100.0)
    assert not p._due("P", 2, "http", now=110.0)          # moins de 30 s : pas d'écriture
    assert p._due("P", 2, "ws", now=110.0)                # autre source : indépendante
    assert p._due("P", 2, "http", now=131.0)

    calls = []

    class Cur:
        def __enter__(self): return self
        def __exit__(self, *a): return False
        def execute(self, sql, params=None): calls.append((sql.strip()[:10], params))

    class Reg:
        def cursor(self): return Cur()

    p.record_http(Reg(), "Q", 7, "10.0.0.1", "Firefox " + "x" * 400)
    assert calls[0][0].startswith("SET LOCAL") and calls[2][1][0] == 7 and len(calls[2][1][2]) == 255
    p.record_ws(Reg(), "Q", 7, "pas-un-nombre")             # durée illisible : 0
    assert calls[-1][1] == (7, 0.0)

    class Broken:
        def cursor(self): raise RuntimeError("base indisponible")

    p.record_http(Broken(), "Q", 8)                         # l'erreur est avalée
    p.record_ws(Broken(), "Q", 8, 1000)


def test_agent_prefers_module_table():
    agent = open(os.path.join(os.path.dirname(__file__), "..", "server", "odooguard-agent"), encoding="utf-8").read()
    i = agent.index("to_regclass('public.odooguard_presence')")
    assert i < agent.index("'source', 'module'") < agent.index("'source', 'bus'")
    assert "from odooguard_presence op join res_users" in agent


def test_uninstall_protection():
    """Désinstallation (directe ou par cascade) et suppression refusées depuis le navigateur."""
    text = open(os.path.join(ROOT, "models", "ir_module.py"), encoding="utf-8").read()
    assert '_inherit = "ir.module.module"' in text and 'PROTECTED = "odooguard_presence"' in text
    for meth in ("def button_uninstall(self)", "def module_uninstall(self)", "def unlink(self)", "def write(self, vals)"):
        body = text.split(meth, 1)[1].split("\n    def ", 1)[0]
        assert "_odooguard_guard(" in body and "return super()." in body, meth
        assert body.index("_odooguard_guard(") < body.index("return super()."), meth
    assert "self.downstream_dependencies()" in text                 # désinstallation de « mail »
    assert "raise UserError" in text and "_from_browser()" in text   # le serveur (odoo shell) reste libre
    assert "from . import ir_module" in open(os.path.join(ROOT, "models", "__init__.py"), encoding="utf-8").read()
