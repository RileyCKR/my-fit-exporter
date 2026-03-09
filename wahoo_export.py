"""
Wahoo Historical FIT File Exporter
====================================
Prerequisites:
  pip install requests

Setup:
  1. Go to https://developers.wahooligan.com and create a free account
  2. Create a new app (Sandbox is fine for personal use)
  3. Set the Redirect URI to: https://localhost:8080/callback
  4. Copy your Client ID and Client Secret into .env file
  5. Run: python wahoo_export.py
"""

import json
import os
import re
import ssl
import time
import threading
import tempfile
import webbrowser
import urllib.parse
import requests
from http.server import HTTPServer, BaseHTTPRequestHandler
from datetime import datetime
from pathlib import Path


def load_dotenv(path=".env"):
    """Load key=value pairs from a .env file into os.environ."""
    env_path = Path(__file__).resolve().parent / path
    if not env_path.exists():
        return
    with open(env_path) as f:
        for line in f:
            line = line.strip()
            if not line or line.startswith("#"):
                continue
            key, _, value = line.partition("=")
            os.environ.setdefault(key.strip(), value.strip())


load_dotenv()

# -- CONFIG --------------------------------------------------------------------
CLIENT_ID     = os.environ.get("WAHOO_CLIENT_ID", "")
CLIENT_SECRET = os.environ.get("WAHOO_CLIENT_SECRET", "")
REDIRECT_URI  = "https://localhost:8080/callback"
OUTPUT_DIR    = "./wahoo_fit_files"
CACHE_DIR     = "./.cache"
# -----------------------------------------------------------------------------

BASE_URL  = "https://api.wahooligan.com"
AUTH_URL  = f"{BASE_URL}/oauth/authorize"
TOKEN_URL = f"{BASE_URL}/oauth/token"
SCOPES    = "user_read workouts_read"

auth_code = None


# -- Self-signed cert ----------------------------------------------------------

def generate_self_signed_cert():
    """Generate a temporary self-signed cert using openssl CLI."""
    cert_file = tempfile.NamedTemporaryFile(suffix=".pem", delete=False)
    key_file  = tempfile.NamedTemporaryFile(suffix=".pem", delete=False)
    cert_file.close()
    key_file.close()
    os.system(
        f'openssl req -x509 -newkey rsa:2048 -keyout {key_file.name} '
        f'-out {cert_file.name} -days 1 -nodes '
        f'-subj "/CN=localhost" 2>/dev/null'
    )
    return cert_file.name, key_file.name


# -- OAuth callback server -----------------------------------------------------

class CallbackHandler(BaseHTTPRequestHandler):
    def do_GET(self):
        global auth_code
        params = urllib.parse.parse_qs(urllib.parse.urlparse(self.path).query)
        auth_code = params.get("code", [None])[0]
        self.send_response(200)
        self.end_headers()
        self.wfile.write(b"<h2>Auth complete! You can close this tab.</h2>")

    def log_message(self, *args):
        pass


def wait_for_auth_code(cert_path, key_path):
    server = HTTPServer(("localhost", 8080), CallbackHandler)
    ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    ctx.load_cert_chain(certfile=cert_path, keyfile=key_path)
    server.socket = ctx.wrap_socket(server.socket, server_side=True)
    while not auth_code:
        server.handle_request()


# -- Auth ----------------------------------------------------------------------

def get_tokens():
    cert_path, key_path = generate_self_signed_cert()

    params = {
        "client_id":     CLIENT_ID,
        "redirect_uri":  REDIRECT_URI,
        "response_type": "code",
        "scope":         SCOPES,
    }
    url = AUTH_URL + "?" + urllib.parse.urlencode(params)

    t = threading.Thread(target=wait_for_auth_code, args=(cert_path, key_path), daemon=True)
    t.start()

    print("Open this URL in your browser to log in:\n")
    print(f"  {url}\n")
    print("(Your browser will show a security warning -- click 'Advanced' and proceed.)\n")
    try:
        webbrowser.open(url)
    except Exception:
        pass
    t.join(timeout=120)

    os.unlink(cert_path)
    os.unlink(key_path)

    if not auth_code:
        raise RuntimeError("No auth code received within 120 seconds.")

    resp = requests.post(TOKEN_URL, data={
        "client_id":     CLIENT_ID,
        "client_secret": CLIENT_SECRET,
        "code":          auth_code,
        "grant_type":    "authorization_code",
        "redirect_uri":  REDIRECT_URI,
    })
    resp.raise_for_status()
    return resp.json()


# -- API helpers ---------------------------------------------------------------

def api_get(url, headers, params=None):
    """GET with rate-limit backoff and unlimited 429 retry."""
    while True:
        resp = requests.get(url, headers=headers, params=params)
        if resp.status_code == 429:
            wait = int(resp.headers.get("X-RateLimit-Reset", 60))
            print(f"  Rate limited, waiting {wait}s...")
            time.sleep(wait)
            continue
        return resp

