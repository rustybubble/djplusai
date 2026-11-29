# djplusai: let AI agents DJ with Mixxx

Tell an AI what you want to hear, and it drives [Mixxx](https://mixxx.org), the open-source DJ
app:

> "Pull up Drake and Future's *Life Is Good*. When Drake says *rollie*, loop that part, then
> transition into *Rolex* by Ayo & Teo."
>
> "Turn it up a bit." · "Mix into some deep house over 16 bars." · "Kill the bass on deck 2."
> · "Echo out and drop the next track."

djplusai works with **stock Mixxx**, with no fork or special build. It has three parts:

- a **Mixxx controller mapping** (JavaScript) that executes commands and streams deck state
  back, sent as JSON over MIDI SysEx on a virtual port;
- a **DJ engine** (Python) with library search, time-synced lyrics, beat-grid math, transitions
  and a real-time scheduler for "when X happens, do Y";
- two front ends that share one tool set: an **MCP server** for Claude Desktop, Claude Code,
  Cursor and other MCP clients, and a **Claude-powered terminal chat**.

It is genre-agnostic. Transitions and track suggestions use tempo (including half and double
time), Camelot key compatibility and genre, so they work for house, techno, DnB, hip-hop, pop,
reggaeton and more.

Before building this I surveyed existing projects. See [docs/prior-art.md](docs/prior-art.md)
for the comparison and for what stock Mixxx does and does not allow.

## How it works

```
 you ──► Claude (MCP client or `djplusai chat`)
              │ tool calls: load_track, loop, transition, run_mix_plan, ...
              ▼
        djplusai (Python) ── library search (mixxxdb.sqlite, read-only)
              │            ── lyrics (.lrc sidecars / LRCLIB / optional Whisper)
              │            ── scheduler (waits on lyrics, beats, loops, time left)
              │ JSON in SysEx frames over a virtual MIDI port
              ▼
        DJPlusAI.js mapping inside Mixxx ── engine.setValue / ramps / loops
              │ deck state pushed back 20x per second
              ▼
            Mixxx audio engine
```

**Lyric-cued loops are sample-accurate.** djplusai finds when the word is sung and snaps that
time to the track's beat grid. It then *arms* a loop at exact sample positions ahead of the
playhead, and Mixxx engages it when the playhead arrives. Nothing depends on MIDI latency or on
how fast the AI reacts.

**"Then do X" is a background mix plan.** The agent sends a list of steps (tool calls, and waits
such as "until the loop engages" or "for 8 beats"). djplusai runs the steps in real time while
you keep talking.

## Transition recommendations and live wordplay

djplusai can suggest *how* to get from one song to the next, based on the songs themselves. It
looks at the lyrics, tempo, key, energy and, optionally, the audio structure. The ideas it can
suggest:

- Wordplay:
  - **title drops**: the playing song sings the next song's title;
  - **handoffs**: both songs sing the same phrase;
  - **name drops**: the lyrics mention the next artist.
- **Remix flips**.
- **Vocal rides**, a live mashup over the next song's intro.
- **Harmonic blends** in the vocal-free outro.
- Camelot **energy boosts**.
- **Double drops**.
- **Half-time bridges** and **tempo rides**.
- **Echo out, spinback or brake** exits when two records won't blend.

Every idea comes with the reason, the moment it happens and a ready plan to run.

While music plays, an **opportunity watcher** reads ahead in the lyrics. Suppose the song is about
to sing the title of another track in your library. The chat tells you something like *"in 14 s:
Title drop into Money On The Line"*, and it runs if you say "do it".

The techniques and research sources are in
[docs/transition-techniques.md](docs/transition-techniques.md).

**Songs you don't have:** djplusai plays music from your Mixxx library. If you ask for a
missing track, it says so and offers to find it on YouTube, or gives links to buy or stream it
(Bandcamp, Beatport, Apple Music, Amazon, Spotify). Lyrics are fetched automatically when a
track loads.

## Mashups

> "Put the Heroes vocal over Levels, slowed with reverb."

The `mashup` tool plays one track's vocal over another track:

1. It loads both tracks and beat-syncs the vocal to the instrumental.
2. It shifts the vocal into the instrumental's key (the smallest shift that makes the keys the same
   or relative, at most 3 semitones).
