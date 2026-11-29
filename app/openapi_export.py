import json

from app.main import create_app


def render_openapi() -> str:
    """Deterministic OpenAPI document, as written to the committed openapi.json."""
    return json.dumps(create_app().openapi(), indent=2, sort_keys=True) + "\n"
