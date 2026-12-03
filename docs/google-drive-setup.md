# Google Drive setup

The ERP can keep uploaded bills in the owner's Google Drive
(`STORAGE_BACKEND=gdrive`). It uses the `drive.file` scope, so it can only see
and change files and folders it created itself — never anything else in the
Drive. Files go under `ERP/Purchase Invoices/` (the root folder name comes from
`GDRIVE_ROOT_FOLDER_NAME`, default `ERP`).

Do this once, signed in to the Google account whose Drive should hold the bills.

1. **Create a project.** Open <https://console.cloud.google.com/>, use the
   project picker at the top → **New project**, name it (e.g. `ERP`) and create it.
2. **Enable the Drive API.** With the project selected, go to
   **APIs & Services → Library**, search for **Google Drive API** and click **Enable**.
3. **Configure the OAuth consent screen.** Go to **APIs & Services → OAuth consent
   screen** (in newer consoles: **Google Auth Platform**).
   1. User type: **External**. App name e.g. `ERP`, support and developer email:
      your own address. Save.
   2. Scopes: you can skip adding scopes here; the script asks for
      `https://www.googleapis.com/auth/drive.file` itself.
   3. Test users / Audience: add your own email.
   4. **Publish the app: Publishing status → Publish app → In production.**
      While the app is in "Testing", Google expires refresh tokens after 7 days
      and the ERP would disconnect every week. `drive.file` is a non-sensitive
      scope, so no Google verification is needed (you may see an "unverified
      app" screen when connecting — choose **Advanced → Go to ERP**).
4. **Create the OAuth client.** Go to **APIs & Services → Credentials → Create
   credentials → OAuth client ID**, application type **Desktop app**, name e.g.
   `ERP desktop`. Copy the **Client ID** and **Client secret**.
5. **Fill `.env`** in `erp-api/`:

   ```
   GDRIVE_CLIENT_ID=<client id>
   GDRIVE_CLIENT_SECRET=<client secret>
   GDRIVE_ROOT_FOLDER_NAME=ERP
   ```

6. **Run the connect script** from `erp-api/`:

   ```
   uv run python scripts/gdrive_connect.py
   ```

   A browser window opens; sign in with the Drive owner's account and allow
   access. The script prints a line `GDRIVE_REFRESH_TOKEN=...` — add it to
   `.env`. Treat it like a password: never commit or share it.
7. **Switch the backend:** set `STORAGE_BACKEND=gdrive` in `.env`. The API
   refuses to start if any of `GDRIVE_CLIENT_ID`, `GDRIVE_CLIENT_SECRET` or
   `GDRIVE_REFRESH_TOKEN` is missing.
8. **Restart the API.** Check `GET /api/health` — it should return
   `{"status": "ok", "storage": "ok"}`.

## If Drive disconnects

If the token is revoked or expires (for example the app was left in
"Testing"), uploads fail with *"Google Drive is disconnected — ask an admin to
run scripts/gdrive_connect.py"* and `/api/health` reports
`"storage": "drive_disconnected"`. Re-run step 6, replace the token in `.env`
and restart the API.
