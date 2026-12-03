#!/usr/bin/env python3
"""FordConnect Query collector: odometer, fuel, oil life and health alerts for
each linked Ford, from Ford's official read-only API.

Write-up: https://nielsen.net/notes/fordconnect-api-home-car-dashboard.html. This is an
example of what works for us. It comes as is, with no support, and it is not
made or endorsed by Ford.

One token per vehicle, created by fordconnect_auth.py and stored
in /state/<VIN>.json (the refresh token rotates; this script rewrites the
file). Every POLL_SEC: refresh the access token when it is within 5 minutes
of expiry, GET /telemetry and /vehicle-health/alerts, write /data/ford.json
and Prometheus metrics: odometer, fuel, oil life, tires per wheel (kPa with
the placard value; Ford's own per-wheel status marks a low one), 12 V battery
volts and charge, lock and door-ajar state, last position with heading, and
health alerts. Ford has no trip list, so the miles added between two reads
are kept as rows in /state/<VIN>.trips.json. Distances come back in kilometres and are stored in miles,
pressures in psi. 429 honors Retry-After. The raw telemetry kept on disk has
the position removed; only the rounded lat/lon goes to ford.json.
A refresh that fails with 400 or 401 marks the vehicle needs_link; the cars
page shows it and the consent has to be redone (Ford forces that yearly).
The full telemetry reply (minus position) is kept in /state/<VIN>.telemetry.json
so new fields can be picked up without guessing. fordconnect_auth.py also
drops Ford's rendered picture of the car in /data/ford/<VIN>.png at link
time; this script only reports it so the page can show it.

Env: FORDCONNECT_CLIENT_ID, FORDCONNECT_CLIENT_SECRET (required), STATE_DIR
     (/state), DATA_DIR (/data), TEXTFILE_DIR, POLL_SEC (14400). Pure stdlib.
"""
import glob, json, os, time, urllib.error, urllib.parse, urllib.request
from datetime import datetime, timezone

CID = os.getenv("FORDCONNECT_CLIENT_ID", "").strip()
SEC = os.getenv("FORDCONNECT_CLIENT_SECRET", "").strip()
STATE_DIR = os.getenv("STATE_DIR", "/state")
DATA_DIR = os.getenv("DATA_DIR", "/data")
TEXTFILE = os.getenv("TEXTFILE_DIR", "").strip()
POLL = int(os.getenv("POLL_SEC", "14400"))
OUT_JSON = os.path.join(DATA_DIR, "ford.json")
IMAGE_DIR = os.path.join(DATA_DIR, "ford")

BASE = "https://api.vehicle.ford.com"
TOKEN_URL = BASE + "/dah2vb2cprod.onmicrosoft.com/oauth2/v2.0/token?p=B2C_1A_FCON_AUTHORIZE"
QUERY = BASE + "/fcon-query/v1"
KM_PER_MI = 1.609344
KPA_PER_PSI = 6.89476
WHEELS = {"FRONT_LEFT": "FL", "FRONT_RIGHT": "FR", "REAR_LEFT": "RL", "REAR_RIGHT": "RR"}
DOORS = {"FRONT_LEFT": "front left door", "FRONT_RIGHT": "front right door", "REAR_LEFT": "rear left door",
         "REAR_RIGHT": "rear right door", "TAILGATE": "tailgate", "HOOD_DOOR": "hood", "INNER_TAILGATE": "inner tailgate"}
BATTERY_WEAK_V = 12.2
LINK_DAYS = 365
POSITION_KEYS = {"position", "gps", "location", "latitude", "longitude"}


def log(msg):
    print(datetime.now().strftime("%H:%M:%S"), msg, flush=True)


def now_iso():
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def write_atomic(path, text, mode=None):
    tmp = path + ".tmp"
    with open(tmp, "w") as f:
        f.write(text)
    if mode is not None:
        os.chmod(tmp, mode)
    os.replace(tmp, path)


