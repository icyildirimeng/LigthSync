# Light Sync

A small Windows tray app that keeps your **monitor brightness**, a **bias light** behind the screen, a **room light** and the **screen colour** in step to reduce eye strain. It follows a time-of-day schedule: bright and cool by day, dim and warm in the evening, red at night.

- **Monitors:** brightness and contrast over DDC/CI. It goes **"below 0%"** by lowering contrast once the backlight is at 0, for monitors whose whites are still too bright at their lowest setting.
- **Bias light:** a [WiZ](https://www.wizconnected.com/) bulb (Philips WiZ, colour models) behind the monitor.
- **Room light:** a TP-Link **Tapo** colour bulb (tested with the L530E), through [python-kasa](https://github.com/python-kasa/python-kasa).
- **Screen tint:** warms every screen like f.lux does.
- **Red light:** both bulbs go pure red at night.
- **Movie mode:** the bulbs follow the colours on screen, and the **monitors beside the movie screen glow** with the colours at its edges, like Ambilight.

Everything runs locally on your network. There's no cloud, account or telemetry, except the Tapo login, which the bulb itself requires (see [Privacy and security](#privacy-and-security)).

Every device is optional: without a WiZ bulb, a Tapo bulb or DDC/CI monitors, the rest still works.

## Install

Needs **Windows 10 or 11** and **Python 3.11+** from [python.org](https://www.python.org/downloads/).

```powershell
git clone https://github.com/icyildirimeng/LigthSync.git
cd LigthSync
python -m pip install --target lib -r requirements.txt
```

The libraries go into a `lib` folder next to the script, so the app finds them however it's started, including from the Startup folder.

Then double-click `light_sync.pyw`. On first run it:

- finds your DDC/CI monitors, your WiZ bulb and your Tapo bulb on the local network;
- adds itself to Windows startup (untick **Start with Windows** to remove it).

## Set up your devices

1. **Monitors:** turn **DDC/CI on** in each monitor's on-screen menu. Then tick the monitors to sync in the app. They're remembered by model name (some show as "Generic PnP Monitor").
2. **WiZ bulb:** in the WiZ app, open Settings (top right on the home screen) → your home → Security.
   - Turn **Local communication on**.
   - Turn **Only verified controls off**. Otherwise the bulb answers every command with "Invalid params".
3. **Tapo bulb:**
   - In the Tapo app: Me → Third-Party Services → turn **Third-Party Compatibility on**. Without it, newer firmware uses a security mode (TPAP) that third-party apps can't use yet.
   - In Light Sync: click **Tapo login** and enter your Tapo account (see [Privacy and security](#privacy-and-security)).
4. **f.lux:** uninstall it. Light Sync's screen tint replaces it, and the two would fight over the screen colour.

If a bulb isn't found automatically, put its IP address in `light_sync_config.json` (`bulb_ip` for WiZ, `tapo_ip` for Tapo) while the app is closed. Your router's device list shows the IP.

## Using it

- It lives in the **system tray**: an amber ring, red while the red light is on.
  - Closing the window sends it to the tray, and syncing keeps going.
  - Double-click the icon to open the window. Right-click for **Follow schedule**, **Red light**, **Movie mode**, **Movie mode drives** and **Quit**.
  - Starting it again while it's running just shows the window.
- **Level** (0–100) drives the synced monitors and both lights together.
  - 30–100: monitor backlight 0–100%.
  - 0–30 ("below 0%"): backlight stays at 0% and contrast drops from the monitor's normal value to 20, so whites get darker than the monitor's own minimum.
- **Colour (K):** colour temperature of the screens and both lights, 1200–6500 K. WiZ bulbs bottom out at 2200 K and Tapo at 2500 K.
- **Tint screens:** tints every screen to that colour by adjusting each display's colour (gamma) curve, the same method f.lux uses.
  - A monitor's own calibration curve is kept underneath the tint.
  - Each screen's original curve is saved in `screen_curves.json`, so it can be restored even if the app is killed.
  - **Quit** gives the screens their normal colours back.
- **Red light:** both bulbs go pure red, with brightness still following the level, and the screens tint to 1200 K (`red_screen_k`). The schedule can turn it on and off.
- **Bias light offset / Room light offset:** make each bulb brighter or dimmer than the screen. The room light is set to level + offset, and at 0% or below it switches off.
- **Follow monitor buttons:** brightness changes made with the monitor's own buttons carry over to the lights. The first ticked monitor is the one watched.
- Moving a slider, pressing a preset or ticking Red light pauses the schedule until its next time. **Resume** picks it up straight away.

### Movie mode

Pick the screen movies play on in the dropdown next to **Movie mode on** (the biggest screen by default). Under **Movie mode drives**, tick what follows the picture:

- **Bias light:** takes the picture's **dominant colour**, from the **top of the picture**, since that's where a bulb behind the screen lights the wall.
  - Vivid pixels are grouped by hue and the biggest group wins. Averaging would turn a colourful picture grey.
  - Letterbox bars are skipped.
  - `bias_area` sets how much of the top counts.
- **Room light:** takes the dominant colour of the whole picture, updated about every 1.5 s (Tapo bulbs are slower).
- **Side screens:** the monitors left and right of the movie screen become giant bias lights.
  - Each fills with the colours along the nearest edge of the movie, fading to black away from it.
  - The **Side screen glow** slider sets how bright the glow is.
  - Fast-moving lights are blurred and smoothed so they don't show as racing lines (`side_smooth`).
  - **Click a glowing screen or press Esc** to get the screens back.

Anything unticked keeps its normal level, colour and schedule. The lights dim in dark scenes and go plain white when the picture has hardly any colour.

The movie screen is sampled 5 times a second at 48×27 pixels, with the Windows **Desktop Duplication** API: the graphics card shrinks each frame and only the small picture is copied back. A sample takes under 1 ms (about 20 ms with the older GDI method on a 1440p screen), and only while movie mode is on. Each sampled pixel is the average of a block of the screen, so small bright details don't make the colours jump. If Desktop Duplication isn't available, Light Sync falls back to GDI by itself, and `"movie_capture": "gdi"` forces it. Changing your screen arrangement or main display is picked up within a few seconds.

### Game mode

With **Game mode** ticked (the default), Light Sync stays out of the way while a fullscreen game is in front:

- **The monitors are left alone.** DDC/CI talks to the monitor over its video cable, and on some monitors and graphics cards that causes a short hitch. So there's no polling for the monitor's buttons, and level changes (a schedule fade, say) wait until you leave the game. The bulbs and the screen tint still follow straight away.
- **Nothing gets re-checked behind the game.** Light Sync doesn't re-check the screen arrangement, because a game switching resolution isn't a new arrangement. It also doesn't re-write the tint, since some games set their own gamma.
- **Also pause movie mode in games** (ticked by default) stops the screen capture and the side screen glow too, and the bulbs go back to their normal settings. Untick it to keep the lights following the game's picture.

A game counts as "in front" when it fills its whole screen without a title bar (borderless or exclusive fullscreen). Browsers, video players, slideshows and the Windows lock screen don't count, so movie mode keeps working for fullscreen video. To exclude another app, add its file name to `not_games` in the settings file. The window shows which game paused things, and everything catches up within a couple of seconds of leaving it.

**Limitation:** DRM-protected video in a browser (Netflix, Disney+ and others in Edge or Chrome) shows up black to every screen capture method, so the lights can't follow it. Local video files and YouTube work. The log notes when protected video is being blacked out.

## Schedule

With **Follow schedule** on, Level and Colour follow a time table. Each time is reached with a slow fade over the 90 minutes before it, and values hold steady in between. Edit the rows in the window and click **Save schedule**.

The default schedule:

| Time | Level | Colour |
|---|---|---|
| 07:00 | 30 (monitor 0%) | 5000 K |
| 12:00 | 40 | 6500 K |
| 18:00 | 30 | 4500 K |
| 21:00 | 20 (below 0%) | 3200 K |
| 22:00 | 15 | red |
| 23:00 | 10 | red |

The colour column takes a temperature (1200–6500) or `red`. Red stays on until the next row that isn't red.

## Settings file

Settings are saved in `light_sync_config.json` next to the script. It's created on first run and is git-ignored. Edit it while the app is closed. Useful keys:

| Key | Default | Meaning |
|---|---|---|
| `bulb_ip` / `tapo_ip` | found automatically | Set these if a bulb isn't found. |
| `min_contrast` | 20 | Contrast at level 0. Lower makes whites darker but can wash out the picture. |
| `sub_zone` | 30 | How much of the Level slider is the "below 0%" range. |
| `monitors.*.base_contrast` | read on first run | Each monitor's normal contrast. |
| `light_min` / `light_max` | 10 / 100 | WiZ brightness at level 0 / 100. |
| `red_screen_k` | 1200 | Screen tint while the red light is on. |
| `movie_monitor` | biggest screen | The screen movie mode samples. |
| `movie_hz` | 5 | Movie mode samples per second. |
| `movie_capture` | `auto` | `auto`: Desktop Duplication, falling back to GDI. `gdi`: always GDI. |
| `bias_area` | 0.4 | Top part of the picture the bias light follows (1.0 = whole picture). |
| `side_strength` | 0.7 | Side screen glow brightness (also the slider). |
| `side_smooth` | 0.5 | Side screen softness: 0 = sharp and quick, 1 = very soft and slow. |
| `game_mode` / `game_pauses_movie` | true / true | Game mode, and whether it pauses movie mode too (also the tick boxes). |
| `not_games` | `[]` | More fullscreen apps that aren't games, by file name, e.g. `["myplayer.exe"]`. |

Status and errors go to `light_sync.log` (the last ~200 lines).

## Troubleshooting

- **"Monitor: no DDC/CI response":** turn DDC/CI on in the monitor's menu. Some laptops' built-in screens and some docks don't support it.
- **WiZ "refuses commands":** turn off **Only verified controls** in the WiZ app (see setup).
- **Tapo "needs Third-Party Compatibility":** turn it on in the Tapo app (see setup).
- **The tint stops getting warmer below about 3000 K:** Windows limits gamma ramps by default. f.lux lifts this limit when installed. To lift it yourself, run this in an administrator PowerShell, then sign out and back in:

  ```powershell
  New-ItemProperty -Path "HKLM:\SOFTWARE\Microsoft\Windows NT\CurrentVersion\ICM" -Name GdiICMGammaRange -Value 256 -PropertyType DWord -Force
  ```

## Privacy and security

- **Local only:** the app talks only to devices on your own network.
  - WiZ: UDP port 38899.
  - Tapo: the bulb's local API.
  - Monitors: DDC/CI.
  - Bulbs are found by a broadcast on the local network.
  - Nothing is sent to the internet.
- **Tapo login:** Tapo bulbs check your Tapo account details locally, so the app needs them.
  - They're stored in **Windows Credential Manager** (entry `LightSync/Tapo`), protected by your Windows login. They're never written to the settings file or the log.
  - To remove them: Control Panel → Credential Manager → Windows Credentials.
- **Your setup stays private:** `light_sync_config.json` (bulb IP and MAC addresses), `light_sync.log`, `screen_curves.json` and the `lib` folder are in `.gitignore`.
- **Startup:** it starts with Windows through a normal shortcut in your Startup folder. It doesn't need administrator rights.

## Licence

[MIT](LICENSE). Use it, change it and share it.
