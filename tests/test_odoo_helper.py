"""server/odooguard-odoo contre un vrai PostgreSQL (schéma Odoo réduit).

Lancé seulement si OG_TEST_PGHOST (dossier du socket) est défini, avec psycopg2 :
  OG_TEST_PGHOST=/var/tmp/ogpg OG_TEST_PGPORT=55432 OG_TEST_PGUSER=og pytest tests/test_odoo_helper.py
"""

import importlib.machinery
import importlib.util
import json
import os
import uuid

import pytest

psycopg2 = pytest.importorskip("psycopg2")
if not os.environ.get("OG_TEST_PGHOST"):
    pytest.skip("OG_TEST_PGHOST non défini (PostgreSQL de test)", allow_module_level=True)

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
HELPER = os.path.join(ROOT, "server", "odooguard-odoo")


def load_helper():
    loader = importlib.machinery.SourceFileLoader("og_helper", HELPER)
    spec = importlib.util.spec_from_loader("og_helper", loader)
    mod = importlib.util.module_from_spec(spec)
    loader.exec_module(mod)
    return mod


@pytest.fixture()
def db(monkeypatch):
    monkeypatch.setenv("PGHOST", os.environ["OG_TEST_PGHOST"])
    monkeypatch.setenv("PGPORT", os.environ.get("OG_TEST_PGPORT", "5432"))
    monkeypatch.setenv("PGUSER", os.environ.get("OG_TEST_PGUSER", "postgres"))
    name = "ogt_" + uuid.uuid4().hex[:8]
    c = psycopg2.connect(dbname="postgres")
    c.autocommit = True
    c.cursor().execute(f'create database "{name}"')
    c.close()
    yield name
    c = psycopg2.connect(dbname="postgres")
    c.autocommit = True
    c.cursor().execute(f'drop database "{name}" with (force)')
    c.close()


def sql(db, text, args=None, fetch=False):
    c = psycopg2.connect(dbname=db)
    cur = c.cursor()
    cur.execute(text, args)
    rows = cur.fetchall() if fetch else None
    c.commit()
    c.close()
    return rows


def run(helper, capsys, *argv):
    with pytest.raises(SystemExit) as e:
        helper.main(list(argv))
    out = capsys.readouterr().out
    return e.value.code, json.loads(out)


NEUTRALIZE = """
BEGIN;
-- requêtes du type data/neutralize.sql d'Odoo 17
UPDATE ir_cron SET active = 'f' WHERE id <> 1;
UPDATE ir_mail_server SET active = 'f';
UPDATE payment_provider SET state = 'disabled' WHERE state NOT IN ('test', 'disabled');
DELETE FROM ir_config_parameter WHERE key = 'mail.catchall.domain';
INSERT INTO ir_config_parameter (key, value) VALUES ('database.is_neutralized', true)
    ON CONFLICT (key) DO UPDATE SET value = true;
COMMIT;
"""


def base_schema(db):
    sql(db, """
    create table ir_config_parameter (id serial primary key, key varchar unique, value text,
                                      create_date timestamp, write_date timestamp);
    create table ir_cron (id serial primary key, name jsonb, active boolean);
    create table ir_mail_server (id serial primary key, name varchar, active boolean);
    create table payment_provider (id serial primary key, name varchar, state varchar);
    create table ir_attachment (id serial primary key, url varchar);
    insert into ir_config_parameter (key, value) values ('web.base.url', 'http://server01:8069'),
                                                        ('mail.catchall.domain', 'lnhc.dz');
    insert into ir_cron (name, active) values ('{"en_US": "autovacuum"}', true),
        ('{"en_US": "envoi des mails"}', true), ('{"en_US": "désactivée en prod"}', false);
    insert into ir_mail_server (name, active) values ('smtp lnhc', true);
    insert into payment_provider (name, state) values ('banque', 'enabled'), ('test', 'test');
    insert into ir_attachment (url) values ('/web/assets/1/web.css'), (null);
    """)


