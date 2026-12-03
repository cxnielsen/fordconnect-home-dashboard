#!/usr/bin/env python3
"""One-time FordConnect consent for one vehicle. Run it on your own computer.

Write-up: https://nielsen.net/notes/fordconnect-api-home-car-dashboard.html. This is an
example of what works for us. It comes as is, with no support, and it is not
made or endorsed by Ford.

Ford's FordConnect Query API binds each OAuth consent to one vehicle: the Ford
login asks which vehicle to share. Run this once per Ford. It prints the login
URL, waits for Ford to send the browser back to http://localhost:8080/callback,
exchanges the code for tokens, asks /garage which vehicle was linked, writes
state/fordconnect/<VIN>.json next to this script and, when COLLECTOR_HOST is
set, copies it to the machine that runs the collector (--no-push to skip). fordconnect_collector.py refreshes the token from then
on. Ford requires the consent to be redone every year.

Ford also renders a picture of the exact car (/vehicle-image gives a
build.ford.com URL, and the 768 px HD-TILE variant is the same render at a
fifth of the size). It is fetched here with curl into data/ford/<VIN>.png and
pushed with the token; the page shows it from there. Ford's image server
answers 403 to Python's urllib, so curl it is.

To run it on a remote machine: ssh -L 8080:localhost:8080 <that machine>, run
this script in that session and open the URL in your local browser. The
redirect to localhost lands on your computer and the tunnel carries it to the
listener there.

Env: FORDCONNECT_ENV (default ~/fordconnect.env) names a file holding
     FORDCONNECT_CLIENT_ID and FORDCONNECT_CLIENT_SECRET.
     COLLECTOR_HOST (user@host) and COLLECTOR_DIR (the collector's folder there)
     turn on the copy step. Pure stdlib.
"""
import json, os, secrets, subprocess, sys, time, urllib.parse, urllib.request, urllib.error
from datetime import date
from http.server import BaseHTTPRequestHandler, HTTPServer

HERE = os.path.dirname(os.path.abspath(__file__))
STATE_DIR = os.path.join(HERE, "state", "fordconnect")
IMAGE_DIR = os.path.join(HERE, "data", "ford")
ENV_FILE = os.path.expanduser(os.getenv("FORDCONNECT_ENV", "~/fordconnect.env"))
REDIRECT = "http://localhost:8080/callback"
BASE = "https://api.vehicle.ford.com"
AUTH_URL = BASE + "/fcon-public/v1/auth/init"
TOKEN_URL = BASE + "/dah2vb2cprod.onmicrosoft.com/oauth2/v2.0/token?p=B2C_1A_FCON_AUTHORIZE"
GARAGE_URL = BASE + "/fcon-query/v1/garage"
IMAGE_URL = BASE + "/fcon-query/v1/vehicle-image"
PI = os.getenv("COLLECTOR_HOST", "").strip()
PI_DIR = os.getenv("COLLECTOR_DIR", "").strip()


def read_env(path):
    vals = {}
    with open(path) as f:
        for line in f:
            line = line.strip()
            if line and not line.startswith("#") and "=" in line:
                k, v = line.split("=", 1)
                vals[k.strip()] = v.strip().strip('"').strip("'")
    cid, sec = vals.get("FORDCONNECT_CLIENT_ID"), vals.get("FORDCONNECT_CLIENT_SECRET")
    if not cid or not sec:
        sys.exit(f"{path}: need FORDCONNECT_CLIENT_ID and FORDCONNECT_CLIENT_SECRET")
    return cid, sec


def post_form(url, form):
    req = urllib.request.Request(url, data=urllib.parse.urlencode(form).encode(),
                                 headers={"Content-Type": "application/x-www-form-urlencoded", "Accept": "application/json"})
    try:
        with urllib.request.urlopen(req, timeout=30) as r:
            return json.load(r)
    except urllib.error.HTTPError as e:
        sys.exit(f"token request failed: HTTP {e.code} {e.read()[:300].decode(errors='replace')}")


def get_json(url, token):
    req = urllib.request.Request(url, headers={"Authorization": "Bearer " + token, "Accept": "application/json"})
    try:
        with urllib.request.urlopen(req, timeout=30) as r:
            return json.load(r)
    except urllib.error.HTTPError as e:
        sys.exit(f"{url} failed: HTTP {e.code} {e.read()[:300].decode(errors='replace')}")


def fetch_picture(token, vin):
    """Saves Ford's render of the car as data/ford/<VIN>.png; returns the path or None."""
    try:
        url = get_json(IMAGE_URL, token).get("vehicleImage")
    except SystemExit as e:
        print(f"No picture: {e}")
        return None
    if not url:
        print("No picture: Ford returned no image URL")
        return None
    os.makedirs(IMAGE_DIR, exist_ok=True)
    path = os.path.join(IMAGE_DIR, vin + ".png")
    for candidate in (url.replace("/HD-FULL/", "/HD-TILE/"), url):
        r = subprocess.run(["curl", "-gsSf", "--max-time", "60", "-o", path, candidate], capture_output=True, text=True)
        if r.returncode == 0 and os.path.getsize(path) > 0:
            return path
    print(f"No picture: curl could not fetch {url} ({r.stderr.strip()})")
    return None


