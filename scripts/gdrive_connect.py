"""Connect the ERP to a Google Drive account and print the refresh token.

Needs GDRIVE_CLIENT_ID and GDRIVE_CLIENT_SECRET in .env (an OAuth client of
type "Desktop app"; see docs/google-drive-setup.md). Opens a browser for the
Drive owner to sign in, then prints the GDRIVE_REFRESH_TOKEN line to put in
.env. Nothing is written to disk.

Usage: uv run python scripts/gdrive_connect.py
"""

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from app.config import Settings
from app.files.gdrive import DRIVE_SCOPE, TOKEN_URI


def main() -> int:
    # storage_backend is overridden so a half-configured .env
    # (STORAGE_BACKEND=gdrive without a token yet) does not fail validation.
    s = Settings(storage_backend="local")
    missing = [
        name
        for name, value in (
            ("GDRIVE_CLIENT_ID", s.gdrive_client_id),
            ("GDRIVE_CLIENT_SECRET", s.gdrive_client_secret),
        )
        if not value
    ]
    if missing:
        print(
            "Missing in .env: "
            + ", ".join(missing)
            + " (see docs/google-drive-setup.md)",
            file=sys.stderr,
        )
        return 2

    from google_auth_oauthlib.flow import InstalledAppFlow

    flow = InstalledAppFlow.from_client_config(
        {
            "installed": {
                "client_id": s.gdrive_client_id,
                "client_secret": s.gdrive_client_secret,
                "auth_uri": "https://accounts.google.com/o/oauth2/auth",
                "token_uri": TOKEN_URI,
                "redirect_uris": ["http://localhost"],
            }
        },
        scopes=[DRIVE_SCOPE],
    )
    # prompt=consent makes Google return a refresh token even on a reconnect.
    creds = flow.run_local_server(port=0, access_type="offline", prompt="consent")
    if not creds.refresh_token:
        print("Google did not return a refresh token; try again.", file=sys.stderr)
        return 1
    print()
    print("Connected. Put this line in .env (replacing any old one):")
    print()
    print(f"GDRIVE_REFRESH_TOKEN={creds.refresh_token}")
    print()
    print("Then set STORAGE_BACKEND=gdrive and restart the API.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
