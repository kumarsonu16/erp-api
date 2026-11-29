import json
import subprocess
import sys
from pathlib import Path

from app.openapi_export import render_openapi

API_DIR = Path(__file__).resolve().parent.parent
SCRIPT = API_DIR / "scripts" / "export_openapi.py"


def test_committed_openapi_is_current():
    committed = (API_DIR / "openapi.json").read_text(encoding="utf-8")
    assert committed == render_openapi(), (
        "openapi.json is stale — run scripts/export_openapi.py"
    )


def test_openapi_contains_login_path():
    schema = json.loads(render_openapi())
    assert "/api/crm/auth/login" in schema["paths"]


def test_export_script_without_argument_exits_nonzero():
    result = subprocess.run(
        [sys.executable, str(SCRIPT)],
        capture_output=True,
        text=True,
        check=False,
    )
    assert result.returncode != 0
    assert "usage" in result.stderr.lower()