def http(method, url, token=None, form=None):
    """Returns (status, parsed json or text, headers). Never raises."""
    headers = {"Accept": "application/json"}
    data = None
    if token:
        headers["Authorization"] = "Bearer " + token
    if form is not None:
        data = urllib.parse.urlencode(form).encode()
        headers["Content-Type"] = "application/x-www-form-urlencoded"
    req = urllib.request.Request(url, data=data, headers=headers, method=method)
    try:
        with urllib.request.urlopen(req, timeout=40) as r:
            raw = r.read()
            status, hdrs = r.status, r.headers
    except urllib.error.HTTPError as e:
        raw, status, hdrs = e.read(), e.code, e.headers
    except Exception as e:
        return 0, str(e), {}
    try:
        return status, json.loads(raw.decode() or "null"), hdrs
    except ValueError:
        return status, raw[:300].decode(errors="replace"), hdrs


class Vehicle:
    def __init__(self, path):
        self.path = path
        with open(path) as f:
            self.rec = json.load(f)
        self.vin = self.rec.get("vin") or os.path.basename(path).split(".")[0]
        self.last = {}  # last good summary, reused when a poll fails

    def save(self):
        write_atomic(self.path, json.dumps(self.rec, indent=1), 0o600)

    def ensure_token(self):
        tok = self.rec.get("token", {})
        if tok.get("access_token") and tok.get("expires_at", 0) - time.time() > 300:
            return tok["access_token"]
        if not tok.get("refresh_token"):
            self.rec["needs_link"] = "no refresh token"
            self.save()
            return None
        status, body, _ = http("POST", TOKEN_URL, form={"grant_type": "refresh_token", "refresh_token": tok["refresh_token"],
                                                        "client_id": CID, "client_secret": SEC})
        if status == 200 and isinstance(body, dict) and body.get("access_token"):
            tok["access_token"] = body["access_token"]
            tok["expires_at"] = time.time() + float(body.get("expires_in", 3600))
            if body.get("refresh_token"):
                tok["refresh_token"] = body["refresh_token"]
            if body.get("id_token"):
                tok["id_token"] = body["id_token"]
            self.rec["token"] = tok
            self.rec.pop("needs_link", None)
            self.save()
            return tok["access_token"]
        desc = body.get("error_description", body.get("error", "")) if isinstance(body, dict) else str(body)
        log(f"{self.vin}: token refresh failed HTTP {status} {str(desc)[:160]}")
        if status in (400, 401):
            self.rec["needs_link"] = f"refresh refused (HTTP {status}) {now_iso()}"
            self.save()
        return None

    def note_drive(self, out):
        """Ford has no trip list. Each time the odometer has moved since the last read, the miles added are
        kept as one row in /state/<VIN>.trips.json (end = when the car reported the new odometer), so the
        cars page can show driving by month. Reads are POLL_SEC apart, so one row can cover several drives.
        No speed and no position are kept."""
        path = os.path.join(STATE_DIR, self.vin + ".trips.json")
        try:
            with open(path) as f:
                kept = json.load(f)
        except (OSError, ValueError):
            kept = {}
        kept.setdefault("trips", {})
        mi, at = out.get("odometer_mi"), out.get("odometer_at") or now_iso()
        if isinstance(mi, (int, float)):
            last = kept.get("last") or {}
            if isinstance(last.get("mi"), (int, float)) and mi - last["mi"] >= 0.3:
                kept["trips"][at] = {"end": at, "mi": round(mi - last["mi"], 1), "min": None, "mpg": None}
            if not last or mi >= last.get("mi", 0):
                kept["last"] = {"mi": mi, "at": at}
            write_atomic(path, json.dumps(kept, indent=1))
        if kept["trips"]:
            out["trips"] = [kept["trips"][e] for e in sorted(kept["trips"])]

    def poll(self):
        v = self.rec.get("vehicle", {}) or {}
        name = v.get("vehicleType") or f"{v.get('modelYear', '')} {v.get('modelName', '')}".strip()
        if not name or "--" in name:  # Ford's garage has blanks for some models (the F-350 came back as "2022 --")
            name = f"Ford {v.get('modelYear', '')} ({self.vin[-6:]})".replace("  ", " ")
        out = {"vin": self.vin, "brand": "Ford", "name": name,
               "linked": self.rec.get("linked"), "needs_link": self.rec.get("needs_link")}
        if self.rec.get("linked"):
            try:
                link_dt = datetime.strptime(self.rec["linked"], "%Y-%m-%d").replace(tzinfo=timezone.utc)
                out["link_expires"] = (link_dt.timestamp() + LINK_DAYS * 86400)
                out["link_expires_date"] = datetime.fromtimestamp(out["link_expires"], timezone.utc).strftime("%Y-%m-%d")
            except ValueError:
                pass
        token = self.ensure_token()
        if not token:
            out["needs_link"] = self.rec.get("needs_link") or "no token"
            return {**self.last, **out}

        status, tel, hdrs = http("GET", QUERY + "/telemetry", token)
        if status == 429:
            wait = int(hdrs.get("Retry-After", "62") or 62) if str(hdrs.get("Retry-After", "")).isdigit() else 62
            log(f"{self.vin}: rate limited, sleeping {wait}s")
            time.sleep(min(wait, 600))
            status, tel, hdrs = http("GET", QUERY + "/telemetry", token)
        if status != 200 or not isinstance(tel, dict):
            out["error"] = f"telemetry HTTP {status} {str(tel)[:120]}"
            if status == 401:
                self.rec["token"]["expires_at"] = 0  # force a refresh next round
                self.save()
            log(f"{self.vin}: {out['error']}")
            return {**self.last, **out}

        kept = {k: val for k, val in tel.items() if k.lower() not in POSITION_KEYS}
        if isinstance(kept.get("metrics"), dict):
            kept["metrics"] = {k: val for k, val in kept["metrics"].items() if k.lower() not in POSITION_KEYS}
        write_atomic(os.path.join(STATE_DIR, self.vin + ".telemetry.json"), json.dumps(kept, indent=1))

        m = tel.get("metrics", {}) if isinstance(tel.get("metrics"), dict) else {}
        odo = m.get("odometer", {})
        if isinstance(odo, dict) and isinstance(odo.get("value"), (int, float)):
            out["odometer_mi"] = round(odo["value"] / KM_PER_MI, 1)
            out["odometer_at"] = odo.get("updateTime")
        fuel = m.get("fuelLevel", {})
        if isinstance(fuel, dict) and isinstance(fuel.get("value"), (int, float)):
            out["fuel_pct"] = round(fuel["value"], 1)
        rng = m.get("fuelRange", {})
        if isinstance(rng, dict) and isinstance(rng.get("value"), (int, float)) and rng["value"] > 0:
            out["range_mi"] = round(rng["value"] / KM_PER_MI, 1)
        for k, val in m.items():
            if "oil" in k.lower() and isinstance(val, dict) and isinstance(val.get("value"), (int, float)):
                out["oil_life_pct"] = round(val["value"], 1)
                out["oil_key"] = k
                break
        try:
            self.note_drive(out)
        except Exception as e:
            log(f"{self.vin}: drive log not written: {type(e).__name__}: {e}")
        out.update(extras(m))
        try:
            out["more"] = everything(m, v)
        except Exception as e:
            log(f"{self.vin}: full reading list not built: {type(e).__name__}: {e}")
        out["telemetry_at"] = tel.get("updateTime") or max((x.get("updateTime", "") for x in m.values() if isinstance(x, dict)), default=None)
        out["metric_keys"] = sorted(m.keys())

        status, health, _ = http("GET", QUERY + "/vehicle-health/alerts", token)
        if status == 200:
            write_atomic(os.path.join(STATE_DIR, self.vin + ".health.json"), json.dumps(health, indent=1))
            out["alerts"] = flatten_alerts(health)
        else:
            out["alerts_error"] = f"HTTP {status}"
        if os.path.exists(os.path.join(IMAGE_DIR, self.vin + ".png")):
            out["image"] = "data/ford/" + self.vin + ".png"
        out["read_at"] = now_iso()
        out.pop("error", None)
        out.pop("needs_link", None)
        self.last = out
        return out