3. It cues both decks to bar starts, the vocal on its first sung bar, and starts them together.
   `intro_bars` lets the instrumental play first.
4. `speed_percent` slows down or speeds up both decks together. Key lock is then off, so the pitch
   follows the speed, as in "slowed" and "sped up" versions. `reverb` adds reverb to the whole mix.

Use an acapella for the vocal: a full track brings its own drums and bass. Mixxx's beat grid knows
beats but not bars, so the vocal can land a bar or a beat off; `transport` `beatjump` on the vocal
deck moves it (4 beats = one bar).

Effects are loaded by their position in Mixxx's effect list, read from `effects.xml` in the Mixxx
settings folder, and checked by the number of parameters the effect reports. If an effect cannot be
confirmed, load it into the effect unit once by hand and call `set_effect` without a name.

After updating djplusai, run `djplusai install-mapping` again and restart Mixxx, so the status
includes each deck's key shift.

## Adding songs from YouTube

The same chat can pull a song from YouTube into your library:

```
you> !search gods plan
dj>  1. God's Plan - Drake (3:19)
     2. ...
     3. ...
you> 1
dj>  Added Drake - God's Plan: ~/dj-library/downloads/Drake - God's Plan.mp3
you> !add https://youtube.com/watch?v=...
you> find gods plan on youtube and put it on deck 2
```

`add_from_youtube` saves the best audio stream as a **320 kbps MP3** tagged with title,
artist and duration, in `~/dj-library/downloads/` (change it with `DJPLUSAI_DOWNLOAD_DIR`).
Next to each MP3 is a `.source` file with the original URL and video id, so asking for the same
video again, in any URL form, reuses the file instead of downloading it again.

Setup:

1. Install the extra: `pip install -e ".[youtube]"` (included in `.[all]`).
2. Install **ffmpeg**, which also provides ffprobe: `brew install ffmpeg`, `sudo apt install ffmpeg`
   or `winget install ffmpeg`. If ffmpeg isn't on `PATH`, set `FFMPEG_PATH`. Without it, the tool
   says how to install it.
3. In Mixxx, add `~/dj-library/downloads` as a library folder (*Preferences → Library*).
4. If YouTube searches hang, your network's IPv6 may be broken: yt-dlp tries each IPv6 address in
   turn before falling back to IPv4. Set `DJPLUSAI_FORCE_IPV4=1` to use IPv4 only.

Mixxx only loads tracks it has scanned. After a download, run *Library → Rescan Library* in Mixxx
and tell the chat, which calls `reload_library` and loads the track. In the simulator (`--sim`), downloads
are added to the library straight away.

## Try it without Mixxx

```bash
pip install -e ".[all]"
djplusai demo                  # scripted lyric loop + echo-out transition in the simulator
djplusai chat --sim            # talk to the simulated decks (needs an Anthropic API key)
```

## Setup with Mixxx

1. **Install.** Use Python 3.10+ and Mixxx 2.4 or newer.
   ```bash
   pip install -e ".[all]"
   djplusai install-mapping      # copies DJPlusAI.midi.xml + DJPlusAI.js into Mixxx's controllers folder
   ```
