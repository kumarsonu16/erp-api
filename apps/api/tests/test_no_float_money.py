from pathlib import Path

APP_DIR = Path(__file__).resolve().parent.parent / "app"
THIS_FILE = Path(__file__).name


def test_no_float_in_app_code():
    offenders = []
    for path in APP_DIR.rglob("*.py"):
        text = path.read_text()
        for needle in ("Float(", ": float"):
            if needle in text:
                offenders.append(f"{path.relative_to(APP_DIR)}: {needle}")
    assert not offenders, offenders
