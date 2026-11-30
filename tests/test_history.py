

def test_mark_interrupted_dead_pid_and_legacy(tmp_path, monkeypatch):
    import time
    from odooguard import history
    monkeypatch.setattr(history, "_pid_alive", lambda pid: pid == 4242)
    h = history.History(str(tmp_path / "h.db"))
    now = time.time()
    with h._conn() as c:
        ins = ("INSERT INTO runs(component, kind, started_at, status, pid) VALUES (?,?,?,?,?)")
        c.execute(ins, ("copy:nas1", "copy", now - 9 * 3600, "running", 4242))  # longue mais vivante
        c.execute(ins, ("db", "incr", now, "running", 999))                     # processus disparu
        c.execute(ins, ("files", "snapshot", now - 600, "running", None))       # ancienne ligne, remplacée
        c.execute(ins, ("files", "snapshot", now - 60, "running", None))        # ancienne ligne, la dernière
    assert h.mark_interrupted() == 2
    st = {(r["component"], round(now - r["started_at"])): (r["status"], r["category"]) for r in h.recent(10)}
    assert st[("copy:nas1", 9 * 3600)] == ("running", None)
    assert st[("db", 0)] == ("failed", "interrupted")
    assert st[("files", 600)] == ("failed", "interrupted")
    assert st[("files", 60)] == ("running", None)
    assert h.start("db", "full") and h.recent(1)[0]["pid"]


def test_search_filters_and_pages(tmp_path):
    import time as _t
    from odooguard.history import History
    h = History(str(tmp_path / "h.db"))
    now = _t.time()
    for i in range(30):
        rid = h.start("files" if i % 2 else "copy:nas1", "snapshot")
        h.finish(rid, "failed" if i % 5 == 0 else "success", message=f"run {i} rsync" if i % 3 == 0 else f"run {i}",
                 category="interrupted" if i == 10 else "io")
    rows, total = h.search(limit=10)
    assert total == 30 and len(rows) == 10
    rows2, _ = h.search(limit=10, offset=10)
    assert not {r["id"] for r in rows} & {r["id"] for r in rows2}
    assert h.search(component="copy:")[1] == 15 and h.search(component="files")[1] == 15
    assert h.search(status="interrupted")[1] == 1 and h.search(status="failed")[1] == 5
    assert h.search(text="rsync")[1] == 10
    assert h.search(since=now + 3600)[1] == 0
    f = h.run_facets()
    assert f["components"] == ["copy:nas1", "files"] and f["kinds"] == ["snapshot"]