WORKOUTS_CACHE = os.path.join(CACHE_DIR, "workouts.json")
NO_FILE_CACHE  = os.path.join(CACHE_DIR, "no_file_ids.json")


def load_cached_workouts():
    if os.path.exists(WORKOUTS_CACHE):
        with open(WORKOUTS_CACHE) as f:
            return json.load(f)
    return None


def save_cached_workouts(workouts):
    with open(WORKOUTS_CACHE, "w") as f:
        json.dump(workouts, f)


def load_no_file_ids():
    if os.path.exists(NO_FILE_CACHE):
        with open(NO_FILE_CACHE) as f:
            return set(json.load(f))
    return set()


def save_no_file_ids(ids):
    with open(NO_FILE_CACHE, "w") as f:
        json.dump(list(ids), f)


def get_workouts(access_token):
    workouts, page = [], 1
    headers = {"Authorization": f"Bearer {access_token}"}
    while True:
        resp = api_get(
            f"{BASE_URL}/v1/workouts",
            headers=headers,
            params={"page": page, "per_page": 30},
        )
        resp.raise_for_status()
        data  = resp.json()
        batch = data.get("workouts", [])
        if not batch:
            break
        workouts.extend(batch)
        total = data.get("total", 0)
        print(f"  Fetched page {page} -- {len(workouts)}/{total} workouts")
        if len(workouts) >= total:
            break
        page += 1
    return workouts


def get_fit_url(workout_id, access_token):
    headers = {"Authorization": f"Bearer {access_token}"}
    resp = api_get(
        f"{BASE_URL}/v1/workouts/{workout_id}/workout_summary",
        headers=headers,
    )
    if resp.status_code == 404:
        return None
    resp.raise_for_status()
    return resp.json().get("workout_summary", {}).get("file", {}).get("url")


def download_fit(url, path):
    resp = requests.get(url, stream=True)
    resp.raise_for_status()
    with open(path, "wb") as f:
        for chunk in resp.iter_content(chunk_size=8192):
            f.write(chunk)


def safe_filename(workout):
    started = workout.get("starts", "unknown")
    try:
        dt       = datetime.fromisoformat(started.replace("Z", "+00:00"))
        date_str = dt.strftime("%Y-%m-%d_%H-%M")
    except Exception:
        date_str = re.sub(r"[^\w\-]", "_", started)
    name = workout.get("name", "") or workout.get("workout_type_family_name", "workout")
    name = re.sub(r"[^\w\- ]", "", name).strip().replace(" ", "_")
    wid  = workout.get("id", "")
    return f"{date_str}_{name}_{wid}.fit"


# -- Main ----------------------------------------------------------------------

def main():
    if not CLIENT_ID or not CLIENT_SECRET:
        print("ERROR: Set WAHOO_CLIENT_ID and WAHOO_CLIENT_SECRET in .env or environment.")
        return

    os.makedirs(OUTPUT_DIR, exist_ok=True)
    os.makedirs(CACHE_DIR, exist_ok=True)

    print("=== Wahoo FIT File Exporter ===\n")

    workouts = load_cached_workouts()
    if workouts:
        print(f"Loaded {len(workouts)} workouts from cache.\n")

    tokens       = get_tokens()
    access_token = tokens["access_token"]
    print("Authenticated successfully.\n")

    if not workouts:
        print("Fetching workout list...")
        workouts = get_workouts(access_token)
        save_cached_workouts(workouts)
        print(f"\nFound {len(workouts)} workouts total.\n")

    no_file_ids = load_no_file_ids()
    skipped = downloaded = no_file = 0

    for i, workout in enumerate(workouts, 1):
        wid      = workout.get("id")
        filename = safe_filename(workout)
        filepath = os.path.join(OUTPUT_DIR, filename)

        if os.path.exists(filepath):
            skipped += 1
            continue

        if wid in no_file_ids:
            no_file += 1
            continue

        fit_url = get_fit_url(wid, access_token)
        if not fit_url:
            print(f"[{i}/{len(workouts)}] NO FILE    {filename}")
            no_file_ids.add(wid)
            save_no_file_ids(no_file_ids)
            no_file += 1
            continue

        try:
            download_fit(fit_url, filepath)
            print(f"[{i}/{len(workouts)}] DOWNLOADED {filename}")
            downloaded += 1
        except Exception as e:
            print(f"[{i}/{len(workouts)}] ERROR      {filename} ({e})")

    print(f"\n=== Done ===")
    print(f"  Downloaded : {downloaded}")
    print(f"  Skipped    : {skipped}  (already existed)")
    print(f"  No FIT file: {no_file}  (manual/incomplete workouts)")
    print(f"\nFiles saved to: {os.path.abspath(OUTPUT_DIR)}")


if __name__ == "__main__":
    main()