def door_name(d):
    """Ford names two-door cars' doors UNSPECIFIED_FRONT plus a side."""
    door = str(d.get("vehicleDoor", "door"))
    if door in DOORS:
        return DOORS[door]
    side = {"DRIVER": "driver", "PASSENGER": "passenger"}.get(d.get("vehicleSide") or d.get("vehicleOccupantRole"))
    pos = door.replace("UNSPECIFIED_", "").replace("_", " ").lower()
    return f"{side} {pos} door".replace("  ", " ") if side else f"{pos} door"


def extras(m):
    """Tires, battery, locks, doors and position from Ford's metrics dict; every part optional."""
    out = {}
    status = {t.get("vehicleWheel"): t.get("value") for t in m.get("tirePressureStatus") or [] if isinstance(t, dict)}
    tires = []
    for t in m.get("tirePressure") or []:
        if not isinstance(t, dict) or not isinstance(t.get("value"), (int, float)):
            continue
        placard = t.get("wheelPlacardFront") or t.get("wheelPlacardRear")
        st = status.get(t.get("vehicleWheel"))
        tires.append({"wheel": WHEELS.get(t.get("vehicleWheel"), t.get("vehicleWheel")), "psi": round(t["value"] / KPA_PER_PSI, 1),
                      "placard_psi": round(placard / KPA_PER_PSI, 1) if isinstance(placard, (int, float)) else None,
                      "low": st is not None and st != "NORMAL", "status": st, "at": t.get("updateTime")})
    if tires:
        out["tires"] = tires
    volts = m.get("batteryVoltage") or {}
    if isinstance(volts.get("value"), (int, float)):
        soc = m.get("batteryStateOfCharge") or {}
        out["battery"] = {"volts": round(volts["value"], 2), "at": volts.get("updateTime"),
                          "soc_pct": round(soc["value"]) if isinstance(soc.get("value"), (int, float)) and soc["value"] > 0 else None,
                          "weak": volts["value"] < BATTERY_WEAK_V}
    locks = [d for d in m.get("doorLockStatus") or [] if isinstance(d, dict)]
    if locks:
        all_doors = next((d for d in locks if d.get("vehicleDoor") == "ALL_DOORS"), locks[0])
        out["locked"] = all_doors.get("value") == "LOCKED"
    open_things = [door_name(d) for d in m.get("doorStatus") or [] if isinstance(d, dict) and d.get("value") == "AJAR"]
    if (m.get("hoodStatus") or {}).get("value") in ("OPEN", "AJAR"):
        open_things.append("hood")
    out["open"] = open_things
    pos = (m.get("position") or {})
    loc = (pos.get("value") or {}).get("location") or {}
    if isinstance(loc.get("lat"), (int, float)) and isinstance(loc.get("lon"), (int, float)):
        heading = ((m.get("heading") or {}).get("value") or {}).get("heading")
        out["position"] = {"lat": round(loc["lat"], 5), "lon": round(loc["lon"], 5), "at": pos.get("updateTime"),
                           "heading": round(heading) if isinstance(heading, (int, float)) else None}
    return out


