# Home Departure Board

A wall-mounted or tablet-displayed web dashboard that shows everything needed to leave the house in under 5 seconds of glance time.

## Features

- **Real-time Transit Departures** - STM bus and metro departures
- **BIXI Station Status** - Bike and dock availability
- **Weather Overview** - Temperature, conditions, wind, precipitation, humidity, air quality (AQI), and sunrise/sunset times
- **Near me** - tap 📍 Near me and allow location: the stops within ~500 m, the next buses at each, which ones
  you can still walk to in time, and a "Leave in N min" suggestion. Your position is sent (by POST) to your own
  server for that one calculation and isn't stored or logged.
- **Tab follows the clock** - Home → Work from 3 a.m. to noon, Work → Home from noon; a tab you pick sticks until
  the next switch (`MORNING_HOUR` / `SWITCH_HOUR` in `index.html`). On a phone, departures come first and the
  Today cards are one row you swipe sideways.
- **Today strip** - métro line status (STM i3 API), "Should I bike?", toddler outfit for the morning,
  today's calendar events, next garbage / recycling / food-waste pickup (Ville de Montréal Info-collectes open
  data, CC-BY 4.0)

## Quick Start

### Prerequisites

- Python 3.8 or higher
- pip (Python package manager)

### Installation

1. **Clone or download this repository**

2. **Create a virtual environment and install Python dependencies:**
   ```bash
   python3 -m venv venv
   source venv/bin/activate  # On Windows: venv\Scripts\activate
   pip install -r requirements.txt
   ```

3. **Configure the application:**
   Edit `config.yaml` with your settings:
   - Add your STM stop IDs
   - Add your BIXI station IDs
   - Set your location (latitude/longitude)

4. **Start the backend server:**
   
   **Option A: Use the startup script (recommended):**
   ```bash
   ./start.sh
   ```
   
   **Option B: Manual start:**
   ```bash
   source venv/bin/activate  # Activate virtual environment
   python3 app.py            # FLASK_DEBUG=1 for the debugger (localhost only)
   ```
   
   The server will start on `http://localhost:5001` (port 5001 to avoid AirPlay conflicts on macOS)

5. **Open the dashboard:**
   Open your browser and go to: `http://localhost:5001`

## Running on the VPS (recommended)

Homeboard runs next to smallweb on the Hetzner server, published only to your own devices over Tailscale at
`https://<server>.<tailnet>.ts.net:8001`.

- **Deploys are automatic.** The repo has an `.autodeploy` file, so the server's `autodeploy` picks up every new
  commit on `main` (new repos are noticed within the hour, then updates within ~2 minutes). It runs
  `deploy/setup.sh`: code in `/opt/homeboard`, gunicorn on `127.0.0.1:8001` as the `homeboard` user,
  `tailscale serve` on port 8001.
- **First time only:** add the STM key on the server, then restart:
  `ssh root@smallweb`, `nano /etc/homeboard/env` (set `STM_API_KEY=`), `systemctl restart homeboard`.
  The same file takes `STOP_IDS`, `BIXI_STATION_IDS`, `LATITUDE`, `LONGITUDE`.
- **By hand instead:** `ssh root@smallweb 'curl -fsSL https://raw.githubusercontent.com/RanbirSinghLive/homeboard/main/deploy/setup.sh | bash'`
- **Optional settings** in `/etc/homeboard/env`:
  - `GCAL_ICS_URLS` — Google Calendar's *Secret address in iCal format* (Calendar settings → your calendar →
    Integrate calendar), comma-separate several. Shows today's remaining events. Treat it like a password.
  - `BIXI_STATION_IDS` — home station first, work station last; "Should I bike?" checks bikes at the start and
    docks at the end (reversed on the Work → Home tab).
- **Live times through your browser.** STM's API answers browsers in Canada but not the server, so the page
  fetches STM's live feed itself (~2 MB; every 30 s on a big screen, 60 s on a phone, only while the page is
  on screen), keeps only the stops the board needs, and posts those rows to `/api/live`. The board uses them
  for 90 s. The page gets the key from `/api/client-config` (only reachable over your tailnet); set
  `STM_BROWSER=off` to stop that. Tap **● Live** next to the clock to turn live fetching off on a device.
- **When STM's live API can't be reached** (it times out from servers outside Canada), buses come from
  STM's published timetable instead, marked ⏱, and the métro status card is hidden. The timetable is
  downloaded weekly into `data/schedule.sqlite` (~200 MB, built in the background in about a minute).
  A failed live attempt is retried every 5 minutes; set `STM_REALTIME=off` to stop trying altogether.
