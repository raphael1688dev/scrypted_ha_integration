# Scrypted HA(Mod)

A modified fork of [koush/ha_scrypted](https://github.com/koush/ha_scrypted),
the Scrypted custom component for Home Assistant. It adds support for managing
Scrypted from your Home Assistant Dashboard, and creation of Scrypted NVR
cards. Unlike the original, it also brings live WebRTC video to dashboards
without a Scrypted NVR subscription, through a bundled camera card (see
[Live video](#live-video-the-bundled-camera-card)).

![Scrypted Dashboard](https://github.com/koush/ha_scrypted/assets/73924/b76b239a-a61a-451a-84aa-1d3621594a68)

Requires Home Assistant 2026.11 or newer.

## Installation

<!-- ha-marketplace:exclude-start -->
Install it from this repository. The Scrypted documentation's Home Assistant
page installs the original integration instead, so use these steps for
installing and that page only for the Scrypted side (NVR cards).

In the **Marketplace**, choose **Add from a GitHub link**, enter
`https://github.com/raphael1688dev/scrypted_ha_integration` with type
**Integration**, then download it.
<!-- ha-marketplace:exclude-end -->

Once it is downloaded:

1. Restart Home Assistant.
2. **Settings** > **Devices & services** > **Add integration** >
   **Scrypted HA(Mod)**, and enter the Scrypted host, username and password
   (see [Setup and settings](#setup-and-settings)).

### Switching from koush/ha_scrypted

Both integrations use the domain `scrypted`, so only one can be installed.
Remove the koush/ha_scrypted repository from the Marketplace, download this
one and restart Home Assistant. Keep the existing Scrypted entry: it
carries over with its entities and dashboards, and the update moves its
settings to the current layout on the first start.

To check which one is running, open **Settings** > **Devices & services**:
this integration is listed as **Scrypted HA(Mod)**, the original as
**Scrypted**.

## Device entities

When *Create entities for Scrypted devices* is enabled (default), the
integration connects to the Scrypted server over its engine.io RPC API and
creates entities for discovered devices. By default only **Camera** and
**Doorbell** device types are mirrored; pick additional Scrypted device types
in the integration options. Smart Motion and Smart Occupancy Sensors created
by Scrypted's object detection plugin are always mirrored. They trigger only
on the object classes you choose (e.g. people, not swaying trees), which makes
them a good fit for automations. Other `Sensor` devices are left out by default
because they are often bridged from integrations Home Assistant already has
(Ring, UniFi Protect, MQTT).

To combine broad device types with specific sources, exclude plugins in the
options: devices from an excluded plugin never get entities, whatever their
type. For example, select **Sensor** but exclude the Ring plugin if Home
Assistant's Ring integration already covers those sensors. Excluding the
object detection plugin also hides its smart sensors.

A new device gets its entities as soon as it appears in Scrypted, and so does
what you add to one later, such as object detection on a camera. The entities
of a device deleted in Scrypted become unavailable.

When the integration reloads, it removes the devices that no longer produce
entities, along with those entities: devices deleted in Scrypted and devices
the options now hide (an unselected device type, an excluded plugin, or every
device once *Create entities* is off). A device whose plugin is restarting or
whose camera is offline stays, since Scrypted still reports it. Nothing is
removed while Scrypted is unreachable.

- **Camera** — snapshots for `VideoCamera` devices. For live video use the
  bundled camera card (below) or the Scrypted NVR cards.
- **Binary sensor** — motion, doorbell button, sound, occupancy, flood, entry,
  power, connectivity, tamper, charging, sleeping.
- **Detected binary sensors** — one per object class a camera's detector
  reports (*Person detected*, *Car detected*, …). Each turns on when the class
  is detected and off after 60 seconds without another detection, like
  Scrypted's Smart Motion Sensor but with no setup. They are created disabled,
  since a detection model can report dozens of classes: enable the ones you
  want from the camera's device page.
- **Event** — object detection (`person`, `car`, … from the detector's
  reported classes) and doorbell presses, usable as automation triggers.
- **Sensor** — temperature, humidity, battery, illuminance, UV, CO2,
  PM2.5/PM10, VOC, NOx, air quality.
- **Button** — *Restart* for devices that support rebooting, such as most
  cameras. Created disabled; enable it from the device page.
- **Media player** — intercom-capable devices (doorbells, two-way cameras)
  become speaker entities: point `media_player.play_media`, TTS, or announce
  at them to talk through the camera speaker.
- **Switch, lock, cover, light, fan, vacuum, climate** — controllable
  Scrypted devices of those types, once their device type is enabled in the
  options.
- **Notification switches** — enable the **Notifier** device type to get a
  switch per Scrypted NVR app (one per user per phone or Mac) that mutes its
  push notifications. Off by default: anyone with Home Assistant access could
  then mute any household member's notifications.

Detection clips, from Scrypted NVR and from other plugins that keep them, are
also available in the Home Assistant media browser (camera → day → clip). They
play as MP4 files; a clip Scrypted has no such file of plays through HA's
stream component.

State updates are pushed; no polling. Entities reconnect automatically if the
server restarts.

## Live video: the bundled camera card

The integration includes
[scrypted-camera-card](https://github.com/raphael1688dev/scrypted-camera-card),
a dashboard card that plays a Scrypted camera over WebRTC, with talkback and
fullscreen. It needs no Scrypted NVR subscription and no separate install: the
card is loaded on every dashboard as soon as the integration is set up.

The bundled card is version 0.6.1.

The card is a fork of
[digaus/scrypted-camera-card](https://github.com/digaus/scrypted-camera-card)
by Dirk Gausmann, who wrote most of it; the fork adds fullscreen, the `fit`
option and stopping the stream when the card leaves the screen.

```yaml
type: custom:scrypted-camera-card
device: Front Door  # Scrypted device name or id
```

The Scrypted device id is also shown as the `device_id` attribute of each
camera entity. See the card's README for every option.

Talkback needs Home Assistant opened over HTTPS (or from `localhost`): on a
plain `http://` address the browser gives the page no access to the
microphone, so the microphone button fails. The same applies to the
companion app when its address is plain HTTP.

The card remains a separate project and can still be installed on its own.
If it is registered as a dashboard resource (a Marketplace install, or a build
you are developing under `/local/`), that copy is used and the bundled one is
not loaded, so the two never run together. To switch to the bundled card,
delete the resource under **Settings > Dashboards > Resources**, uninstall the
card from the Marketplace, then reload the integration and the browser page.

The bundled file is the unmodified release build of the card, which is MIT
licensed (`custom_components/scrypted/frontend/LICENSE.scrypted-camera-card`).
A scheduled workflow (`.github/workflows/update-card.yaml`) opens a pull
request here whenever the card repository publishes a new full release; it
runs `python scripts/update_card.py vX.Y.Z`, which can also be run by hand.
A new card reaches users with the next integration release, after a Home
Assistant restart.

## Setup and settings

Setup asks for the Scrypted host (`192.168.1.124`, or `192.168.1.124:10443`
for another port), username and password. Everything else is under
**Configure**: the sidebar panel's title and icon, the Scrypted NVR options
and which devices get entities. Entries created before 1.0.2 move their panel
title and icon there automatically.

- Each Scrypted server can be added once. Servers are recognised by host, so
  `192.168.1.124` and `192.168.1.124:10443` count as the same one.
- When the stored credentials stop working, Home Assistant asks for a new
  username and password. That form keeps the host.
- *Automatically register Scrypted NVR Lovelace resources* adds the NVR card
  files to your dashboard resources; turning it off or removing the integration
  removes them. One that 1.0.11 or earlier added stays when you turn it off, as
  nothing tells it from one you added yourself: delete it under **Settings >
  Dashboards > Resources**.
- **Reconfigure** changes the host or the account. Leave the password empty to
  keep the current one. Scrypted has no server ID the integration could check,
  so it cannot tell whether a new address is the same server: only change it
  when the server moved.

## Security

The integration logs in to Scrypted as the account you configure, and every
part of it acts as that account. The sidebar panel, the camera card, the NVR
cards and the media browser reach Scrypted through Home Assistant at
`/api/scrypted/<entry id>/…`. The Scrypted token never leaves Home Assistant:
the proxy adds it to the requests it forwards, and strips it from Scrypted's
login replies.

- The proxy needs a Home Assistant login. Pages the browser loads itself (the
  panel, the cards, media thumbnails) can't send Home Assistant's bearer
  token, so the integration's scripts first ask Home Assistant for a
  short-lived session cookie (HttpOnly, 15 minutes, renewed while the page is
  open). Restarting Home Assistant ends every session; open pages get a new
  one as soon as their connection to Home Assistant is back. Media URLs are
  signed by Home Assistant instead.
- Every Home Assistant user, administrator or not, can open the sidebar panel
  and so act as the configured Scrypted account. The panel stays open to all
  users because the camera card finds Scrypted through it, including on
  non-administrator accounts such as wall tablets.

Treat every Home Assistant account as having the configured Scrypted
account's access. If that is too much, set the integration up with a Scrypted
user that only has the permissions you want Home Assistant to have.

### Upgrading from 1.0.6 or earlier

Up to 1.0.6 the token was the proxy's key, needed no Home Assistant login, and
also showed up in a **Token** sensor, the panel address, the NVR card resource
URLs and media URLs. The update removes the sensor and purges its recorded
history, and moves NVR card resources to `/api/scrypted/<entry id>/nvr-cards.js`.
Copies of the old token may still sit in backups, logs and browser history, so:

- **Change the Scrypted password** of the account the integration uses, then
  enter the new one when Home Assistant asks. That issues a new token and
  invalidates the old one.
- Bookmarks of the panel stop working: its address is now
  `/scrypted_<entry id>`.
- If your dashboard resources are managed in YAML, the log names the URL to
  replace the two old `web-components` entries with.
- **Hard-refresh** every Home Assistant page afterwards (Cmd+Shift+R on Mac,
  Ctrl+Shift+R on Windows and Linux), and in the companion apps reset the
  frontend cache (**Settings** > **Companion app** > **Debugging** >
  **Reset frontend cache**) or close and reopen the app, wall tablets
  included. A plain reload can keep running the old camera card from the
  browser cache. That card doesn't open the proxy session, so every request
  it makes gets **401** until the new card loads.

## Development

### Using Dev Container (Recommended)

The easiest way to develop is using the included dev container:

1. Install [VS Code](https://code.visualstudio.com/) and the
   [Dev Containers extension](https://marketplace.visualstudio.com/items?itemName=ms-vscode-remote.remote-containers)
2. Open this repository in VS Code
3. Click "Reopen in Container" when prompted (or run the command manually)
4. Wait for the container to build and dependencies to install
5. Home Assistant will start automatically at <http://localhost:8123>

The dev container automatically:

- Installs all dependencies
- Sets up pre-commit hooks
- Creates a `config/` directory (git-ignored) for Home Assistant and symlinks
  `custom_components` into it
- Configures debug logging for the integration
- Starts debugpy on port 5678 (attach with the provided VS Code launch config).
  To make Home Assistant wait for the debugger on startup, copy
  `.devcontainer/.env.example` to `.devcontainer/.env` and set
  `ENV_DEBUGPY_WAIT=true`.

### Local Development

To set up a local development environment:

```bash
# Create and activate virtual environment
python3.14 -m venv venv
source venv/bin/activate

# Install dependencies
pip install -r requirements_dev.txt

# Install pre-commit hooks
pre-commit install

# Run tests
pytest

# Run linting and formatting checks
ruff check .
ruff format --check .
```