# Readings the cars page already shows from the fields above, so everything() leaves them out.
SHOWN = {"odometer", "fuelLevel", "fuelRange", "oilLifeRemaining", "tirePressure", "tirePressureStatus", "batteryVoltage",
         "batteryStateOfCharge", "doorLockStatus", "position", "heading", "doorStatus", "windowStatus", "hoodStatus"}
# Ford metric: (group, label, kind). Anything Ford sends that is not named here is still listed, under its own name.
NAMED = {"ignitionStatus": ("Car state", "Ignition", ""), "gearLeverPosition": ("Car state", "Gear lever", ""),
         "parkingBrakeStatus": ("Car state", "Parking brake", ""), "vehicleLifeCycleMode": ("Car state", "Mode", ""),
         "compassDirection": ("Car state", "Facing", ""), "seatBeltStatus": ("Car state", "Seat belt", ""),
         "alarmStatus": ("Security", "Alarm", ""), "panicAlarmStatus": ("Security", "Panic alarm", ""),
         "doorPresenceStatus": ("Security", "Door presence", ""),
         "engineCoolantTemp": ("Temperatures", "Engine coolant", "temp"), "outsideTemperature": ("Temperatures", "Outside", "temp"),
         "ambientTemp": ("Temperatures", "Ambient", "temp"),
         "tirePressureSystemStatus": ("Tires", "Tire pressure system", ""),
         "tripFuelEconomy": ("Engine and sensors", "Trip fuel economy", ""),
         "engineSpeed": ("Engine and sensors", "Engine speed", "rpm"), "speed": ("Engine and sensors", "Speed at the last report", "speed"),
         "acceleratorPedalPosition": ("Engine and sensors", "Accelerator pedal", "pct"), "brakePedalStatus": ("Engine and sensors", "Brake pedal", ""),
         "brakeTorque": ("Engine and sensors", "Brake torque", "nm"), "torqueAtTransmission": ("Engine and sensors", "Torque at transmission", "nm"),
         "wheelTorqueStatus": ("Engine and sensors", "Wheel torque", ""), "yawRate": ("Engine and sensors", "Yaw rate", ""),
         "acceleration": ("Engine and sensors", "Acceleration", ""),
         "remoteStartCountdownTimer": ("Remote start", "Countdown", "sec"), "remoteStartRunDurationSetting": ("Remote start", "Run time setting", "sec")}
