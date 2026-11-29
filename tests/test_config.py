import pytest

from app.config import Settings


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        (
            "postgresql://u:p@h:25060/db?sslmode=require",
            "postgresql+psycopg://u:p@h:25060/db?sslmode=require",
        ),
        ("postgres://u:p@h/db", "postgresql+psycopg://u:p@h/db"),
        ("postgresql+psycopg://u:p@h/db", "postgresql+psycopg://u:p@h/db"),
    ],
)
def test_database_url_scheme_normalised(raw: str, expected: str) -> None:
    assert Settings(database_url=raw).database_url == expected


def test_rediss_url_gets_ssl_cert_reqs() -> None:
    assert (
        Settings(redis_url="rediss://u:p@h:25061/0").redis_url
        == "rediss://u:p@h:25061/0?ssl_cert_reqs=required"
    )
    assert (
        Settings(redis_url="rediss://h/0?foo=1").redis_url
        == "rediss://h/0?foo=1&ssl_cert_reqs=required"
    )


def test_rediss_url_with_param_and_plain_redis_unchanged() -> None:
    url = "rediss://h/0?ssl_cert_reqs=CERT_NONE"
    assert Settings(redis_url=url).redis_url == url
    assert Settings(redis_url="redis://h:6379/0").redis_url == "redis://h:6379/0"


def test_celery_uses_rediss_param_and_redis_py_accepts_it(monkeypatch) -> None:
    import importlib

    import redis

    from app import config, worker

    monkeypatch.setenv("REDIS_URL", "rediss://u:p@h:25061/0")
    config.get_settings.cache_clear()
    try:
        w = importlib.reload(worker)
        assert "ssl_cert_reqs=required" in w.celery_app.conf.broker_url
        assert "ssl_cert_reqs=required" in w.celery_app.conf.result_backend
        redis.Redis.from_url(w.celery_app.conf.broker_url)  # no exception
    finally:
        monkeypatch.undo()
        config.get_settings.cache_clear()
        importlib.reload(worker)
