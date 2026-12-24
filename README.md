# DirtForever — DiRT Rally 2.0 Community Server

A community alternative to the RaceNet/EgoNet backend. Run a small local server that intercepts the game's network calls and connects to [dirtforever.net](https://dirtforever.net) for clubs, leaderboards, and stage results.

---

## Quick Start

### Setup (Windows)

1. Create an account at [dirtforever.net](https://dirtforever.net/register)
2. Log in, go to Dashboard, click **Generate Game Token**
3. Download [DirtForever-windows.zip](https://github.com/winrid/dirtforever/releases/latest) and extract it anywhere
4. Run `DirtForever\DirtForever.exe` from the extracted folder (keep the exe inside that folder, it needs the files next to it). It will set up everything and ask for your token
5. Launch DiRT Rally 2.0 via Steam

To play in future sessions, just run DirtForever.exe before launching the game.

### Setup (Linux, via Steam Proton)

1. Create an account at [dirtforever.net](https://dirtforever.net/register) and generate a Game Token from your Dashboard.
2. Download [DirtForever-linux-x86_64](https://github.com/winrid/dirtforever/releases/latest), `chmod +x` it, and run it.
3. Launch DR2 via Steam (Proton) at least once so the prefix exists, then click **START** in DirtForever. A polkit prompt asks for your password once to grant the binary port-443 access and add the redirect entries to `/etc/hosts`. The TLS cert is then installed into DR2's Proton prefix automatically (uses `protontricks-launch` if available, otherwise the bundled Proton wine).
4. Launch DiRT Rally 2.0 via Steam.

Or run from source: `git clone https://github.com/winrid/dirtforever && cd dirtforever && uv run python dirtforever.py`.

### What Works

- Login
- Official Daily/Weekly/Monthly Events (auto-generated, shown on the in-game Events page)
- Clubs with custom server-defined events — rally and rallycross
- Rallycross club events on all 13 circuits, with any car class (rally cars included)
- Stage time submission and leaderboards (via dirtforever.net)
- Vehicle select, repairs, tuning
- My Team career (Career Rally / Career Rallycross), with progress stored on your dirtforever.net account

### What Doesn't Work Yet

- Career tier promotion/relegation thresholds are approximations until confirmed against RaceNet captures
- Multiplayer / Time Trial ghosts
- In-game currency / store (uses placeholder data)

### DiRT Rally (2015)

The same program also serves the first DiRT Rally, whose RaceNet closed in November 2025. Set it up as above, pick **DiRT Rally (2015)** at the top of the window, press **START** and launch the game. The server runs for one game at a time: press Stop to switch.

On Windows the game only accepts a server certificate issued by a Codemasters root stored inside `drt.exe`. START replaces that root with one made on your PC, so close the game first. The original stays next to it as `drt.exe.dirtforever-original.bak`. To undo this, press **Remove certificate and hosts entries** on the Advanced tab or use Steam's "Verify integrity of game files". When Steam updates or verifies the game, the next START patches it again.

- RaceNet Events: two dailies, two weeklies and a monthly, with credit rewards
- Leaderboards shared through your dirtforever.net account, including the friends list. For that your Steam ID is stored with your account and shown to other players' games, as RaceNet did
- Club championships, shown under Leagues in the game: every club you are in on dirtforever.net is a league. A club's owner or admin makes one with **Create for DiRT Rally (2015)** on the club page and picks the stages, conditions, class and dates. They are separate from the club's DiRT Rally 2.0 championships. Standings use the same points. This needs a game token
- Without a game token, events still work but results last only until you close DirtForever

Not available: delta and wager events, and a page for the RaceNet Events on dirtforever.net.

Support was built from recorded RaceNet traffic. Signing in, the events list, finishing a single-stage event and its leaderboard have been confirmed in the Windows version, without a game token. Club championships, events with several stages, credit rewards and leaderboards shared through dirtforever.net have not been tried in the game yet. If something fails, please open an issue with the zip from "Export last 2 days (sanitized)" on the Advanced tab.

On Linux, the native version should need nothing more, as it was seen not to verify certificates. If you force Proton, START patches `drt.exe` as on Windows. Neither has been tried yet.

### Uninstalling

In versions after v1.9.15, **Remove certificate and hosts entries** on the app's Advanced tab undoes the system changes. By hand:

**Windows:**

```powershell
powershell -ExecutionPolicy Bypass -File scripts\remove_windows_redirect.ps1
```

Remove the certificate in `certlm.msc`, under Trusted Root Certification Authorities: delete every `prod.egonet.codemasters.com` entry. Config is stored at `%APPDATA%\DirtForever\config.json`.

**Linux:**

```sh
sudo sed -i '/# BEGIN DIRTFOREVER/,/# END DIRTFOREVER/d' /etc/hosts
protontricks-launch --appid 690790 certutil -delstore Root prod.egonet.codemasters.com
rm -rf ~/.config/dirtforever
```

---

## For Developers

### Layout

| Path | Purpose |
|---|---|
| `server.py` | Entry point |
| `dr2server/httpd.py` | HTTPS server, request capture, EgoNet RPC dispatch, upstream proxy |
| `dr2server/dispatcher.py` | RPC method handlers |
| `dr2server/dr1.py` | DiRT Rally (2015) method handlers, picked by the `/RP11/` request path |
| `dr2server/dr1_events.py` | DiRT Rally (2015) event calendar and ranking rules, shared with `web/` |
| `dr2server/dr1_leagues.py` | DiRT Rally (2015) club championships: stages, conditions, classes and points, shared with `web/` |
| `dr2server/dr1_patch.py` | Replaces the root certificate inside DiRT Rally (2015)'s `drt.exe` |
| `dr2server/egonet.py` | Binary stream codec (EgoNet wire format) |
| `dr2server/models.py` | Typed data structures for correct binary encoding |
| `dr2server/game_data.py` | IntEnum IDs for locations, tracks, vehicles |
| `dr2server/api_client.py` | REST client for dirtforever.net API |
| `dr2server/account_store.py` | Local account storage (fallback) |
| `web/` | Flask web frontend (dirtforever.net) |
| `scripts/` | Setup scripts (cert, hosts, installer) |
| `data/upstream_templates/` | Captured upstream binary responses used as templates |

### Architecture

```
Game Client  --EgoNet/HTTPS-->  Local Server (dr2server)  --REST-->  dirtforever.net
                                     |
                               reads config from
                          %APPDATA%\DirtForever\config.json
```

The Windows hosts file redirects `prod.egonet.codemasters.com` to `127.0.0.1`. A trusted self-signed cert makes TLS pass. The local server decodes EgoNet binary, calls dirtforever.net for persistent data, and encodes responses back.

### EgoNet Protocol

Custom binary format in `egonet.py`. **Types must match exactly** — the game crashes (not errors) if `si32` is sent where `ui32` is expected. Use the wrapper types (`UInt32`, `UInt8`, `Int64`, `Timestamp`) from `egonet.py` and the model classes in `models.py`.

All responses require `Content-Type: text/html` and `X-EgoNet-Catalogue-Version: 1.18.0`.

### Auth

Game tokens (`df_` + 32 hex chars) are generated on the dirtforever.net dashboard. The local server sends them as `Authorization: Bearer df_xxx` headers. The web API validates tokens and maps them to user accounts.

### Upstream Proxy Mode

Forward EgoNet calls to the real Codemasters servers for reverse engineering:

```
python server.py --ssl-cert ... --ssl-key ... --upstream-ip 159.153.126.42 --proxy-all
```

Per-method: `--proxy-method RaceNetCareerLadder.GetRallyChampionship`

The GUI does the same from its Advanced tab: "RaceNet capture session" applies to the next Start, records every call under `captures/racenet-<timestamp>/`, and "Export sanitized zip" packs the session with the Steam ticket, session ids and login bodies removed so it can be attached to a bug report.

### Adding RPC Handlers

1. Add handler in `dispatcher.py`, register in the handler map
2. Use `models.py` types for correct encoding (`UInt32`, `Int64`, etc.)
3. Field names must match the game's expectations exactly