def test_neutralize_is_reversible(db, capsys, tmp_path):
    helper = load_helper()
    base_schema(db)
    qf = tmp_path / "q.sql"
    qf.write_text(NEUTRALIZE)
    code, res = run(helper, capsys, "neutralize", db, str(qf))
    assert code == 0 and res["reversible"] is True
    assert res["changed"] == {"ir_config_parameter": 2, "ir_cron": 1, "ir_mail_server": 1, "payment_provider": 1}
    assert sql(db, "select id, active from ir_cron order by id", fetch=True) == [(1, True), (2, False), (3, False)]
    code, res = run(helper, capsys, "status", db)
    assert res == {"neutralized": True, "reversible": True}

    # Sur la copie, on touche à autre chose : conservé
    sql(db, "update ir_mail_server set name = 'smtp renommé'")
    code, res = run(helper, capsys, "unneutralize", db, "--base-url=https://odoo.lnhc.dz")
    assert code == 0 and res["neutralized"] is False
    assert sql(db, "select id, active from ir_cron order by id", fetch=True) == [(1, True), (2, True), (3, False)]
    assert sql(db, "select name, active from ir_mail_server", fetch=True) == [("smtp renommé", True)]
    assert sql(db, "select name, state from payment_provider order by id", fetch=True) == [
        ("banque", "enabled"), ("test", "test")]
    params = dict(sql(db, "select key, value from ir_config_parameter", fetch=True))
    assert "database.is_neutralized" not in params
    assert params["mail.catchall.domain"] == "lnhc.dz"  # ligne supprimée par la neutralisation : remise
    assert params["web.base.url"] == "https://odoo.lnhc.dz"
    assert sql(db, "select count(*) from ir_attachment where url like '/web/assets/%%'", fetch=True) == [(0,)]
    assert sql(db, "select to_regclass('odooguard_neutralization')", fetch=True) == [(None,)]


def test_unneutralize_without_snapshot_needs_legacy(db, capsys):
    helper = load_helper()
    base_schema(db)
    sql(db, "update ir_cron set active = false; update ir_mail_server set active = false;"
            "insert into ir_config_parameter (key, value) values ('database.is_neutralized', 'True')")
    code, res = run(helper, capsys, "unneutralize", db)
    assert code == 3 and "ancienne version" in res["error"]
    code, res = run(helper, capsys, "unneutralize", db, "--legacy")
    assert code == 0 and res["restored"] == {"ir_mail_server": 1, "ir_cron": 3}
    assert "TOUTES les tâches" in res["notes"][0]


def odoo_schema(db):
    sql(db, """
    create table res_users (id serial primary key, login varchar);
    create table res_partner (id serial primary key, name varchar);
    create table ir_module_module (id serial primary key, name varchar, state varchar, latest_version varchar,
        shortdesc jsonb, write_date timestamp, write_uid int);
    create table ir_model_fields (id serial primary key, model varchar, name varchar, relation varchar,
        field_description jsonb, ttype varchar);
    create table ir_model (id serial primary key, model varchar);
    create table ir_model_data (id serial primary key, module varchar, model varchar, res_id int);
    insert into ir_model (model) values ('hr.contract'), ('account.move');
    insert into ir_model_data (module, model, res_id) values ('hr_contract', 'ir.model', 1),
        ('lnhc_paie', 'ir.model', 1), ('account', 'ir.model', 2);
    create table hr_department (id serial primary key, name jsonb);
    create table hr_employee (id serial primary key, name varchar, active boolean, job_title varchar,
        department_id int, create_date timestamp, write_date timestamp, create_uid int, write_uid int);
    create table hr_contract (id serial primary key, name varchar, employee_id int, wage numeric, state varchar,
        create_date timestamp, write_date timestamp, create_uid int, write_uid int);
    create table hr_payslip (id serial primary key, number varchar, state varchar, employee_id int,
        date_from date, date_to date, create_date timestamp, write_date timestamp, write_uid int);
    create table res_currency (id serial primary key, name varchar);
    create table account_journal (id serial primary key, name jsonb);
    create table account_move (id serial primary key, name varchar, move_type varchar, state varchar,
        amount_total numeric, partner_id int, invoice_date date, journal_id int, currency_id int,
        create_date timestamp, write_date timestamp, write_uid int);
    create table account_payment (id serial primary key, move_id int, amount numeric, payment_type varchar,
        partner_id int, create_date timestamp, write_date timestamp);
    insert into res_users (login) values ('admin'), ('compta'), ('rh');
    insert into res_partner (name) values ('Client A'), ('Fournisseur B');
    insert into ir_module_module (name, state, latest_version, shortdesc, write_date, write_uid) values
        ('base', 'installed', '17.0.1.3', '{"en_US": "Base"}', now() - interval '10 day', 1),
        ('hr_payroll', 'installed', '17.0.1.0', '{"en_US": "Payroll", "fr_FR": "Paie"}', now() - interval '10 day', 1),
        ('website', 'uninstalled', '', '{"en_US": "Website"}', now() - interval '10 day', 1);
    insert into ir_model_fields (model, name, relation, field_description, ttype) values
        ('hr.contract', 'wage', null, '{"en_US": "Wage", "fr_FR": "Salaire"}', 'monetary'),
        ('hr.contract', 'employee_id', 'hr.employee', '{"en_US": "Employee", "fr_FR": "Employé"}', 'many2one'),
        ('hr.contract', 'state', null, '{"en_US": "Status", "fr_FR": "État"}', 'selection');
    insert into hr_department (name) values ('{"en_US": "Lab", "fr_FR": "Laboratoire"}');
    insert into hr_employee (name, active, department_id, create_date, write_date, create_uid, write_uid)
        values ('Ali', true, 1, now() - interval '30 day', now() - interval '30 day', 3, 3),
               ('Nadia', true, 1, now() - interval '30 day', now() - interval '30 day', 3, 3);
    insert into hr_contract (name, employee_id, wage, state, create_date, write_date, create_uid, write_uid)
        values ('CDI Ali', 1, 80000, 'open', now() - interval '30 day', now() - interval '30 day', 3, 3);
    insert into hr_payslip (number, state, employee_id, date_from, date_to, create_date, write_date, write_uid)
        values ('SLIP/001', 'done', 1, '2026-11-01', '2026-11-30', now() - interval '5 day', now() - interval '5 day', 3),
               ('SLIP/002', 'done', 2, '2026-11-01', '2026-11-30', now() - interval '5 day', now() - interval '5 day', 3);
    insert into res_currency (name) values ('DZD');
    insert into account_journal (name) values ('{"en_US": "Bank", "fr_FR": "Banque"}');
    insert into account_move (name, move_type, state, amount_total, partner_id, invoice_date, journal_id, currency_id,
                              create_date, write_date, write_uid) values
        ('INV/2026/0001', 'out_invoice', 'posted', 1190, 1, '2026-11-02', 1, 1, now() - interval '5 day', now() - interval '5 day', 2),
        ('INV/2026/0002', 'out_invoice', 'posted', 500, 1, '2026-11-03', 1, 1, now() - interval '5 day', now() - interval '5 day', 2),
        ('BNK1/2026/0001', 'entry', 'posted', 300, 1, null, 1, 1, now() - interval '5 day', now() - interval '5 day', 2);
    insert into account_payment (move_id, amount, payment_type, partner_id, create_date, write_date)
        values (3, 300, 'inbound', 1, now() - interval '5 day', now() - interval '5 day');
    """)