2. **Create the MIDI port.**
   - **Linux and macOS:** djplusai creates a virtual port called `DJPlusAI` automatically. Mixxx
     only scans MIDI devices when it starts, so start djplusai before Mixxx. The alternative is a
     persistent port: the IAC Driver bus on macOS, or `snd-virmidi` on Linux, used with
     `--port <name>`.
   - **Windows:** install [loopMIDI](https://www.tobias-erichsen.de/software/loopmidi.html) and
     create a port named `DJPlusAI`.
3. **Enable the mapping in Mixxx.** Go to *Preferences → Controllers → DJPlusAI*, choose the
   **DJPlusAI Bridge** mapping, and tick **Enabled**.
4. **Track loading needs nothing extra.** Stock Mixxx can only load the track selected in its
   library. djplusai clears the search, sorts the Tracks view by *Date Added*, and moves the
   selection to the track's row (computed from Mixxx's database) with controller commands. It then
   checks what loaded and corrects itself if needed. This works with Mixxx in the background,
   without keystrokes or focus changes. Your Tracks view stays sorted by Date Added afterwards.
   The older loader, which types into the search box, is still available with
   `DJPLUSAI_LOADER=search`. It needs keyboard automation: `xdotool` on Linux/X11, `osascript` on
   macOS, or `pip install "djplusai[keyboard]"` on Windows.
5. **Check the setup.** Run `djplusai doctor`.

### Connect an AI agent

**Claude Code:**
```bash
claude mcp add djplusai -- djplusai mcp
```

**Claude Desktop** (`claude_desktop_config.json`):
```json
{ "mcpServers": { "djplusai": { "command": "djplusai", "args": ["mcp"] } } }
```

**Terminal chat** (uses the Anthropic API; set `ANTHROPIC_API_KEY` or run `ant auth login`):
```bash
djplusai chat
```
The chat uses `claude-opus-5` by default. Change it with `--model` or `DJPLUSAI_MODEL`. Effort
defaults to `medium` because DJ requests are latency-sensitive; change it with `--effort` or
`DJPLUSAI_EFFORT`.

**DJ panel** (same agent and API key as the terminal chat, in a window beside Mixxx):
```bash
djplusai panel               # docks to the right edge, stays on top
djplusai panel --dock left   # or --dock none, --width 460, --no-top
```
Stock Mixxx can't host a custom panel, so this is a separate always-on-top window. It shows what
each deck is playing and the time left, and a chat box. It also shows live transition ideas as
cards with a countdown and a **Do it** button. **Suggest** asks for ideas from the playing deck,
and **Stop all** cancels running mix plans. **Autopilot** keeps the set going by itself (see below).
Suggestions and buttons work without an API key; only the chat needs one.

**Autopilot** picks, loads and mixes the next track on its own:
```bash
djplusai autopilot            # or the autopilot tool / the panel's Autopilot button
```
About 100 s before the song on air ends, it ranks the library by how well each track follows the
current one: tempo (including half and double time), Camelot key, genre, and lyric links such as title
drops and shared words. It skips tracks already played this set and loads the winner on the free
deck. Then it runs the best transition: lyric moves fire on their moment, the rest about 35 s before
the end (`--lead`). It stands back while any other mix plan runs, so requests still work alongside it.

**Scripts or other agents** can call any tool directly:
```bash
djplusai call search_library '{"query": "life is good"}'
djplusai call set_volume '{"target": "master", "change": 0.1}'
```

## Tools

