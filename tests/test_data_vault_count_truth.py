"""Owned SQLite read evidence only: no backup, restore, App or provider."""
import hashlib,sqlite3
from contextlib import closing
import pytest
from engines import data_vault_engine as vault

@pytest.fixture
def owned(tmp_path,monkeypatch):
    p=tmp_path/"owned evidence.sqlite"
    with closing(sqlite3.connect(p)) as c:c.execute("CREATE TABLE users(id INTEGER)");c.commit()
    monkeypatch.setenv("DATA_BACKUP_DIR",str(tmp_path/"backups-not-created"))
    return p,tmp_path


def test_known_empty_is_zero_but_failed_count_is_unknown(owned):
    p,root=owned
    with closing(vault.connect_readonly(p)) as c:
        assert vault.table_count(c,"users")==0
        assert vault.table_count(c,"missing_table") is None


def test_denied_count_does_not_label_the_table_empty_or_status_ok(owned,monkeypatch):
    p,root=owned;before=hashlib.sha256(p.read_bytes()).hexdigest()
    original=vault.connect_readonly
    def denied(path):
        c=original(path)
        c.set_authorizer(lambda action,table,*rest:sqlite3.SQLITE_DENY if action==sqlite3.SQLITE_READ and table=="users" else sqlite3.SQLITE_OK)
        return c
    monkeypatch.setattr(vault,"connect_readonly",denied)
    result=vault.db_vault_status(p,root)
    assert result["counts"]["users"] is None
    assert "users" not in result["critical_empty"]
    assert "users" in result["critical_unknown"]
    assert result["ok"] is False
    assert hashlib.sha256(p.read_bytes()).hexdigest()==before
    assert not (root/"backups-not-created").exists()


def test_corrupt_file_does_not_become_a_successful_empty_inventory(owned):
    p,root=owned;p.write_bytes(b"OWNED invalid SQLite file")
    before=p.read_bytes();result=vault.db_vault_status(p,root)
    assert result["exists"] is True and result["ok"] is False
    assert result["tables"] is None
    assert result["critical_missing"]==[]
    assert result["critical_empty"]==[]
    assert result["critical_unknown"]
    assert p.read_bytes()==before


def test_known_nonempty_and_literal_identifiers_remain_readable(owned):
    p,root=owned
    with closing(sqlite3.connect(p)) as c:
        c.execute('INSERT INTO users VALUES(1)')
        c.execute('CREATE TABLE "fútbol equipo"(id INTEGER)');c.commit()
    before=p.read_bytes()
    with closing(vault.connect_readonly(p)) as c:
        assert vault.table_count(c,"users")==1
        assert vault.table_count(c,"fútbol equipo")==0
        assert vault.table_count(c,"users; DROP TABLE users") is None
    assert p.read_bytes()==before


def test_missing_database_does_not_create_storage_or_claim_missing_tables(tmp_path,monkeypatch):
    monkeypatch.setenv("DATA_BACKUP_DIR",str(tmp_path/"uncreated-backups"))
    p=tmp_path/"absent.sqlite";result=vault.db_vault_status(p,tmp_path)
    assert result["exists"] is False and result["ok"] is False
    assert result["tables"] is None and result["critical_missing"]==[]
    assert not p.exists() and not (tmp_path/"uncreated-backups").exists()


def test_actual_admin_template_separates_unknown_zero_and_missing_table():
    from jinja2 import Environment,ChoiceLoader,DictLoader,FileSystemLoader,select_autoescape
    root=__import__('pathlib').Path(__file__).resolve().parents[1]
    env=Environment(loader=ChoiceLoader([DictLoader({"base.html":"<main>{% block content %}{% endblock %}</main>"}),FileSystemLoader(root/"templates")]),autoescape=select_autoescape())
    dv={"exists":True,"ok":False,"tables":None,"risk":[],"counts":{"users":None,"matches":0},"critical_missing":["picks"],"ownership":{"users":"owned","matches":"owned","picks":"owned"}}
    html=env.get_template("admin_data_vault.html").render(data={"data_vault_admin":{"data_vault":dv,"backups":[],"policies":{}}})
    assert "DB · lectura pendiente" in html and "Recuento no disponible." in html
    assert "0 registros leídos." in html and "Tabla no encontrada en esta lectura." in html
    assert "Estado pendiente de comprobar" in html
    assert "registros protegidos" not in html
    assert "Sin incidencias críticas detectadas" not in html