def test_events_snapshot_and_changes(db, capsys):
    helper = load_helper()
    odoo_schema(db)
    code, first = run(helper, capsys, "events", db, "-", "hr.contract")
    assert code == 0 and first["errors"] == []
    snap = first["snap"]
    assert snap["modules"]["hr_payroll"][:3] == ["installed", "17.0.1.0", "Paie"]
    assert snap["model_modules"] == {"hr.contract": "hr_contract", "account.move": "account"}
    assert snap["invoices"]["ids"] == "1-2" and snap["invoices"]["rows"]["1"]["partner"] == "Client A"
    assert snap["payslips"]["ids"] == "1-2"
    assert snap["payments"]["ids"] == "1" and snap["payments"]["rows"]["1"]["journal"] == "Banque"
    assert snap["employees"]["rows"]["1"]["department"] == "Laboratoire"
    contract = snap["model:hr.contract"]
    assert contract["rows"]["1"]["_names"] == {"employee_id": "Ali", "write_uid": "rh", "create_uid": "rh"}
    assert contract["labels"]["wage"] == "Salaire"
    since = first["now"]

    sql(db, """
    update hr_contract set wage = 95000, write_date = now() + interval '1 second', write_uid = 3;
    delete from hr_payslip where id = 2;
    update account_move set state = 'draft', write_date = now() + interval '1 second', write_uid = 2 where id = 1;
    insert into hr_employee (name, active, create_date, write_date, create_uid, write_uid)
        values ('Karim', true, now() + interval '1 second', now() + interval '1 second', 3, 3);
    update ir_module_module set state = 'installed', write_date = now() + interval '1 second' where name = 'website';
    """)
    code, second = run(helper, capsys, "events", db, str(since), "hr.contract")
    s2 = second["snap"]
    assert s2["payslips"]["ids"] == "1" and s2["payslips"]["rows"] == {}
    assert s2["invoices"]["rows"]["1"]["state"] == "draft" and "2" not in s2["invoices"]["rows"]
    assert set(s2["employees"]["rows"]) == {"3"}
    assert s2["model:hr.contract"]["rows"]["1"]["wage"] == 95000
    assert s2["modules"]["website"][0] == "installed"


