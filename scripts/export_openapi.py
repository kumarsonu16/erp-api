"""Write the OpenAPI contract to a file. The output is committed as openapi.json.

Usage: uv run python scripts/export_openapi.py openapi.json
"""

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from app.openapi_export import render_openapi


def main() -> int:
    if len(sys.argv) != 2:
        print("usage: export_openapi.py OUTPUT_PATH", file=sys.stderr)
        return 2
    Path(sys.argv[1]).write_text(render_openapi(), encoding="utf-8")
    return 0


if __name__ == "__main__":
    sys.exit(main())
