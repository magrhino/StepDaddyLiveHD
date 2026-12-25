# AGENTS.md

StepDaddyLiveHD is a Reflex + FastAPI app that proxies DLHD live TV as M3U/HLS
playlists and an XMLTV guide for IPTV clients. This repo is a **fork** of
`Plaza4756/StepDaddyLiveHD`, and its `master` is deployed automatically (see
"Fork workflow"). Setup, env vars and endpoints for users are in `README.md`.

## Commands

Python 3.13. Run everything from the repo root.

```bash
python -m venv .venv && source .venv/bin/activate
pip install -r requirements.txt pytest httpx ruff==0.17.6
ruff check .               # lint (config: ruff.toml)
ruff format --check .      # format check; upstream-owned files are excluded
python -m pytest -q tests  # unit tests; no network access needed
```

These are the required CI checks (`ruff`, `python tests`). Run them before
every commit. `ruff check --fix .` and `ruff format .` apply fixes. To run the
app, use the README's local or Docker steps. Playback also needs a cloakbrowser
sidecar (`CDP_HOST`), so tests are the normal way to verify changes.

## Layout

- `StepDaddyLiveHD/backend.py`: FastAPI routes (`/playlist.m3u8`, `/stream`,
  `/key`, `/content`, `/epg.xml`, `/events.m3u8`, `/event/<n>.m3u8`, `/logo`)
  and the two background refresh loops.
- `StepDaddyLiveHD/step_daddy.py`: DLHD client. It loads channels, scrapes
  stream tokens (Turnstile tickets via the cloakbrowser CDP endpoint), caches
  tokens per channel, and backs off when DLHD blocks the IP (`UpstreamBlocked`).
- `StepDaddyLiveHD/events.py`: schedule parsing, event slots and XMLTV. It is
  pure Python with no reflex/rxconfig imports; keep it that way so it stays
  unit-testable.
- `StepDaddyLiveHD/gif_segment.py`: decodes segments DLHD hides in GIF pixels.
  Pure Python, like `events.py`.
- `StepDaddyLiveHD/segment_stats.py`: the periodic `/content` timing summary
  (fetch and unwrap times, wrapper format). Pure Python, like `events.py`.
- `StepDaddyLiveHD/StepDaddyLiveHD.py`, `pages/`, `components/`: the Reflex
  web UI. The app mounts `backend.fastapi_app` and registers the refresh loops
  as lifespan tasks.
- `rxconfig.py`: reads runtime config from env vars.
- `tests/`: pytest; `tests/fixtures/` holds saved DLHD HTML.

## Fork workflow

- **Upstream-owned files** (everything upstream has: `step_daddy.py`,
  `backend.py`, `pages/`, `components/`, `rxconfig.py`, `Dockerfile`,
  `requirements.txt`, `docker-compose.yml`, `.env`) are merged from upstream
  regularly. Keep edits there small and local, and don't reformat or reorder
  them: every unrelated line becomes a merge conflict. `ruff.toml`'s
  `[format] exclude` lists them.
- Some upstream-owned lines point at this fork on purpose: the README's
  fork notice, Quickstart, Security section and clone URLs, and the `image:`
  line in `docker-compose.yml`. Keep the fork's version when an upstream merge
  conflicts there.
- **Fork-owned files**: `events.py`, `gif_segment.py`, `segment_stats.py`, `tests/`, `.github/`,
  `ruff.toml`, `AGENTS.md`. Change these freely.
- `.github/workflows/upstream-sync.yml` opens an `upstream-sync` PR whenever
  upstream moves. Its CI runs on master merged with upstream's tip and reports
  back as commit statuses. Don't push to that branch; it is force-pushed.
- `pr/*`, `feat/hide-nsfw` and `fix/events-after-midnight` back open PRs on
  upstream. Don't rebase, force-push or delete them unless asked.
- Every push to `master` publishes `ghcr.io/magrhino/step-daddy-live-hd:latest`,
  which the owner's server runs. Treat a merge to `master` as a deploy.

## Conventions

- Conventional Commits: `type(scope): summary`. Allowed types are feat, fix,
  docs, test, refactor, chore, ci, build, perf, style and revert. One logical
  change per PR, opened against `master`.
- Add or update a test with every behavior change. Fake network calls with
  `monkeypatch` on `backend.step_daddy` or its `_session`; tests must never
  reach DLHD.
- Log through the module `logger`, not `print`.
- `.env` is upstream's tracked template of defaults. Never put real values or
  secrets in it.

## Gotchas

- DLHD rate-limits and blocks by IP, and every channel shares that block. Don't
  add retries or polling that call DLHD more often; respect `UpstreamBlocked`
  and its back-off.
- cloakbrowser's free build allows one browser session at a time (see
  `_browser_lock`); serialize anything that needs a ticket.
- Background loops must let `asyncio.CancelledError` propagate, or shutdown
  hangs until the container is killed. `except Exception` is fine.
- With `HIDE_NSFW` on (the default), `/stream` returns 503 until a channel list
  has loaded. In route tests, set `step_daddy._channels_loaded = True`.
- Tests stub `rxconfig` when reflex isn't importable. Follow the pattern at the
  top of an existing test file.
