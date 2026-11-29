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