GROUPS = ("Car state", "Doors and windows", "Security", "Temperatures", "Tires", "Engine and sensors", "Remote start", "Other", "Car details")


def words(name):
    """camelCase or UPPER_SNAKE to plain words."""
    out = "".join(" " + ch.lower() if ch.isupper() and i and not name[i - 1].isupper() else ch for i, ch in enumerate(str(name)))
    return " ".join(out.replace("_", " ").split()).lower()


def show(val, kind=""):
    """One Ford value as text, in US units. None when Ford sent a blank or a placeholder."""
    if isinstance(val, bool):
        return "yes" if val else "no"
    if isinstance(val, (int, float)):
        if kind == "temp":
            return f"{val * 9 / 5 + 32:.0f} °F ({val:g} °C)"
        if kind == "speed":
            return f"{val / KM_PER_MI:.0f} mph"
        if kind == "sec":
            return f"{val / 60:g} min" if val >= 60 else f"{val:g} s"
        return f"{round(val, 2):g}" + {"rpm": " rpm", "pct": "%", "nm": " Nm"}.get(kind, "")
    if isinstance(val, str):
        return None if val in ("UNKNOWN", "UNDEFINED", "") else words(val)
    if isinstance(val, dict):
        parts = [f"{words(k)} {show(x)}" for k, x in val.items() if not isinstance(x, (dict, list)) and k not in ("sensorType", "detectionType") and show(x)]
        return ", ".join(parts) or None
    return None


