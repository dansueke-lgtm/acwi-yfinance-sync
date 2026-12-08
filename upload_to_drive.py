import json
import os
from google.oauth2 import service_account
from googleapiclient.discovery import build
from googleapiclient.http import MediaFileUpload

creds_info = json.loads(os.environ["GDRIVE_SERVICE_ACCOUNT_JSON"])
creds = service_account.Credentials.from_service_account_info(
    creds_info, scopes=["https://www.googleapis.com/auth/drive"]
)
service = build("drive", "v3", credentials=creds)

updates = [
    ("12f1ZMbWxb4ojnG1xbxSmrgV9qWAxdWZL", "acwi_yfinance_export.csv", "text/csv"),
    ("1JVEBaNWo6nR8GBtH4Y3pUPdd3zgz_FnW", "acwi_last_run.log", "text/plain"),
    ("1QQ6kiq3_u37GvRyJR1aaeGlLnBpcM66ULLLUO4rej64", "crible_fundamental_export.csv", "text/csv"),
]

for file_id, local_path, mime in updates:
    if os.path.exists(local_path):
        media = MediaFileUpload(local_path, mimetype=mime, resumable=True)
        service.files().update(fileId=file_id, media_body=media).execute()
        print(f"Updated {local_path} on Google Drive.")
    else:
        print(f"Missing {local_path}, skipped.")