| Tool | What it does |
|---|---|
| `get_status` | Decks: track, position, BPM, volume, EQ, filter, loop, sync; running jobs |
| `search_library`, `load_track`, `suggest_next_tracks` | Fuzzy library search, verified loading, harmonic and tempo-aware suggestions |
| `transport` | Play, pause, seek, beatjump, jump to a lyric, hotcues |
| `set_volume`, `set_eq`, `set_filter`, `crossfader` | Mixer, with fades and relative changes ("a bit louder") |
| `set_tempo` | BPM or percent change, sync to another deck, keylock; `keep_sync` moves all synced decks together |
| `set_key` | Pitch-shift a deck by up to 3 semitones, or into the key of another deck |
| `set_effect` | Reverb, echo and other Mixxx effects on a deck or the whole mix |
| `mashup` | One track's vocal over another: beat-synced, key-matched, bars lined up; optional slowed or sped-up speed and reverb |
| `record` | Start or stop recording Mixxx's main output |
| `loop` | Loop now, at a time, or **at a lyric**; release |
| `find_lyric` | Every time a word or phrase is sung, with timestamps |
| `recommend_transition`, `transition` | Crossfade, bass swap, filter sweep, echo out, cut, spinback, brake; beat-aligned, background by default |
| `run_mix_plan`, `list_jobs`, `cancel_job` | Timed sequences with waits on lyrics, beats, phrases, loop engagement, position, time left |
| `recommend_transitions`, `run_idea` | Ranked transition ideas from the songs themselves (wordplay, harmonic, energy, tempo, structure), then carry one out |
| `get_opportunities` | Lyric moments coming up that set up a great transition right now |
| `get_lyrics`, `analyze_track` | Lyrics with timestamps and vocal-free windows; audio energy, intro, outro, drops |
| `search_youtube`, `add_from_youtube` | Find a song on YouTube and add it as a tagged 320 kbps MP3, optionally loading it on a deck |
| `reload_library` | Pick up music added to Mixxx since startup |
| `raw_control` | Escape hatch to any [Mixxx control](https://manual.mixxx.org/latest/en/chapters/appendix/mixxx_controls) |

The example at the top turns into:

```json
load_track {"deck": 1, "query": "Drake Future Life Is Good"}
load_track {"deck": 2, "query": "Ayo Teo Rolex"}
transport  {"deck": 1, "action": "play"}
run_mix_plan {"steps": [
  {"tool": "loop", "args": {"deck": 1, "action": "at_lyric", "phrase": "rollie", "beats": 4}},
  {"wait": {"deck": 1, "loop_active": true}},
  {"wait": {"deck": 1, "beats": 8}},
  {"tool": "transition", "args": {"from_deck": 1, "to_deck": 2, "style": "echo_out", "bars": 2}}
]}
```

## Lyrics and timing accuracy

djplusai looks for time-synced lyrics in this order:

1. `song.lrc` next to `song.mp3`
2. `--lyrics-dir/Artist - Title.lrc`
3. [LRCLIB](https://lrclib.net), a free database that needs no API key and is matched by artist,
   title and duration

Line-level LRC puts a word within about ±0.5 s. djplusai interpolates inside the line and then
snaps to the beat, which is usually enough to catch the right bar. Enhanced LRC with per-word
tags is used when available. Pass `--whisper` (or set `DJPLUSAI_WHISPER=1`) with
`pip install "djplusai[align]"` to transcribe the audio around the estimate with faster-whisper
for word-level timing.

## Limitations

- **Track loading uses the library search box.** Mixxx has no "load this file" control, so this
  step uses keyboard automation. Mixxx is briefly brought to the front, and the search does not
  work on pure Wayland sessions without an X11 or Xwayland window. If typing is unavailable,
  djplusai reports which track to load by hand.
- **New downloads need a Mixxx rescan.** Mixxx has no control for adding or rescanning files,
  so after `add_from_youtube` you run *Library → Rescan Library* once before the track can load.
- **Lyrics can't tell who is singing.** In "when Drake says…", the lyric search finds the word
  itself, not the performer.
- **Transitions use each deck's volume fader.** The crossfader is left alone unless you ask.
- **The EQ and quick-effect groups follow Mixxx's default rack names**
  (`[EqualizerRack1_[ChannelN]_Effect1]`, `[QuickEffectRack1_[ChannelN]]`).

## Development

```bash
pip install -e ".[dev,mcp,agent,midi]"
pytest
```

The test suite covers the following:

- It runs the real `DJPlusAI.js` under Node against a fake Mixxx engine.
- It wires the Python MIDI backend to that script through pipes.
- It exercises every transition and a full lyric-loop mix plan against the simulator.
- It drives the MCP server with an in-process client.
- It checks the Claude agent loop with a scripted client.

Layout: `src/djplusai/mixxx_mapping/` (Mixxx side), `backends/` (`midi.py` for real Mixxx,
`sim.py` for the simulator), `controller.py` (DJ operations), `transitions.py`, `jobs.py` (mix
plans), `recommend.py` (transition ideas and the opportunity watcher), `analysis.py` (audio
structure), `lyrics.py`, `library.py`, `music.py`, `tools.py` (tool schemas), `mcp_server.py`,
`agent.py`, `cli.py`.