- **Health / logs:** `/api/health`, `journalctl -u homeboard -n 50`.
- The commute panels (stops, routes, directions) live in `DEFAULT_PANELS` in `app.py` and can be overridden
  with a `panels:` section in `config.yaml`.

## Configuration

Edit `config.yaml` to customize:

### Transit Stops
Find your STM stop IDs:
- Visit [STM website](https://www.stm.info/en/info/networks/metro/bus)
- Use the STM mobile app
- Look for stop codes at bus stops

### BIXI Stations
Find BIXI station IDs:
- Use the BIXI mobile app
- Visit [BIXI website](https://bixi.com)
- Station IDs are displayed on station screens

### Location
Set your home location for weather and AQI:
- Use Google Maps to find your latitude/longitude
- Default is set to downtown Montreal (45.5017, -73.5673)


## Running on Hardware

### Raspberry Pi

1. Install Python and dependencies on your Pi
2. Start the Flask server:
   ```bash
   python app.py
   ```
3. Open the dashboard in a browser (Chromium in kiosk mode recommended)
4. Set up auto-start (see below)

### Android Tablet / Amazon Fire HD

1. Install a web server app (e.g., "Simple HTTP Server")
2. Upload `index.html` to the server
3. Point the server to your backend API (update API_BASE in index.html if needed)
4. Open the dashboard in a browser
5. Set browser to fullscreen/kiosk mode

### Auto-Start on Raspberry Pi

Create a systemd service file `/etc/systemd/system/homeboard.service`:

```ini
[Unit]
Description=Home Departure Board
After=network.target

[Service]
Type=simple
User=pi
WorkingDirectory=/path/to/homeboard
ExecStart=/usr/bin/python3 /path/to/homeboard/app.py
Restart=always

[Install]
WantedBy=multi-user.target
```

Enable and start:
```bash
sudo systemctl enable homeboard
sudo systemctl start homeboard
```

## API Endpoints

The backend provides the following endpoints:

- `GET /api/dashboard` - Get all dashboard data (recommended)
- `GET /api/transit` - Get transit departures
- `GET /api/bixi` - Get BIXI station status
- `GET /api/weather` - Get weather data (includes AQI)
- `GET /api/aqi` - Get air quality data (standalone endpoint)
- `GET /api/sunrise-sunset` - Get sunrise/sunset times
- `GET /api/health` - Health check

## Troubleshooting

### Backend not starting
- Check Python version: `python3 --version` (should be 3.8+)
- Make sure virtual environment is activated: `source venv/bin/activate`
- Verify dependencies: `pip list` (should show Flask, flask-cors, requests, PyYAML)
- Check port 5001 is not in use: `lsof -i :5001`
- If you see "ModuleNotFoundError", run: `pip install -r requirements.txt` inside the virtual environment

### No transit data
- Verify stop IDs in `config.yaml` are correct
- Check STM API is accessible: `curl https://api.stm.info/pub/od/gtfs-rt/ic/v2/tripUpdates`
- Note: Full GTFS-Realtime parsing requires additional setup (see below)

### No BIXI data
- Verify station IDs in `config.yaml` are correct
- Check BIXI API: `curl https://api-core.bixi.com/gbfs/en/station_status.json`

### Weather/AQI not loading
- Verify location coordinates in `config.yaml`
- Check internet connection
- Verify Open-Meteo API is accessible

## Advanced: Full STM GTFS-Realtime Support

The current implementation includes a simplified STM data structure. For full GTFS-Realtime parsing, you'll need to:

1. Install protobuf and GTFS-Realtime bindings:
   ```bash
   pip install protobuf gtfs-realtime-bindings
   ```

2. Update `fetch_stm_departures()` in `app.py` to parse the protobuf feed

## Development

### Project Structure

```
homeboard/
├── app.py              # Flask backend API
├── index.html          # Front-end dashboard
├── config.yaml         # Configuration file
├── requirements.txt    # Python dependencies
└── README.md          # This file
```

### Adding New Widgets

1. Add data fetching function in `app.py`
2. Add API endpoint in `app.py`
3. Add rendering function in `index.html`
4. Add widget HTML in dashboard render function

## License

This project is provided as-is for personal use.

## Credits

Built for Montréal commuters who need to leave the house quickly!

