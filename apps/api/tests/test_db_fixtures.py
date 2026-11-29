from sqlalchemy import text


def test_db_session_works(db):
    assert db.execute(text("select 1")).scalar() == 1


def test_db_rolls_back_commits_a(db):
    db.execute(text("create table if not exists _t (x int)"))
    db.execute(text("insert into _t values (1)"))
    db.commit()


def test_db_rolls_back_commits_b(db):
    exists = db.execute(text("select to_regclass('public._t')")).scalar()
    assert exists is None


def test_client_overrides_get_db(client):
    assert client.get("/api/health").status_code == 200