def wait_for_code(expected_state):
    got = {}

    class H(BaseHTTPRequestHandler):
        def log_message(self, *a):
            pass

        def do_GET(self):
            u = urllib.parse.urlparse(self.path)
            q = urllib.parse.parse_qs(u.query)
            if u.path != "/callback":
                self.send_response(404); self.end_headers(); return
            if q.get("error"):
                msg = f"Ford returned an error: {q['error'][0]} {q.get('error_description', [''])[0]}"
            elif q.get("state", [""])[0] != expected_state:
                msg = "State mismatch: this callback does not belong to the running script. Run it again."
            elif q.get("code"):
                got["code"] = q["code"][0]
                msg = "Linked. You can close this tab."
            else:
                msg = "No code in the callback."
            got.setdefault("msg", msg)
            body = f"<!doctype html><title>FordConnect</title><p style='font:16px sans-serif;margin:40px'>{msg}</p>".encode()
            self.send_response(200); self.send_header("Content-Type", "text/html"); self.end_headers(); self.wfile.write(body)

    srv = HTTPServer(("127.0.0.1", 8080), H)
    srv.timeout = 5
    deadline = time.time() + 900
    while "msg" not in got and time.time() < deadline:
        srv.handle_request()
    srv.server_close()
    if "code" not in got:
        sys.exit(got.get("msg", "No callback within 15 minutes."))
    return got["code"]


def main():
    push = "--no-push" not in sys.argv and bool(PI and PI_DIR)
    cid, sec = read_env(ENV_FILE)
    state = secrets.token_hex(8)  # Ford caps state at 16 bytes
    url = AUTH_URL + "?" + urllib.parse.urlencode({"response_type": "code", "client_id": cid, "redirect_uri": REDIRECT, "state": state})
    print("Open this in the browser, log in with the Ford account that owns the vehicle, pick ONE vehicle:\n")
    print(url + "\n")
    print("Waiting up to 15 minutes for Ford to send the browser to " + REDIRECT + " ...")
    code = wait_for_code(state)
    tok = post_form(TOKEN_URL, {"grant_type": "authorization_code", "code": code, "redirect_uri": REDIRECT, "client_id": cid, "client_secret": sec})
    if "access_token" not in tok:
        sys.exit(f"token response without access_token: {list(tok)}")
    garage = get_json(GARAGE_URL, tok["access_token"])
    vin = garage.get("vin") if isinstance(garage, dict) else None
    if not vin:
        sys.exit(f"garage did not name a vehicle: {json.dumps(garage)[:300]}")
    rec = {"vin": vin, "vehicle": garage, "linked": date.today().isoformat(),
           "token": {"access_token": tok["access_token"], "refresh_token": tok.get("refresh_token"),
                     "expires_at": time.time() + float(tok.get("expires_in", 3600)), "id_token": tok.get("id_token")}}
    os.makedirs(STATE_DIR, exist_ok=True)
    path = os.path.join(STATE_DIR, vin + ".json")
    with open(path, "w") as f:
        json.dump(rec, f, indent=1)
    os.chmod(path, 0o600)
    print(f"\nLinked {garage.get('vehicleType', vin)} (VIN {vin}); refresh token {'present' if rec['token']['refresh_token'] else 'MISSING'}.")
    print(f"Saved {path}")
    picture = fetch_picture(tok["access_token"], vin)
    if picture:
        print(f"Saved {picture}")
    if push:
        subprocess.run(["ssh", PI, f"mkdir -p {PI_DIR}/state/fordconnect {PI_DIR}/data/ford"], check=True)
        subprocess.run(["rsync", "-a", "--inplace", path, f"{PI}:{PI_DIR}/state/fordconnect/"], check=True)
        if picture:
            subprocess.run(["rsync", "-a", "--inplace", picture, f"{PI}:{PI_DIR}/data/ford/"], check=True)
        subprocess.run(["ssh", PI, f"cd {PI_DIR} && docker compose restart fordconnect-collector"], check=True)
        print("Copied to the collector host and restarted fordconnect-collector. data/ford.json updates within a minute.")
    elif PI and PI_DIR:
        print(f"Copy it: rsync -a --inplace '{path}' {PI}:{PI_DIR}/state/fordconnect/ && ssh {PI} 'cd {PI_DIR} && docker compose restart fordconnect-collector'")
        if picture:
            print(f"And the picture: rsync -a --inplace '{picture}' {PI}:{PI_DIR}/data/ford/")


if __name__ == "__main__":
    main()
