# FordConnect home dashboard

Two small Python scripts that read a Ford's odometer, fuel, oil life, tire
pressure, 12 V battery and lock state through Ford's official read-only
FordConnect Query API, and write the result as one JSON file a web page can
show.

The full write-up, with the lessons that cost us time, is at
[nielsen.net/notes/fordconnect-api-home-car-dashboard.html](https://nielsen.net/notes/fordconnect-api-home-car-dashboard.html).

This is an example of what works for us. It comes as is, with no support.
We aren't affiliated with Ford, and Ford didn't make or endorse this code.
We're glad Ford gives owners this access, and we haven't paid anything for
it. Ford can change the API, so check
its docs before you build on this.

![Example cars page with two cards, one per car](docs/fleet.jpg)

![Example page for one car: dashboard and readings](docs/car.jpg)

Both pictures show two example cars with made-up data. The web page itself
isn't in this repo. The scripts here produce the data behind it:
[examples/ford.json](examples/ford.json) is a sample of the output.

## What's here

| File | What it does |
| --- | --- |
| `fordconnect_auth.py` | Links one car. Starts a local web server, sends you to Ford's login, trades the code for tokens, and saves a token file named after the VIN. Run it once per car. |
| `fordconnect_collector.py` | Runs all the time. Every four hours it refreshes each car's token, reads the telemetry and health alerts, converts the units, and writes `ford.json`. It can also write Prometheus metrics. |
| `examples/ford.json` | Sample output with made-up values. |
| `examples/map.html` | A one-file map page that puts a pin on each car's last position. |
| `docker-compose.example.yml` | One way to run the collector. |
| `fordconnect.env.example` | The two settings the link script needs. |

Both scripts use only Python's standard library. We run them on Python 3.12.

## Set it up

1. Register an app on [Ford's developer site](https://developer.ford.com/).
   You get a client ID and a client secret. Set the redirect address to
   `http://localhost:8080/callback`.
2. Copy `fordconnect.env.example` to `~/fordconnect.env` and fill it in.
3. Link a car:

   ```
   python3 fordconnect_auth.py
   ```

   Open the address it prints, sign in with the Ford account that owns the
   car, and pick one car. The script saves
   `state/fordconnect/<VIN>.json` next to itself. Repeat for each car.
4. Start the collector. With Docker, copy `docker-compose.example.yml` to
   `docker-compose.yml`, put the same two settings in a `.env` file beside
   it, and run `docker compose up -d`.
5. Read `data/ford.json` from your own page or script.

If the collector runs on another machine, set `COLLECTOR_HOST` (like
`user@host`) and `COLLECTOR_DIR` before you run the link script. It then
copies the token file over with `rsync` and restarts the collector.

## The map

![Example map with one pin per car](docs/map.jpg)

`examples/map.html` reads the collector's JSON file and draws one pin per
car. To try it with the sample data:

```
cd examples
python3 -m http.server
```

Then open `http://localhost:8000/map.html`. To show your own cars, copy the
page next to your `ford.json`, or change the `FEED` line at the top of its
script.

How it's set up:

- [Leaflet](https://leafletjs.com/) 1.9.4 draws the map. The page loads it
  from unpkg with integrity hashes, so the browser refuses a changed file.
- The map tiles come from [OpenStreetMap](https://www.openstreetmap.org/copyright).
  Keep the credit line on the map, and read their tile usage policy before
  you put this on a busy site.
- Cars parked within about 50 meters of each other share one pin and one
  label.
- No API key and no account. The two outside things the page loads are
  Leaflet and the tiles. Each viewer's browser asks OpenStreetMap for tiles
  of the area on screen, so that server can tell roughly where your cars
  are.

## Settings

Link script:

| Setting | Default | Meaning |
| --- | --- | --- |
| `FORDCONNECT_ENV` | `~/fordconnect.env` | File with the client ID and secret |
| `COLLECTOR_HOST` | not set | Where to copy the token file |
| `COLLECTOR_DIR` | not set | The collector's folder on that host |

Collector:

| Setting | Default | Meaning |
| --- | --- | --- |
| `FORDCONNECT_CLIENT_ID` | required | From your Ford app |
| `FORDCONNECT_CLIENT_SECRET` | required | From your Ford app |
| `STATE_DIR` | `/state` | Token files, one per car |
| `DATA_DIR` | `/data` | Where `ford.json` goes |
| `TEXTFILE_DIR` | not set | Folder for Prometheus metrics; skipped when not set |
| `POLL_SEC` | `14400` | Seconds between reads |

## Good to know

- It's for your own cars. Each one needs its owner's Ford sign-in before
  Ford shares anything.
- Tested in November 2026 on two US cars with a US Ford account.
- Read only. The scripts never send a car a command.
- Ford limits how often you can ask about each car. We hit the limit at
  about a dozen calls an hour, so don't test calls by hand while the
  collector runs.
- Ford's consent lasts one year. When a refresh is refused, the collector
  marks the car `needs_link` and you run the link script again.
- The token files hold secrets. The scripts make them readable only by
  your own account. Keep them and your `.env` file out of git.
- `ford.json` includes the car's last position, rounded. Think about who
  can reach the page that shows it. The raw reply the collector keeps on
  disk has the position removed.

## License

MIT. See [LICENSE](LICENSE).