def everything(m, vehicle):
    """Every reading Ford sends that the page does not already show, as rows {group, label, value, at}.
    The position is not repeated here, and electric-drive placeholders on a combustion car are left out."""
    rows = []

    def add(group, label, value, at=None):
        if value:
            rows.append({"group": group, "label": label, "value": value, "at": at})

    doors = [d for d in m.get("doorStatus") or [] if isinstance(d, dict)]
    hood = m.get("hoodStatus") or {}
    shut = [door_name(d) for d in doors if d.get("value") == "CLOSED"] + (["hood"] if hood.get("value") == "CLOSED" else [])
    ajar = [door_name(d) for d in doors if d.get("value") == "AJAR"] + (["hood"] if hood.get("value") in ("OPEN", "AJAR") else [])
    at = max([d.get("updateTime") or "" for d in doors] + [hood.get("updateTime") or ""], default="") or None
    add("Doors and windows", "Open", ", ".join(ajar), at)
    add("Doors and windows", "Closed", ", ".join(shut), at)
    wins = [w for w in m.get("windowStatus") or [] if isinstance(w, dict)]
    if wins:
        def gap(w):
            r = (w.get("value") or {}).get("doubleRange") or {}
            return r.get("upperBound") if isinstance(r.get("upperBound"), (int, float)) else None
        text = ", ".join(f"{words(w.get('vehicleSide') or '')} {'closed' if gap(w) == 0 else 'open ' + format(gap(w), 'g') + '%' if gap(w) is not None else 'not reported'}".strip() for w in wins)
        add("Doors and windows", "Front windows", text, max((w.get("updateTime") or "" for w in wins), default="") or None)

    flat = dict(m)
    for k, val in (m.get("configurations") or {}).items():  # settings sit one level down
        flat[k] = val
    flat.pop("configurations", None)
    for k, val in sorted(flat.items()):
        if k in SHOWN or k.lower() in POSITION_KEYS or "xev" in k.lower() or "hybrid" in k.lower():
            continue
        group, label, kind = NAMED.get(k, ("Other", words(k).capitalize(), ""))
        items = val if isinstance(val, list) else [val]
        for it in items:
            if not isinstance(it, dict) or "value" not in it:
                continue
            text = show(it["value"], kind)
            who = words(it.get("vehicleOccupantRole") or "") if isinstance(val, list) and it.get("vehicleOccupantRole") else ""
            if text and k == "tripFuelEconomy" and it["value"] == 0:
                text = "0, no figure for the current trip"
            add(group, label + (", " + who if who else ""), text, it.get("updateTime"))
    for k, label in (("color", "Color"), ("modelYear", "Model year"), ("modelCode", "Ford model code"), ("engineType", "Engine type")):
        x = (vehicle or {}).get(k)
        if x and "--" not in str(x):
            add("Car details", label, str(x).title() if k == "color" else "combustion" if x == "ICE" else str(x))
    rows.sort(key=lambda r: GROUPS.index(r["group"]) if r["group"] in GROUPS else len(GROUPS))
    return rows


def flatten_alerts(h):
    """Ford's shape is not documented; keep whatever carries text, capped."""
    found = []

    def walk(x, depth=0):
        if depth > 6 or len(found) >= 20:
            return
        if isinstance(x, dict):
            text = x.get("description") or x.get("message") or x.get("alertDescription") or x.get("title") or x.get("name")
            if str(text).lower() in ("success", "ok") or x.get("status") == 2000:  # Ford's response wrapper, not an alert
                text = None
            if text and any(k in x for k in ("severity", "status", "alertType", "category", "timestamp", "updateTime")):
                found.append({k: x[k] for k in ("alertType", "category", "severity", "status", "timestamp", "updateTime") if k in x} | {"text": str(text)[:200]})
                return
            for val in x.values():
                walk(val, depth + 1)
        elif isinstance(x, list):
            for val in x:
                walk(val, depth + 1)

    walk(h)
    return found


