# ma-eq-bars

A [Music Assistant](https://music-assistant.io) community provider that streams real-time
spectrum band levels from any playing player to the web interface, rendered as classic
bouncing equalizer bars.

The plugin reads the PCM Music Assistant is already decoding for playback, passively, so it
works with any player whatever protocol it renders over. It exposes a WebSocket endpoint on the
MA webserver (`/ma_eq_bars?player=<player_id>`) that sends JSON frames:

- `{"type":"stream/start","payload":{"bands":N,"min_freq":Hz,"max_freq":Hz,"bar_color":"#rrggbb","bar_color_peak":"#rrggbb"}}` on connect
- `{"type":"bands","payload":{"ts_us":int,"levels":[0..1 x N]}}` per FFT window
- `{"type":"stream/clear"}` on track change or seek, `{"type":"stream/end"}` on stop

A viewer authenticates like the MilkDrop visualizer relay: ingress requests via Home Assistant
headers, other connections with an `{"type": "auth", "token": ...}` first message.

Like the built-in MilkDrop visualizer, the plugin is rendered by the Music Assistant frontend
behind the album art of the now-playing views — it deliberately ships no provider page, because
those always open in a tab of their own. Custom frontends can draw their own viewer from the
raw relay.

Known limitation: live sources with no seekable duration (internet radio) fill a rolling
buffer that hands each chunk to exactly one reader, so no band frames are produced for them —
the same gap the built-in MilkDrop tap has.

## Install

An administrator of a Music Assistant server enables the community catalog under
Settings → Marketplace and installs **EQ Bars Visualizer** from it. To submit this provider to
the [community catalog](https://github.com/music-assistant/community-catalog), publish a GitHub
release; CI runs the catalog checks on every push and pull request.

## Develop

You need Docker and VS Code with the Dev Containers extension, or `uv` plus ffmpeg 8+ on
macOS/Linux:

```sh
uv sync
uv run pytest   # checks the manifest, texts, icon and boots a real server with the provider
```

## Settings

- **Number of bars** — how many frequency bands to show, spaced logarithmically (8–64).
- **Lowest / highest frequency** — the frequency range of the leftmost/rightmost bar.
- **Smoothing** — how much each bar keeps of its previous level (0–0.95).
- **Bar color** — hex color of the equalizer bars (e.g. `#3388ff`).
- **Peak color** — hex color of the bar peaks for a gradient top (e.g. `#88ccff`).