def test_events_end_to_end_with_diff(db, capsys, cfg):
    from odooguard import odooevents
    helper = load_helper()
    odoo_schema(db)
    _, first = run(helper, capsys, "events", db, "-")
    _, state = odooevents.diff_db(cfg, db, first, None, first["now"])
    sql(db, """
    update hr_contract set wage = 95000, write_date = now() + interval '1 second', write_uid = 3;
    delete from hr_payslip where id = 2;
    update account_move set state = 'draft', write_date = now() + interval '1 second', write_uid = 2 where id = 1;
    update ir_module_module set state = 'uninstalled', write_date = now() + interval '1 second' where name = 'hr_payroll';
    insert into account_move (name, move_type, state, amount_total, partner_id, journal_id, currency_id,
                              create_date, write_date, write_uid)
        values ('BNK1/2026/0002', 'entry', 'posted', 7000, 2, 1, 1, now() + interval '1 second', now() + interval '1 second', 2);
    insert into account_payment (move_id, amount, payment_type, partner_id, create_date, write_date)
        values (4, 7000, 'outbound', 2, now() + interval '1 second', now() + interval '1 second');
    """)
    _, second = run(helper, capsys, "events", db, str(first["now"] - 120))
    events, _ = odooevents.diff_db(cfg, db, second, state, second["now"])
    got = {e["kind"]: e for e in events}
    assert set(got) == {"contract_wage", "payslip_deleted", "invoice_reset", "module_uninstalled", "payment_sent"}
    assert got["contract_wage"]["detail"] == "Salaire : 80000 → 95000" and got["contract_wage"]["actor"] == "rh"
    assert got["invoice_reset"]["actor"] == "compta" and got["payslip_deleted"]["record"].startswith("SLIP/002 - Nadia")
    assert got["payment_sent"]["detail"].startswith("7 000,00 DZD, journal Banque")


def test_bank_accounts_changes_end_to_end(db, capsys, cfg):
    """Comptes bancaires : numéro jamais relevé en clair, changement du milieu du numéro vu,
    compte de paie d'un employé changé."""
    from odooguard import odooevents
    helper = load_helper()
    odoo_schema(db)
    sql(db, """
    create table res_bank (id serial primary key, name varchar);
    create table res_partner_bank (id serial primary key, acc_number varchar, partner_id int, bank_id int,
        acc_holder_name varchar, active boolean, allow_out_payment boolean,
        create_date timestamp, write_date timestamp, create_uid int, write_uid int);
    alter table hr_employee add column bank_account_id int;
    insert into res_bank (name) values ('BEA'), ('CPA');
    insert into res_partner_bank (acc_number, partner_id, bank_id, active, allow_out_payment, create_date, write_date,
                                  create_uid, write_uid) values
        ('0020 0012 3456 7890', 2, 1, true, true, now() - interval '9 day', now() - interval '9 day', 2, 2),
        ('0040 0098 7654 3210', 1, 2, true, false, now() - interval '9 day', now() - interval '9 day', 2, 2),
        ('0020 0011 1111 4444', 1, 1, true, false, now() - interval '9 day', now() - interval '9 day', 2, 2);
    update hr_employee set bank_account_id = 2 where id = 1;
    """)
    _, first = run(helper, capsys, "events", db, "-")
    rows = first["snap"]["bank_accounts"]["rows"]
    assert rows["1"]["last4"] == "7890" and rows["1"]["bank"] == "BEA" and rows["1"]["partner"] == "Fournisseur B"
    assert "0012" not in json.dumps(first["snap"]["bank_accounts"])    # jamais le numéro en clair
    assert first["snap"]["employees"]["rows"]["1"]["bank_id"] == 2
    _, state = odooevents.diff_db(cfg, db, first, None, first["now"])
    sql(db, """
    update res_partner_bank set acc_number = '0020 0099 3456 7890', write_date = now() + interval '1 second',
        write_uid = 2 where id = 1;
    update hr_employee set bank_account_id = 3, write_date = now() + interval '1 second', write_uid = 3 where id = 1;
    delete from res_partner_bank where id = 2;
    insert into res_partner_bank (acc_number, partner_id, bank_id, active, allow_out_payment, create_date, write_date,
                                  create_uid, write_uid)
        values ('0040 0000 0000 5555', 2, 2, true, true, now() + interval '1 second', now() + interval '1 second', 3, 3);
    """)
    _, second = run(helper, capsys, "events", db, str(first["now"] - 120))
    events, _ = odooevents.diff_db(cfg, db, second, state, second["now"])
    got = {e["kind"]: e for e in events}
    assert set(got) == {"bank_account_changed", "bank_account_deleted", "bank_account_created", "employee_bank_changed"}
    assert got["bank_account_changed"]["detail"] == "numéro …7890 → …7890"          # même fin, milieu changé
    assert got["bank_account_changed"]["level"] == "critical" and got["bank_account_changed"]["actor"] == "compta"
    assert got["bank_account_created"]["record"] == "…5555 - Fournisseur B (CPA)"
    assert got["bank_account_created"]["detail"] == "paiements sortants autorisés"
    assert got["bank_account_deleted"]["record"] == "…3210 - Client A (CPA)"
    assert got["employee_bank_changed"]["record"] == "Ali" and got["employee_bank_changed"]["actor"] == "rh"
    assert got["employee_bank_changed"]["detail"] == "…3210 - Client A (CPA) → …4444 - Client A (BEA)"
    assert {e["module"] for e in events} == {"account", "hr"}
