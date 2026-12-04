# Contributing to Clipper for Google Photos

Thanks for helping. Bug reports, ideas and pull requests are all welcome.

## Reporting a bug

Open an issue with:
- your OS, Python version (`python3 --version`) and ffmpeg version (`ffmpeg -version | head -1`)
- what you did, what you expected, and what happened
- the terminal output, and a screenshot if it's visual

Never paste your `client_secret_*.json`, anything from `.secrets/`, or video URLs from the terminal: they grant access to your account or your photos.

## Running it

```bash
./start.sh                       # or: python3 app.py --port 8765 --no-browser
```

There's no build step and no dependencies beyond the Python standard library and ffmpeg. Edit a file and restart the server; reload the page for changes to `static/index.html`.

Your sign-in, queue and download history live in `.secrets/`. Rename that folder if you want to test the first-run setup from scratch.

## Finding your way around

| File | What it does |
|---|---|
| `app.py` | Local HTTP server: routes, app state, picker sessions, the video range proxy, and the localhost-only request guard |
| `gphotos_api.py` | OAuth 2.0 with PKCE, token refresh, Google Photos Picker API calls, thumbnails, and resolving a playable stream URL |
| `media_worker.py` | ffprobe metadata, filmstrip frame grabs, the ffmpeg clip-job queue, retries and download history |
| `static/index.html` | The whole UI: HTML, CSS and JavaScript in one file |
| `static/icon.svg` | App icon |
| `start.sh` | Launcher |

## Guidelines

- Keep it dependency-free: standard-library Python and plain HTML/CSS/JS, no frameworks or build tools.
- Never download a whole video when a range request will do.
- Everything stays local: no analytics, no third-party requests, and the server binds only to `127.0.0.1`. Any new endpoint goes through the same Host/Origin check as the rest.
- Request the narrowest Google scopes that work. The app uses `photospicker.mediaitems.readonly`, plus `openid email` to show who's signed in.
- Saved files in `.secrets/` (queue, history, last session) must keep loading after your change. New fields should be optional.

By contributing, you agree that your contributions are licensed under the [MIT License](LICENSE).
