from app.worker import celery_app, ping


def test_ping_runs_eagerly(monkeypatch):
    monkeypatch.setitem(celery_app.conf, "task_always_eager", True)
    monkeypatch.setitem(celery_app.conf, "task_store_eager_result", True)
    assert ping.delay().get() == "pong"
