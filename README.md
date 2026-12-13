# homeWatch

Personal home-security monitor: Intel RealSense D435i + microphone on a Windows PC,
with alerts sent to a personal Android app.

Status: early development. Server tested with the D435i on a PC (camera switching included); not yet tested on a real phone.

- Source: https://github.com/sfeelBot/homeWatch
- Signed APK downloads (releases): https://github.com/sfeelBot/homeWatch/releases

## Layout

- `homewatch/` — Python monitor and server
- `android/` — Kotlin/Compose app
- `tools/fake_server.py` — local synthetic server for Android development

## Android app

Install the signed APK from the [GitHub releases page](https://github.com/sfeelBot/homeWatch/releases), or build the debug APK with JDK 17 and install it on a connected phone or emulator:

```powershell
$env:JAVA_HOME='E:\gradle-home\jdks\eclipse_adoptium-17-amd64-windows.2'
android\gradlew.bat -p android assembleDebug
adb install -r android\app\build\outputs\apk\debug\app-debug.apk
```

On the PC admin page, copy the phone API URL and access token. In the app, enter the
Tailscale URL (`http://100.x.y.z:8790`) and token. Debug builds also accept
`http://10.0.2.2:8790` for the Android emulator. The app rejects other hosts and sends
the token only in the `Authorization` header.

The **실시간 알림** switch starts a foreground WebSocket service. Android 13 and later
must grant notification permission. This service runs after the app task is swiped away,
but does not start on boot. For push while this app or its service is not running, install
the official ntfy Android app and subscribe to the private topic configured on the PC.

For a local emulator demo, choose a temporary token and start the synthetic server:

```powershell
$env:HOMEWATCH_TOKEN='<temporary-test-token>'
.venv\Scripts\python tools\fake_server.py --port 18790 --trace-arm
```

Pair the emulator with `http://10.0.2.2:18790` and the same temporary token. The tool binds
only to `127.0.0.1`, stores generated events in a temporary directory, and removes them on
exit.

### Switch cameras from the phone (v1.2)

Update the PC server and Android app, then open **Camera** on the Home screen.
Select **Auto**, **RealSense**, or a webcam index. Auto tries RealSense first and
falls back to the configured webcam if RealSense cannot produce a frame. The PC
saves a successful selection and uses it again at startup. Width, height, native FPS
and detection FPS still come from the PC's running settings.

Person and voice detection pause during the change. Arm state and any active lease
continue to run, including lease expiry. A failed change normally restores the
previous camera. If a driver hangs, video stops and the driver may need a server
restart. Webcam detection is less reliable than depth detection. On USB 2.1, use
the RealSense 640 × 480 at 6 FPS depth-and-color profile and restart the PC server
after saving those settings.

Closing a RealSense on USB 2 can take about 5 seconds. A camera switch allows
up to 20 seconds for a retiring camera to close. Each open and first-frame probe
attempt has a 5-second deadline.

The synthetic server supports the same camera routes. Use
`--camera-outcome success|failure|busy` and `--camera-delay SECONDS` to exercise the card.
With the default delayed success, a second request during the first switch also
exercises the busy response.

#### Camera API

Both routes use the phone API's Bearer authentication.

| Endpoint | Behavior |
| --- | --- |
| `GET /api/camera` | Returns `choice`, `kind`, `instance_id`, and `options`. Each option has `choice` and `available`. RealSense availability means a device is present. Webcam shortcuts are untested, with `available: null`. The current choice is included even when its index is outside the shortcuts. |
| `POST /api/camera` | Accepts `choice` (`auto`, `realsense`, or `webcam:0` through `webcam:64`) and a client-generated `request_id` (8–64 ASCII letters, digits, underscores, or hyphens). Returns status with HTTP 202 when the switch starts or HTTP 200 for a recorded terminal result or a healthy, already-saved selection. |
| `GET /api/status` | Adds `camera_choice`, `learning`, and `camera_switch` with `request_id`, `state` (`idle`, `switching`, `done`, or `failed`), `target`, and `error`. Match the request and server instance IDs when checking a lost response. |

HTTP 409 reports `busy` for another switch or `request_mismatch` when a retained ID
is sent with another choice. HTTP 422 reports `invalid_request`. HTTP 429 reports
`cooldown` with `retry_after_s` and a `Retry-After` header. Hardware switches start
at least five seconds apart. The server retains the active and latest terminal
IDs. A terminal failure reports `open_failed`, `no_frame`, `save_failed`, or `timeout`.

### Auto arm by location (v1.1)

On Home, use **Set home here** while at home, choose a radius (100-1,000 m,
default 150 m), and turn on **Auto arm by location**. Grant precise location.
Android 8-9 need only the foreground grant. On Android 10 choose **Allow all
the time** in the permission dialog. On Android 11 and later, open the app's
location permission in Settings and choose **Allow all the time**. Turning Auto
off, clearing home, or losing a required location grant cancels automatic checks.

Two fresh fixes on the same side of the boundary confirm an arrival or departure.
A confirmed departure arms monitoring. An arrival after a confirmed departure
disarms it for one hour on the PC. The phone tries to renew that lease while
you're still home. The PC re-arms when the lease expires. A PC restart restores
the saved armed setting. A manual change cancels the lease, and a manual change
from the phone pauses automation until the next confirmed transition. Update the
PC server before using automation.

Background checks usually run about every 15 minutes and can be delayed by Doze,
battery restrictions, unavailable location, or an offline PC. The app shows
pending and confirmed actions separately. Checks can resume after reboot and the
first unlock. After a force-stop, open the app once to resume checks. Automatic
arming works independently of the alert WebSocket service.

The home location stays on the phone and is encrypted with an Android Keystore
key dedicated to the feature. The phone sends arm and lease commands without
coordinates.

## Privacy

Config, captures and secrets live in `data/` and `.env`, both gitignored. Never commit them.

## Windows autostart

Run these commands from the repo after creating the project `.venv`.

```powershell
powershell.exe -NoProfile -ExecutionPolicy RemoteSigned -File .\tools\autostart.ps1 -Install
powershell.exe -NoProfile -ExecutionPolicy RemoteSigned -File .\tools\autostart.ps1 -Status
```

The task starts homeWatch at your next Windows sign-in using your account. Installation
restricts `data/` and its contents to your account and SYSTEM. The background process
writes rotating logs to `data/homewatch.log`. Open the local settings page at
`http://127.0.0.1:8791` for the first-run pairing token. Use `-Uninstall` to remove
the registration and keep your data.

For a manual launch with logging, run `.venv\Scripts\python.exe -m homewatch --data-dir data --log-file data\homewatch.log`.

## Detection rate

`camera.detection_fps` caps video detection in software and defaults to 6 fps.
`camera.fps` requests the camera's native rate. Set it to 6 for a RealSense profile
that supports 6 fps. Capture dimensions and rates take effect on restart.

Each camera owner queues up to 12 sampled frames.
The monitor processes them oldest first and checks audio between frames. If the
queue fills, each new frame drops the oldest queued frame. Shutdown discards
queued frames.

The monitor converts the existing frame counts and depth learning rate from their
30 fps reference to the configured detection rate. At the default cap, warmup
uses six frames and the default person threshold requires two hits. RGB motion
uses a frame up to 320 pixels wide. Live view and snapshots use the original
resolution from the sampled frames. A person alert's snapshot shows the frame
that triggered it.

## Network safety

- The API binds to `127.0.0.1` by default. For phone access set `server.api_host` in
  `data/config.json` to the PC's Tailscale IP (find it with `tailscale ip -4`), then
  restart homeWatch. If Tailscale comes up late at sign-in, homeWatch keeps monitoring
  and serving the local settings page while it retries the phone API bind.
- Never port-forward the API or admin ports on your router.
- The access token is in `data/token` (gitignored). Treat it like a password.
- The admin page assumes a single-user PC. Any local process can read the admin CSRF token
  from the admin page; websites are blocked by Host, Origin, Fetch Metadata, and token checks.