def car_metrics(brand, v):
    """Brand-neutral series the cars alert rules (prometheus/rules/cars.yml) watch."""
    lab = f'brand="{brand}",vin="{v["vin"]}",name="{v.get("name", "").replace(chr(34), "")}"'
    lines = [f"car_needs_link{{{lab}}} {1 if v.get('needs_link') else 0}"]
    for t in v.get("tires") or []:
        lines.append(f'car_tire_psi{{{lab},wheel="{t["wheel"]}"}} {t["psi"]}')
        lines.append(f'car_tire_low{{{lab},wheel="{t["wheel"]}"}} {1 if t.get("low") else 0}')
    if (v.get("battery") or {}).get("volts") is not None:
        lines.append(f"car_battery_volts{{{lab}}} {v['battery']['volts']}")
    return lines


def write_metrics(vehicles, ok):
    if not TEXTFILE:
        return
    lines = ["# HELP ford_collector_last_success_timestamp_seconds Last loop that read every linked Ford.",
             "# TYPE ford_collector_last_success_timestamp_seconds gauge",
             f"ford_collector_last_success_timestamp_seconds {time.time():.0f}" if ok else "ford_collector_last_success_timestamp_seconds 0"]
    for v in vehicles:
        lab = f'vin="{v["vin"]}",name="{v.get("name", "").replace(chr(34), "")}"'
        if v.get("odometer_mi") is not None:
            lines.append(f"ford_odometer_miles{{{lab}}} {v['odometer_mi']}")
        if v.get("fuel_pct") is not None:
            lines.append(f"ford_fuel_level_percent{{{lab}}} {v['fuel_pct']}")
        if v.get("oil_life_pct") is not None:
            lines.append(f"ford_oil_life_percent{{{lab}}} {v['oil_life_pct']}")
        if v.get("link_expires"):
            lines.append(f"ford_link_expires_timestamp_seconds{{{lab}}} {v['link_expires']:.0f}")
        lines.append(f"ford_vehicle_needs_link{{{lab}}} {1 if v.get('needs_link') else 0}")
        lines.append(f"ford_vehicle_alerts{{{lab}}} {len(v.get('alerts') or [])}")
        lines += car_metrics("Ford", v)
    lines.append(f'car_collector_last_success_timestamp_seconds{{brand="Ford"}} {time.time():.0f}' if ok else 'car_collector_last_success_timestamp_seconds{brand="Ford"} 0')
    write_atomic(os.path.join(TEXTFILE, "ford.prom"), "\n".join(lines) + "\n")


def main():
    if not CID or not SEC:
        log("FORDCONNECT_CLIENT_ID / FORDCONNECT_CLIENT_SECRET missing; sleeping")
        while True:
            time.sleep(3600)
    vehicles = {}
    while True:
        # Only <VIN>.json is a consent file; <VIN>.telemetry.json and <VIN>.health.json are ours.
        paths = sorted(p for p in glob.glob(os.path.join(STATE_DIR, "*.json")) if os.path.basename(p).count(".") == 1)
        for p in paths:
            if p not in vehicles:
                try:
                    vehicles[p] = Vehicle(p)
                    log(f"linked vehicle file: {os.path.basename(p)}")
                except Exception as e:
                    log(f"{p}: unreadable ({e})")
        for p in list(vehicles):
            if p not in paths:
                del vehicles[p]
        results, ok = [], True
        for p in paths:
            if p not in vehicles:
                continue
            try:
                r = vehicles[p].poll()
            except Exception as e:
                r = {"vin": vehicles[p].vin, "error": f"{type(e).__name__}: {e}"}
                log(f"{vehicles[p].vin}: {r['error']}")
            if r.get("error") or r.get("needs_link"):
                ok = False
            results.append(r)
        out = {"generated": now_iso(), "poll_sec": POLL, "linked": len(results), "vehicles": results}
        write_atomic(OUT_JSON, json.dumps(out, indent=1))
        write_metrics(results, ok)
        log(f"wrote {OUT_JSON}: " + (", ".join(f"{r.get('name', r['vin'])} {r.get('odometer_mi', '?')} mi" + (" NEEDS LINK" if r.get("needs_link") else "") for r in results) or "no vehicles linked yet"))
        time.sleep(POLL if results else 60)


if __name__ == "__main__":
    main()
