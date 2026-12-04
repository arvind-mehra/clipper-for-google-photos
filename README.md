# Clipper for Google Photos

![Clipper for Google Photos: a video from Google Photos with a 9-second clip selected on the filmstrip timeline](docs/screenshot.png)

Clipper lets you cut a clip out of a Google Photos video without downloading the whole file. It streams the video from Google Photos, you scrub to the part you want and mark a start and an end, and ffmpeg downloads only that part. Handy for long videos, where downloading everything to keep a few seconds takes a while.

It's a small web app that runs on your own computer. You need Python, ffmpeg and your own Google OAuth client (setup below).

## Features

- **Scrub without downloading**: videos stream straight from Google Photos using HTTP Range requests, so seeking anywhere is instant.
- **A timeline you can find things in**: a filmstrip of frames, time labels, and a preview frame as you hover. Zoom in (pinch, ⌘-scroll, or **+**) to land on the exact moment in a 2-hour ride.
- **Precise trimming**: drag the handles, type timestamps, or press **I** / **O** at the playhead. Step frame by frame with **,** and **.**. Preview the selection before you save it.
- **Three download modes**:
  - **Fast**: copies Google's streaming copy (up to 1080p) with no re-encoding, near-instant. The cut starts at the nearest keyframe, so it can begin a moment early.
  - **Frame-exact**: re-encodes so the cut lands on the exact frame. Slower.
  - **Original**: copies your original upload untouched, for example full 4K.
- **Queue**: line up several clips from several videos and download them in one go. The queue survives restarts.
- **Private by design**: you only grant access to the videos you pick (Google Photos Picker API, read-only). Credentials and tokens stay on your machine.

## Requirements

- Python 3.9 or later (standard library only, no `pip install`)
- `ffmpeg` and `ffprobe` on your PATH (`brew install ffmpeg` on macOS)
- A Google account, plus a free Google Cloud project for the OAuth client (one-time setup, below)

Built and tested on macOS. It should run on Linux and Windows too, except **Reveal in Finder**, which is macOS only.

## Setup

### 1. Create a Google OAuth client (once)

These steps match the Google Cloud Console as of December 2026. Google renames pages and moves buttons now and then, so yours may look a little different. If you get stuck, Google's [Picker API docs](https://developers.google.com/photos/picker) have the current version.

Google requires every copy of this app to use its own OAuth client. It's free and takes about five minutes. The app shows the same steps on its setup screen.

1. **Create a project.** Open the [Google Cloud Console](https://console.cloud.google.com/projectcreate) and create a new project. Any name works. Keep it selected at the top of the page for the next steps.
2. **Enable the Google Photos Picker API.** Open the [Google Photos Picker API](https://console.cloud.google.com/apis/library/photospicker.googleapis.com) page in the API Library and click **Enable**. If the link doesn't land there, search the API Library for "Google Photos Picker API". (Not the "Photos Library API", which this app doesn't use.)
3. **Set up sign-in.** Open [Google Auth Platform](https://console.cloud.google.com/auth/overview) and click **Get started**. Give it any app name and your email, and choose **External** as the audience. Then go to **Audience → Test users** and add your own Google account.
4. **Create the client and download it.** Go to [Clients → Create client](https://console.cloud.google.com/auth/clients/create), choose **Desktop app**, and click **Create**. Click **Download JSON** straight from the dialog that appears: Google may not let you download the secret again later.

Keep that `client_secret_*.json` private. Don't commit it anywhere.

When you sign in, Google shows **"Google hasn't verified this app"**. That's expected, because the app is the one you just created: click **Continue**.

> While the app is in **Testing** mode, Google expires sign-ins after 7 days, so you'll be asked to sign in again about once a week.

### 2. Run it

```bash
git clone https://github.com/arvind-mehra/clipper-for-google-photos.git
cd clipper-for-google-photos
./start.sh
```

It opens `http://127.0.0.1:8765` in your browser (or the next free port). Options: `--port 9000`, `--no-browser`.

### 3. Connect

Drop your `client_secret_*.json` into the window, click **Sign in with Google**, then **Pick Videos**. Google's own picker opens. Choose one or more videos and come back to the tab.

## Using it

| Action | Shortcut |
|---|---|
| Play / pause | **Space** |
| Set start / end at the playhead | **I** / **O** |
| Previous / next frame | **,** / **.** |
| Skip 5 s | **←** / **→** |
| Zoom the timeline in / out | **+** / **−**, pinch or ⌘-scroll on the timeline |
| Zoom to the clip / show the whole video | **Z** / **0** |
| Pan a zoomed timeline | scroll sideways, or drag the bar under it |
| New range on the timeline | **Shift**-drag |
| Mute, fullscreen | **M**, **F** |
| Jump to a typed time | double-click the Start or End field |

Clips download to `clips/` inside the project folder by default. Change the folder in the clip panel.

## Privacy

- The app only listens on `127.0.0.1` and refuses requests from other websites.
- Your OAuth client, sign-in tokens, picker session and download history are stored in `.secrets/` with owner-only permissions. Both `.secrets/` and `clips/` are git-ignored.
- It talks only to Google's OAuth and Photos Picker endpoints and Google's video servers.
- Sign out from **OAuth & Account** to delete your tokens. Delete `.secrets/` to remove everything.

## How it works

1. The [Google Photos Picker API](https://developers.google.com/photos/picker) (`photospicker.mediaitems.readonly`) gives the app access to only the items you select. It also asks for your email address (`openid email`), only to show which account is signed in.
2. The app resolves each video's stream URL, checks that it supports `206 Partial Content`, and proxies range requests to the browser's `<video>` player.
3. Downloads run `ffmpeg -ss <start> -i <url> -t <duration>`, which reads just the container index and the bytes of your segment.
4. Filmstrip frames are single keyframes grabbed the same way, a few at a time, and cached in memory.

## Support

If this is useful to you, you can [buy me a coffee](https://buymeacoffee.com/arvindmehra) ☕

## Contributing

Bug reports, ideas and pull requests are welcome. See [CONTRIBUTING.md](CONTRIBUTING.md).

## License

MIT. See [LICENSE](LICENSE).

Not affiliated with or endorsed by Google. Google Photos is a trademark of Google LLC.
