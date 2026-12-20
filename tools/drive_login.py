"""Once, on the Mac: let the bot use Google Drive. Opens Google's page; the owner signs in there and taps Allow.

    .venv/bin/python tools/drive_login.py config/google_client.private.json firm@gmail.com

The consent screen must be "In production" first: a sign-in made while it is "Testing" ends after 7 days.
Saves the sign-in to .env and prints none of it.
"""
import base64
import hashlib
import json
import os
import secrets
import sys
import webbrowser
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path
from urllib.parse import parse_qs, urlencode, urlparse

import requests
from dotenv import set_key

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from gembot import drive  # noqa: E402

SCOPE = "https://www.googleapis.com/auth/drive.file"
MINUTES = 15


def ask_google(client: dict, email: str) -> dict:
    """-> Google's token answer, through a page only this computer can serve."""
    got, state, verifier = {}, secrets.token_urlsafe(24), secrets.token_urlsafe(64)

    class Page(BaseHTTPRequestHandler):
        def do_GET(self):
            q = {k: v[0] for k, v in parse_qs(urlparse(self.path).query).items()}
            ours = q.get("state") == state
            if ours:
                got.update(q)
            self.send_response(200 if ours else 404)
            self.send_header("Content-Type", "text/plain; charset=utf-8")
            self.end_headers()
            self.wfile.write(b"You can close this page and go back." if ours else b"")

        def log_message(self, *a):  # the address holds the code
            pass

    server = HTTPServer(("127.0.0.1", 0), Page)
    server.timeout = 5
    back = f"http://127.0.0.1:{server.server_port}"
    challenge = base64.urlsafe_b64encode(hashlib.sha256(verifier.encode()).digest()).rstrip(b"=").decode()
    webbrowser.open("https://accounts.google.com/o/oauth2/v2/auth?" + urlencode({
        "client_id": client["client_id"], "redirect_uri": back, "response_type": "code", "scope": SCOPE, "state": state,
        "access_type": "offline", "prompt": "consent", "login_hint": email,
        "code_challenge": challenge, "code_challenge_method": "S256"}))
    print("Waiting for Allow on Google's page…", flush=True)
    for _ in range(MINUTES * 12):
        if got:
            break
        server.handle_request()
    server.server_close()
    if "code" not in got:
        sys.exit(f"No sign-in: {got.get('error', 'nobody answered')}")
    r = requests.post(drive.TOKEN, timeout=60, data={
        "grant_type": "authorization_code", "code": got["code"], "redirect_uri": back, "code_verifier": verifier,
        "client_id": client["client_id"], "client_secret": client["client_secret"]})
    if not r.ok:
        sys.exit(f"Google refused the sign-in: {r.json().get('error')}")
    return r.json()


def main() -> None:
    if len(sys.argv) != 3:
        sys.exit(__doc__)
    client, email = json.loads(Path(sys.argv[1]).read_text())["installed"], sys.argv[2].lower()
    token = ask_google(client, email)
    if SCOPE not in token.get("scope", "").split() or not token.get("refresh_token"):
        sys.exit("The Drive box was not ticked. Run this again and tick it.")
    who = requests.get("https://www.googleapis.com/drive/v3/about", params={"fields": "user(emailAddress)"}, timeout=60,
                       headers={"Authorization": f"Bearer {token['access_token']}"})
    who.raise_for_status()
    if who.json()["user"]["emailAddress"].lower() != email:
        sys.exit("That was another Google account, so nothing was saved. Run this again and choose the firm's account.")
    if "refresh_token_expires_in" in token:
        sys.exit("Google gave a sign-in that ends in a few days. Publish the app first (Audience page), then run this again.")
    saved = {"GOOGLE_CLIENT_ID": client["client_id"], "GOOGLE_CLIENT_SECRET": client["client_secret"],
             "GOOGLE_REFRESH_TOKEN": token["refresh_token"]}
    for k, v in saved.items():
        set_key(ROOT / ".env", k, v, quote_mode="never")
    os.chmod(ROOT / ".env", 0o600)
    os.environ.update(saved)
    print("Saved. The bot's folder:", drive.link(drive.root(drive.Drive())))


if __name__ == "__main__":
    main()
