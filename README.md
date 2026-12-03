> **About this fork:** this is a maintained fork of [Plaza4756/StepDaddyLiveHD](https://github.com/Plaza4756/StepDaddyLiveHD). It adds live-event channels and an XMLTV guide, and fixes several security issues, including server-side request forgery through `/logo` and the stream proxy URLs. It publishes its own image, `ghcr.io/magrhino/step-daddy-live-hd`. Issues and pull requests are welcome here. Thanks to Plaza4756 for the original project.

# 🎉 Status
✅ Working fine. Report any issues.

> ⚠️ **Important:** Latest DLHD backend changes require solving cloudflare turnstile non-interactive challenge before issueing playlist auth ticket. This is achieved using cloakbrowser sidecar container. Make sure to update `.env` and `docker-compose.yml` with latest changes before pulling the new container image.
---

# StepDaddyLiveHD 🚀

A self-hosted IPTV proxy built with [Reflex](https://reflex.dev), enabling you to watch over 1,000 📺 TV channels and search for live events or sports matches ⚽🏀. Stream directly in your browser 🌐 or through any media player client 🎶. You can also download the entire playlist (`playlist.m3u8`) and integrate it with platforms like Jellyfin 🍇 or other IPTV media players.

---

## ✨ Features

- **📱 Stream Anywhere**: Watch TV channels on any device via the web or media players.
- **📄 Playlist Integration**: Download the `playlist.m3u8` and use it with Jellyfin or any IPTV client.
- **⚙️ Customizable Hosting**: Host the application locally or deploy it via Docker with various configuration options.
- **m3u8 Stream Extraction Caching**: Improves network latency from few seconds to sub 1 second. This is useful when running the container behind vpn e.g. gluetun
- **🏟️ Live Events and TV Guide**: Each live event gets its own channel in `events.m3u8`, plus an XMLTV guide at `epg.xml` (see [Live events](#live-events)).

---

## ⚡ Quickstart

You only need Docker with Compose. There's nothing to clone or build: the image is prebuilt for `linux/amd64`.

```bash
mkdir step-daddy-live-hd && cd step-daddy-live-hd
curl -fsSLO https://raw.githubusercontent.com/magrhino/StepDaddyLiveHD/master/docker-compose.yml
curl -fsSLO https://raw.githubusercontent.com/magrhino/StepDaddyLiveHD/master/.env
```

In `.env`, set `REFLEX_API_URL` to the address your devices will use, e.g. `http://192.168.1.50:3535`. Then start it:

```bash
docker compose up -d
```

Open `http://<server ip>:3535` in a browser. To use it from an IPTV app, add:

- Channels: `http://<server ip>:3535/playlist.m3u8`
- Live events: `http://<server ip>:3535/events.m3u8`
- Guide (EPG): `http://<server ip>:3535/epg.xml`

To update, run `docker compose pull && docker compose up -d` in the same folder.

> 🔒 There is no login. Anyone who can reach the port can watch through your server, so keep it on your LAN or VPN, or put authentication in front of it.

---

## 🐳 Docker Installation (Recommended)

> ⚠️ **Important:** If you plan to use this application across your local network (LAN), you must set `REFLEX_API_URL` to the **local IP address** of the device hosting the server in `.env`.

1. Make sure you have Docker and Docker Compose installed on your system.
2. Clone the repository and navigate into the project directory:
   ```bash
   git clone https://github.com/magrhino/StepDaddyLiveHD
   cd StepDaddyLiveHD
   ```
3. Edit `.env` file as per your requirements. e.g. set `REFLEX_API_URL=http://<local ip>:3535`
4. Run the following command to start the application:
   ```bash
   docker compose up -d
   ```
5. Access the front end on `http://<local ip>:3535` via browser

To update the container when there are new commits to repo:
1. Navigate into project directory
2. Stop the running application by
   ```bash
   docker compose down
   ```
3. Pull the latest image by
   ```bash
   docker compose pull
   ```
4. Restart the application with latest changes by
   ```bash
   docker compose up -d
   ```

To locally build the container image for developement:
1. Navigate into the project directory
2. Run the following command to build the container and start the application::
   ```bash
   docker compose -f docker-compose-dev.yml up -d --build
   ```
---

## 🖥️ Local Installation

1. Install Python 🐍 (tested with version 3.13).
2. Clone the repository and navigate into the project directory:
   ```bash
   git clone https://github.com/magrhino/StepDaddyLiveHD
   cd StepDaddyLiveHD
   ```
3. Create and activate a virtual environment:
   ```bash
   python -m venv venv
   source venv/bin/activate  # On Windows: venv\Scripts\activate
   ```
4. Install the dependencies:
   ```bash
   pip install -r requirements.txt
   ```
5. Initialize Reflex:
   ```bash
   reflex init
   ```
6. Run the application in production mode:
   ```bash
   reflex run --env prod
   ```

### Development

Lint and formatting use [Ruff](https://docs.astral.sh/ruff/) 0.17.6, configured in `ruff.toml`. CI runs the same checks on every pull request.

```bash
pip install ruff==0.17.6 pytest httpx
ruff check .
ruff format --check .
python -m pytest -q tests
```

`ruff check --fix .` and `ruff format .` apply fixes. The formatter skips upstream-owned files; `ruff.toml` lists them.

---

## ⚙️ Configuration

### Environment Variables

- **PORT**: Set a custom front end (web ui) port for the server.
- **REFLEX_API_URL**: Set the domain or IP where the server is reachable.
- **SOCKS5**: Proxy DLHD traffic through a SOCKS5 server if needed.
- **PROXY_CONTENT**: Proxy video content itself through your server (optional). Leave it as TRUE to avoid any CORS errors while fetching the stream.
- **HIDE_NSFW**: Hide DLHD's explicit adult (18+) channels from the channel list, search, and `playlist.m3u8`, and refuse their streams. Defaults to TRUE; set it to FALSE to show them.
- **REFLEX_BACKEND_PORT**: Custom backend port for the server. Useful when running behind vpn (e.g. gluetun) and there is a port conflict. Leave unchanged otherwise.

### Live events

The DLHD schedule (refreshed every 15 minutes) is exposed for IPTV apps:

- **`/epg.xml`**: XMLTV guide. `/playlist.m3u8` entries carry `tvg-id="dlhd-<id>"` matching it, and the event slots below use `dlhd-event-NN`.
- **`/events.m3u8`**: a fixed list of channels "DLHD Event 01..N" (group `DLHD Events`).
- **`/event/<n>.m3u8`**: streams whatever event slot *n* carries right now (404 between events). Events take the lowest free slot from 15 minutes before kickoff until kickoff + duration. A slot that is being watched keeps its event for up to 2 hours past that, so overtime isn't cut off. If an event's first channel fails, its other channels are tried.

Environment variables:

- **EVENT_SLOTS**: number of event slots (default `200`; a busy day needs about 160). If events don't fit, the log says how many slots would fit them all.
- **EVENT_INCLUDE**: regex (case-insensitive) searched in `"<category>: <title>"`; only matching events get slots, e.g. `\b(NBA|NFL|NHL|MLB|NCAA)\b`. Default: all.
- **EVENT_EXCLUDE**: regex for events left out of slots and the guide (default `^Upcoming Events:`, which lists far-future events under today's date). Set it empty to disable.
- **EVENT_DURATION_MINUTES**: assumed event length, since DLHD gives no end times (default `180`).
- **EVENT_LEAD_MINUTES**: how early a slot switches to its next event (default `15`).

Schedule times are labelled "UK GMT" by DLHD and treated as UTC.

---

## 🗺️ Site Map

### Pages Overview:

- **🏠 Home**: Browse and search for TV channels.
- **📥 Playlist Download**: Download the `playlist.m3u8` file for integration with media players.

---

## 📸 Screenshots

**Home Page**
<img alt="Home Page" src="https://files.catbox.moe/qlqqs5.png">

**Watch Page**
<img alt="Watch Page" src="https://files.catbox.moe/974r9w.png">


---

## 🔒 Security

The app has no authentication, so don't expose it to the internet without something in front of it. To report a vulnerability, use **Report a vulnerability** on this repository's Security tab rather than a public issue.

---

## 📚 Kodi Addon

Check out the [dlhd-kodi](https://github.com/Plaza4756/dlhd-kodi) for Kodi addon to access the daddylive channels!
