# SamWhispers

Local voice-to-text daemon. Press a hotkey, speak, release -- your words appear as text in the active application.

Uses [whisper.cpp](https://github.com/ggerganov/whisper.cpp) for local transcription. No cloud dependency for core functionality. Optional AI cleanup via OpenAI or Anthropic APIs.

## How It Works

1. Hold a global hotkey (default: `Ctrl+Shift+Space`)
2. Speak into your microphone
3. Release the hotkey
4. Audio is transcribed locally via whisper-server
5. Text is (optionally) cleaned up by an AI model
6. Result is pasted into the active application via clipboard

## Quick start

```bash
# 1. install (from the cloned repo)
make setup                         # or: pip install -e .
source .venv/bin/activate          # if you used make setup

# 2. one-command setup: builds/downloads whisper-server, fetches a model,
#    and writes a starter config
samwhispers-setup                  # add --model small for multilingual

# 3. run it (tray icon + web UI at http://127.0.0.1:7891)
samwhispers-supervisor

# 4. (optional) start automatically at login
samwhispers-autostart enable
```

`samwhispers-setup` builds whisper.cpp from source from the official repo on all
platforms (needs `git`, `cmake`, and a C++ compiler — on Windows, Visual Studio
Build Tools with the C++ workload, or MinGW). Everything lands in your user data
dir. The manual steps below are the fallback / advanced path.

## Prerequisites

- Python 3.11+
- [whisper.cpp](https://github.com/ggerganov/whisper.cpp) built with `whisper-server` (see below)
- A Whisper model file (e.g., `ggml-base.en.bin`)

### Linux (X11)

```bash
sudo apt install libportaudio2 xclip
```

Wayland is not supported in v1 -- pynput requires X11 for global hotkeys.

### Windows

No extra system dependencies. PortAudio is bundled with the `sounddevice` pip package, and clipboard/hotkeys work natively.

### WSL

WSL2 is fully supported via Windows interop (`clip.exe`, `powershell.exe`). No X11 needed. Windows interop must be enabled (default).

## Setting Up whisper-server

SamWhispers automatically starts and manages whisper-server for you. You just need to build it and download a model.

### Linux

```bash
# Install build tools if needed
sudo apt install cmake g++

# Clone into the tools/ directory (already gitignored)
git clone https://github.com/ggerganov/whisper.cpp.git tools/whisper.cpp
cd tools/whisper.cpp
cmake -B build
cmake --build build --config Release -j$(nproc)

# Download a model
bash models/download-ggml-model.sh base.en
cd ../..
```

### Windows

```powershell
# Requires Visual Studio 2022 with C++ workload, or MinGW, plus CMake
git clone https://github.com/ggerganov/whisper.cpp.git tools/whisper.cpp
cd tools/whisper.cpp
cmake -B build
cmake --build build --config Release

# Download a model (PowerShell)
Invoke-WebRequest -Uri "https://huggingface.co/ggerganov/whisper.cpp/resolve/main/ggml-base.en.bin" -OutFile "models/ggml-base.en.bin"
cd ../..
```

### Windows with an NVIDIA GPU

A GPU makes the most accurate models fast enough for dictation. On an RTX 2000 Ada
laptop, `large-v3-turbo` transcribes a 12-second clip in about 0.6s, against about
45s on the CPU. No compiler is needed:

1. Download `whisper-bin-win-cuda-12.4.0-x64.zip` from the
   [whisper.cpp releases](https://github.com/ggml-org/whisper.cpp/releases) (tested: `b5907`).
2. Extract the contents of its `Release` folder into `tools/whisper-cuda/`.
3. Point the config at it, with the full file name including `.exe`:

```toml
[whisper]
server_bin = "tools/whisper-cuda/whisper-server.exe"
model_path = "tools/whisper.cpp/models/ggml-large-v3-turbo.bin"
```

You can also switch between processor and GPU in the config UI, under
**Whisper engine > Runs on**. Pick a small model such as `base` for the processor.

The model uses about 2 GB of GPU memory while SamWhispers runs.

### WSL

When running SamWhispers under WSL, you must build whisper.cpp inside WSL (producing a Linux binary). Do not use a Windows `.exe` build -- it will not work as a managed subprocess from WSL.

```bash
# Build inside WSL (same as Linux instructions above)
git clone https://github.com/ggerganov/whisper.cpp.git tools/whisper.cpp
cd tools/whisper.cpp
cmake -B build
cmake --build build --config Release -j$(nproc)
bash models/download-ggml-model.sh base.en
cd ../..
```

### Using an External Server (Unmanaged Mode)

If you prefer to run whisper-server yourself (custom flags, remote server, etc.), disable managed mode:

```toml
[whisper]
managed = false
server_url = "http://localhost:8080"
```

In unmanaged mode, SamWhispers connects to the server at `server_url` but does not start or stop it. You are responsible for running whisper-server separately.

### Verify the Server

```bash
curl http://localhost:8080/
```

You should get an HTML response (200 OK). If port 8080 is already in use, pick another port (e.g., `--port 8090`) and update `whisper.server_url` in your config.

### Model Options

| Model | Size | Speed | Accuracy | Languages |
|---|---|---|---|---|
| `tiny.en` | ~75 MB | Fastest | Basic | English only |
| `base.en` | ~150 MB | Fast | Good | English only |
| `tiny` | ~75 MB | Fastest | Basic | Multilingual |
| `base` | ~150 MB | Fast | Good (recommended for English) | Multilingual |
| `small` | ~500 MB | Medium | Better | Multilingual |
| `medium` | ~1.5 GB | Slow | Best | Multilingual (recommended for multi-language) |

The `.en` models are English-only and faster. The multilingual models (without `.en`) support auto-detection and 99 languages. For multi-language use or auto-detection, use `medium` or larger for reliable results.

### Download Integrity

Built-in model downloads are pinned to immutable Hugging Face revisions and
verified with SHA256 hashes before use. If a downloaded file does not match its
expected hash, the download is rejected and the `.part` file is cleaned up.

Existing cached models are verified against the manifest on use. A hash
mismatch produces an error with the artifact name, expected hash, and
remediation (re-download or check for corruption).

To add models not in the built-in list, place the file manually and set
`whisper.model_path` in your config. Manually placed models are trusted by file
existence — no hash verification is applied to user-managed paths.

### Discovering Additional Models

The config UI includes a **Browse more models** button (in the Model section)
that lists all `ggml-*.bin` files from the official
[ggerganov/whisper.cpp](https://huggingface.co/ggerganov/whisper.cpp) Hugging
Face repository. Select a model to pin and download it with full SHA256
verification — the same integrity guarantee as built-in models.

Custom (pinned) models appear in the model list with a "custom" badge. They can
be deleted from the UI (with a confirmation prompt). The active model cannot be
deleted — switch to a different model first.

If Hugging Face is unreachable, the discovery panel shows an error message
without affecting built-in model downloads.

For models not hosted on the official whisper.cpp repository, place the file
manually in your models directory and set `whisper.model_path` in `config.toml`.

## Install SamWhispers

### Linux / macOS

```bash
git clone <repo-url>
cd SamWhispers
make setup    # creates .venv, installs everything
```

If `make` is not available:

```bash
python3 -m venv .venv
source .venv/bin/activate
pip install -e ".[dev]"
```

### Windows

```powershell
git clone <repo-url>
cd SamWhispers
python -m venv .venv
.venv\Scripts\activate
pip install -e ".[dev]"
```

## Configuration

Copy the example config and edit as needed:

```bash
cp config.example.toml config.toml
```

SamWhispers searches for config in this order:
1. `./config.toml` (current directory)
2. `~/.config/samwhispers/config.toml`

If no config file is found, defaults are used.

### Config Options

```toml
[hotkey]
key = "ctrl+shift+space"   # Hotkey combination
mode = "hold"               # "hold" (release to stop) or "toggle" (press to start/stop)
language_key = "ctrl+shift+l"  # Cycles through configured languages

[whisper]
server_url = "http://localhost:8080"
languages = ["auto"]        # Language cycle order; "auto" for auto-detection
managed = true              # false to run your own whisper-server
server_bin = "tools/whisper.cpp/build/bin/whisper-server"
model_path = "tools/whisper.cpp/models/ggml-base.en.bin"
# Examples: ["auto", "en", "fr"], ["en"], ["auto"]
accent = ""                 # Native language code for accent biasing (see Accent Bias section)
# accent_prompt = ""        # Custom accent prompt override (requires accent to be set)

[audio]
sample_rate = 16000         # Must be 16000 for whisper.cpp
max_duration = 300.0        # Max recording length in seconds
keep_stream_open = true     # Keep mic handle open between recordings for instant start

[cleanup]
enabled = false             # Enable AI text cleanup
provider = "openai"         # "openai" or "anthropic"

[cleanup.openai]
api_key = ""                # Your OpenAI API key
model = "gpt-4o-mini"
api_base = "https://api.openai.com/v1"

[cleanup.anthropic]
api_key = ""                # Your Anthropic API key
model = "claude-sonnet-4-20250514"
api_base = "https://api.anthropic.com"

[postprocess]
collapse_newlines = true    # Replace \n from whisper segments with spaces
collapse_spaces = true      # Collapse multiple spaces into one
trim = true                 # Strip leading/trailing whitespace
trailing = "newline"        # Append after text: "none", "space", "newline", "double_newline", "tab"

[inject]
paste_delay = 0.1           # Seconds between clipboard write and Ctrl+V

[vocabulary]
words = []                  # Words to bias Whisper toward recognizing
# Per-language: [vocabulary.en] words = ["Bluetooth Low Energy"]

[filler]
enabled = true              # Remove filler words from transcription
use_builtins = true         # Include built-in filler lists (English + French)
words = []                  # Additional filler words to remove
```

## Usage

Launcher scripts in the project root activate the venv for you:

```bash
# Linux / macOS
./samwhispers.sh

# WSL
./samwhispers-wsl.sh

# Windows
samwhispers.bat
```

All arguments are forwarded:

```bash
./samwhispers.sh -v                # Verbose/debug logging
./samwhispers.sh -c myconfig.toml  # Custom config path
./samwhispers.sh --version         # Show version
```

You can also run manually with an activated venv:

```bash
samwhispers              # start in the background (frees the terminal)
samwhispers -f           # or run in the foreground (attached, shows logs)
samwhispers start        # start (default, same as bare `samwhispers`)
samwhispers stop         # stop the running instance
samwhispers restart      # full restart (supervisor + whisper-server + worker)
```

`samwhispers` (also `samwhispers-supervisor` / `python -m samwhispers`) launches
the full app — tray, web UI, and a managed worker — configured by your
`config.toml`. By **default it detaches to the background** so the terminal is
free and closing it won't stop SamWhispers; pass `--foreground` / `-f` to keep it
attached (useful for seeing logs). (`samwhispers worker` runs just the worker and
is used internally — you don't run it directly.)

Only **one instance runs at a time** — launching `samwhispers` again won't start a
second copy; it just opens the running instance's config UI.

`stop` and `restart` use runtime metadata to discover the running instance's
web port and CSRF token automatically. This works with default settings, custom
`--web-port`, and `--no-web`:

- With web enabled (default): `stop`/`restart` use an HTTP call to the
  instance's actual port, authenticated with the per-process CSRF token.
- With `--no-web`: falls back to verified process termination (PID check +
  process identity verification).
- `restart` reconstructs launch arguments from the running instance's metadata,
  so a custom-port instance restarts with the same port.

Runtime metadata (`runtime.json`) and the PID file (`supervisor.pid`) are written to the user's data directory at launch and removed on clean shutdown. If a crash leaves either file behind, the next `stop`/`start` safely ignores stale entries via dead-PID detection.

**Environment fidelity**: `restart` from an external terminal inherits the
*invoking* terminal's environment, not the original instance's. If the original
instance was started with specific environment variables, a `restart` from a
different shell may not preserve them. For fully reproducible restarts, use the
same shell or a service manager.

Once running, open any text editor or input field, hold the hotkey, speak, and release.

Quit from the tray's **Quit** item (or `Ctrl+C` if you ran it with `-f`).

### On-screen indicator

While recording, a small translucent pill appears near the bottom-center of the
screen with a few white bars that react to your microphone level; it turns into
a spinner while waiting for transcription, then disappears. Toggle it with
`overlay.enabled` (or from the config UI). It needs a graphical display and is
silently skipped without one (e.g. over SSH). On Linux it targets X11, like the
rest of the app.

### Run in the background with a tray icon

To run SamWhispers in the background with a system tray icon (and start it
automatically on login), use the supervisor instead of running the worker
directly:

```bash
samwhispers-supervisor            # tray icon + managed worker
samwhispers-supervisor --no-tray  # headless (no display)
```

The tray icon uses the SamWhispers "Ghost Ribbon" artwork and reflects status:
green = running, amber = paused, red = stopped, grey = starting. It offers Open
settings, Pause/Resume, Restart, and Quit. See [docs/STARTUP.md](docs/STARTUP.md)
for start-on-login setup (systemd user service on Linux, launchd on macOS, a
Startup-folder shortcut on Windows).

### Config UI (browser)

When the supervisor runs, it serves a local config UI at
**http://127.0.0.1:7891/** (also reachable via the tray's *Open settings*).
Edit any setting in the browser and click **Save** — the config is validated,
written to `config.toml`, and the worker restarts automatically when a change
requires it. The UI also shows worker status and offers Pause/Resume/Restart.
The supervisor owns the managed `whisper-server`, so most changes restart only
the lightweight worker; the whisper model is reloaded only when `[whisper]`
settings change.

```bash
samwhispers-supervisor --web-port 9000  # use a different port
samwhispers-supervisor --no-web         # disable the UI
```

The web UI is intended for same-machine control only. The server binds to
loopback, accepts only loopback `Host` headers for its configured port, rejects
non-local browser `Origin`/`Referer` values, and requires a per-process CSRF
header on state-changing API calls made by the browser UI. Changing
`--web-port` updates the allowed local origins to that port.

Provider API keys are redacted in config API responses and in the settings UI.
If a saved OpenAI or Anthropic key already exists, the password field shows a
saved-secret placeholder: leaving it unchanged preserves the key, clearing the
field removes it, and entering a new value replaces it. Config load,
validation, and save errors do not echo provider key values.

The Whisper section lets you pick a model from the ones detected on disk (or
enter a custom path), and **download** any standard whisper.cpp model on demand
with a progress indicator — handy for grabbing a model you don't have yet.

The **Logs** tab shows recent supervisor and worker log output for diagnosing
issues without `--foreground` mode.

The local CSRF token is a browser safety mechanism, not a multi-user
authentication boundary, so do not proxy or expose the port beyond loopback.

### Transcription history

When `history.enabled` is set (default), each transcription is saved to a local
SQLite database (`<data-dir>/samwhispers/history.db`). Browse, search, copy, and
delete entries from the **History** tab in the config UI. Set
`history.max_entries` to cap retention (`0` = unlimited); the oldest entries are
pruned automatically. History never leaves your machine.

### Translation

Enable `translation.enabled` and pick a `translation.target_language` to have
dictated text translated before it's injected. Translation uses the AI provider
and API keys configured in `[cleanup]` (so set those up first). The History tab
shows both the original transcription and its translation. As with cleanup, if
the API call fails the original text is used.

### Streaming (continuous) transcription

By default SamWhispers transcribes once, when you release the hotkey. Enable
`streaming.enabled` for continuous transcription that updates while you speak.
All streaming settings are editable in the config UI.

- **Engine** (`streaming.engine`):
  - `chunked` — re-decodes the audio via the existing whisper.cpp server every
    `interval_seconds`. No extra dependency; reuses your current setup.
  - `faster_whisper` — uses [faster-whisper](https://github.com/SYSTRAN/faster-whisper)
    (CTranslate2) for incremental decoding. Install with
    `pip install samwhispers[faster-whisper]` and set `streaming.model`.
- **Output mode** (`streaming.output_mode`):
  - `preview` (A) — the evolving text shows in the on-screen overlay; the target
    app receives only the final paragraph (with cleanup/translate applied). Best
    when you want the model to revise earlier words before committing.
  - `progressive` (B) — stable words are typed into the target app as they lock
    in. Cleanup/translation don't apply in this mode (text is already committed).
- **Buffer management**: The audio buffer is trimmed at confirmed sentence
  boundaries (period, exclamation, question mark followed by a capitalized word),
  keeping memory and CPU cost bounded regardless of recording length. An
  abbreviation blocklist prevents false trims on "Dr.", "Mr.", etc. The
  `window_seconds` config acts as a safety ceiling for pathologically long
  sentences without punctuation. After each trim, the last ~80 committed words
  are passed as prompt context to maintain style continuity.

Streaming re-decodes repeatedly, so it uses more CPU than batch mode; smaller
models keep up best. Batch mode remains the default.

## AI Cleanup Setup

AI cleanup is optional and disabled by default. When enabled, transcribed text is sent to an AI model to fix grammar, punctuation, and capitalization before pasting.

1. Set `cleanup.enabled = true` in your config
2. Choose a provider (`openai` or `anthropic`)
3. Add your API key to the corresponding section

Typical cost: less than $0.01 per cleanup call with `gpt-4o-mini` or `claude-sonnet-4-20250514`.

If the cleanup API fails, the original transcription is used as fallback.

## Custom Vocabulary

SamWhispers can bias Whisper toward recognizing specific words by sending them as an `initial_prompt`. This is useful for proper nouns, project names, and technical terms that Whisper frequently misrecognizes.

### Setup

Add words to the `[vocabulary]` section in `config.toml`:

```toml
[vocabulary]
words = ["RSSI", "pynput", "SamWhispers", "BLE"]
```

### Per-language Vocabulary

You can define language-specific words that are only sent when that language is active. Per-language words are merged with the global list:

```toml
[vocabulary]
words = ["RSSI", "BLE"]  # Always sent

[vocabulary.en]
words = ["Bluetooth Low Energy"]

[vocabulary.fr]
words = ["Bluetooth basse consommation"]
```

When the active language is `en`, Whisper receives: `RSSI, BLE, Bluetooth Low Energy`. When set to `fr`: `RSSI, BLE, Bluetooth basse consommation`.

**Note**: In `auto` mode, only the global words are sent because the language is unknown until after transcription. If you primarily use auto-detect, put your most important terms in the global `words` list rather than per-language sections.

### Tips

- Keep the list short. The `initial_prompt` token limit is roughly 150-200 words total (global + per-language combined). A warning is logged if you exceed 100 words.
- Use broadly applicable terms. Domain-specific jargon for a single conversation may cause mild misrecognition in unrelated contexts.
- Duplicates are automatically removed (case-insensitive).

## Snippets (Voice Text Expansion)

SamWhispers can expand trigger phrases into saved text. Define trigger→expansion pairs and speaking the trigger results in the expansion being pasted instead.

### Setup

Add snippets in `config.toml`:

```toml
[snippets]
enabled = true
bias_recognition = true    # Adds triggers to Whisper vocabulary for better recognition

[snippets.items]
"my address" = "123 Main St, City, 12345"
sig = "Best regards,\nJohn Doe"
"phone number" = "+1 555-0123"
```

### How It Works

- **Matching**: Exact phrase, case-insensitive, word-boundary-anchored (no partial matches).
- **Pipeline position**: Runs after filler removal and before AI cleanup.
- **Vocabulary biasing**: When `bias_recognition = true` (default), snippet triggers are added to Whisper's initial prompt to improve recognition accuracy.

### Tips

- Keep triggers short and distinctive — avoid phrases that occur naturally in speech.
- Triggers are matched at word boundaries: a trigger `sig` will not match inside `signal`.
- When multiple triggers could match, the longest trigger wins.
- Snippets work in batch mode and streaming preview mode. They do not work in progressive streaming mode (words are injected live before the full phrase is available).
- If a trigger contains a filler word (e.g., "um"), filler removal runs first and may eat it. Use non-filler triggers.

## Accent Bias

If you speak with a non-native accent (e.g., French-accented English), you can
bias Whisper's decoder to improve recognition accuracy:

```toml
[whisper]
accent = "fr"    # Your native language code
```

Use any language code supported by whisper.cpp (e.g., `fr`, `de`, `ja`, `hi`, `ta` --
99 languages total). See `config.py` for the full `WHISPER_LANGUAGES` set, or run
with `-v` to see the prompt in startup logs.

This adds a conditioning prompt to Whisper's decoder. French has a detailed
default prompt; other accents get a one-line one. The config UI shows the default
in grey and clears a custom prompt when you pick another accent. When you cycle to a
language that matches your accent (e.g., switching to French), the accent
prompt is automatically suppressed since it's not needed.

For custom control, override the generated prompt:

```toml
[whisper]
accent = "fr"
accent_prompt = "The speaker is a native French speaker with a strong accent."
```

Note: Accent biasing conditions the text decoder, not the acoustic model.
It helps with ambiguous words but cannot fix purely acoustic misrecognitions.
For best results, combine with a larger model (medium or large).

The accent prompt is combined with your vocabulary list into a single prompt.
If you use both features, keep the total short to stay within Whisper's ~224
token limit.

When using auto-detect (`languages = ["auto"]`), the accent prompt is always
active because the detected language is not known at prompt time. For best
results with accent biasing, use explicit language codes.

## Voice Activity Detection (VAD)

SamWhispers supports Voice Activity Detection via whisper.cpp's built-in Silero VAD integration. VAD provides two benefits:

1. **Server-side**: Trims silence from audio before decoding, improving transcription quality and speed.
2. **Client-side**: Auto-stops recording in toggle mode after a configurable silence duration (no need to press the stop key).

### Setup

The VAD model is downloaded automatically by `samwhispers-setup`. To download it manually:

```bash
# The model is ~860KB
# It will be placed alongside your whisper models
samwhispers-setup
```

### Configuration

```toml
[vad]
enabled = true
model_path = "/path/to/ggml-silero-v6.2.0.bin"

# Server-side (trims silence before decoding)
threshold = 0.5              # Speech probability threshold (0.0-1.0)
min_speech_duration_ms = 250
min_silence_duration_ms = 100
max_speech_duration_s = 0.0  # 0 = unlimited
speech_pad_ms = 30
samples_overlap = 0.1

# Client-side (auto-stop in toggle mode)
silence_threshold = 0.01     # Audio level below this = silence (0.0-1.0)
silence_duration = 10.0      # Seconds of silence before auto-stop
```

### How It Works

**Server-side VAD** passes `--vad` and related flags to the managed whisper-server. The VAD model detects speech segments in the audio, and only those segments are sent to Whisper for decoding. This reduces processing time and eliminates silence-induced hallucinations.

**Client-side VAD** monitors the audio level during recording in toggle mode. When the level stays below `silence_threshold` for longer than `silence_duration` seconds, recording auto-stops automatically. This is inactive in hold mode (where releasing the key is the natural endpoint).

### Tips

- Server-side and client-side VAD are independent — you can enable one or both.
- Client-side VAD only applies in toggle mode. Hold mode is unaffected.
- The default 10-second silence duration is generous to avoid cutting off thinking pauses. Reduce it for faster auto-stop.
- For server-side VAD, `threshold = 0.5` works well for most setups. Increase it if you get false positives in noisy environments.
- The VAD model is ~860KB (Silero v6.2.0 in GGML format).

## Filler Word Removal

SamWhispers automatically removes filler words (um, uh, euh, etc.) from transcriptions. This runs as a post-processing step before any AI cleanup, so it works without cloud dependencies.

### Built-in Fillers

Two languages are covered out of the box:

- **English**: um, uh, hmm, mhm
- **French**: euh, heu, mmh, pfff

Only sounds that are never real words, names or units are included. "ben", "er" and "mm" are left out because removing them would also delete Ben, the ER and millimetres; add them to `words` if you want them removed.

### Elongated Variants

Filler removal automatically catches elongated variants. For example, `euh` also matches `euuuuuh`, and `hmm` matches `hmmmmmm`. You do not need to list every possible spelling.

Note: this also applies to words you add. For example, a custom filler `er` would match `err` as in "to err is human."

### Custom Filler Words

Add your own filler words in `config.toml`:

```toml
[filler]
words = ["hum", "bof", "ouais"]
```

Custom words are added alongside the built-in lists. To use only your own words without the built-in lists:

```toml
[filler]
use_builtins = false
words = ["hum", "bof"]
```

### Disabling Filler Removal

```toml
[filler]
enabled = false
```

### How It Works

Filler removal uses word-boundary-anchored regex matching. This means a custom filler `ben` is removed but `benefit` is preserved. Orphaned punctuation is cleaned up automatically -- `"I went to the, euh, store"` becomes `"I went to the store"`.

## Multi-language Support

SamWhispers supports 99 languages via whisper.cpp. By default, it uses auto-detection (`languages = ["auto"]`).

### Setup

1. Use a multilingual model (e.g., `ggml-medium.bin`, not `ggml-medium.en.bin`)
2. Configure your languages in `config.toml`:

```toml
[whisper]
languages = ["auto", "en", "fr"]  # Cycle order

[hotkey]
language_key = "ctrl+shift+l"     # Hotkey to cycle languages
```

3. Press the language key to cycle: Auto-detect -> English -> French -> Auto-detect -> ...

A desktop notification shows the active language on each switch.

### Tips

- Auto-detect works best with `medium` or larger models
- When speaking purely in one language, force it for better accuracy on smaller models
- Mixed-language sentences (code-switching) work best in auto-detect mode
- The `.en` model variants are English-only and will ignore the language setting

## Troubleshooting

### Finding out what went wrong

SamWhispers logs to `samwhispers.log` in its data folder, including when it starts
at login: `%LOCALAPPDATA%\samwhispers` on Windows, `~/.local/share/samwhispers` on
Linux, `~/Library/Application Support/samwhispers` on macOS. The text you dictate is
only logged with `--verbose`.

### No audio / microphone not detected

- Check that your microphone is connected and recognized by the OS
- Linux: install `libportaudio2` (`sudo apt install libportaudio2`)
- Run `python -c "import sounddevice; print(sounddevice.query_devices())"` to list devices

### Whisper server not reachable

- In managed mode (default), SamWhispers starts whisper-server automatically. If it fails, check:
  - The binary exists at the configured `whisper.server_bin` path
  - The model exists at the configured `whisper.model_path` path
  - The binary is executable (`chmod +x` on Linux)
  - The port is not already in use
- In unmanaged mode (`whisper.managed = false`), make sure `whisper-server` is running on the configured URL
- Test with: `curl http://localhost:8080/`
- If port 8080 is taken, use a different port and update `config.toml`

### Text not pasting / clipboard errors

- Linux: install `xclip` (`sudo apt install xclip`)
- Make sure you have a running X11 display server
- Increase `inject.paste_delay` if text appears partially
- Windows: should work out of the box

### Hotkey not working

- Linux: pynput requires X11. Wayland is not supported in v1
- Some Linux setups require the user to be in the `input` group:
  ```bash
  sudo usermod -aG input $USER
  ```
  Then log out and back in
- Check that the hotkey combination isn't already captured by another application
- Windows: run as administrator if hotkeys are not detected

### Wrong language detected

- Use a larger model (`medium` or `large`) for reliable auto-detection
- Make sure you're using a multilingual model (e.g., `ggml-medium.bin`, not `ggml-medium.en.bin`)
- For short phrases, force the language instead of using auto-detect
- Press the language cycle hotkey (default: `Ctrl+Shift+L`) to switch to a specific language

### WSL

SamWhispers has native WSL support. It automatically detects WSL and uses Windows interop:

- **Clipboard**: `clip.exe` (write) and `powershell.exe Get-Clipboard` (read)
- **Paste simulation**: PowerShell `SendKeys('^v')`
- **Hotkey detection**: PowerShell `GetAsyncKeyState` polling (15ms interval)

Requirements:
- Windows interop must be enabled (default in WSL2)
- `clip.exe` and `powershell.exe` must be accessible (usually via `/mnt/c/Windows/System32/`)

If hotkeys or clipboard don't work, verify interop:
```bash
echo "test" | /mnt/c/Windows/System32/clip.exe
/mnt/c/Windows/System32/WindowsPowerShell/v1.0/powershell.exe -c "Get-Clipboard"
```

Known WSL limitations:
- Hotkey detection uses polling (~15ms latency) instead of native hooks
- The active window for paste must be a Windows application (not a WSL terminal)
- `SendKeys` may not work with all applications

### Wayland

Wayland is not supported. SamWhispers requires X11 for global hotkeys via pynput. On GNOME, you can switch to X11 at the login screen.

## Development

### Linux / macOS

```bash
make setup      # Create venv and install dependencies
make check      # Run lint + typecheck + tests
make test       # Run tests only
make lint       # Run ruff linter and formatter check
make typecheck  # Run mypy
make format     # Auto-format code
make clean      # Remove venv and caches
```

### Windows (no make)

```powershell
python -m venv .venv
.venv\Scripts\activate
pip install -e ".[dev]"

# Run checks manually
python -m ruff check src/ tests/
python -m ruff format --check src/ tests/
python -m mypy src/
python -m pytest tests/ -v
```

### Build dependencies on Linux

Building `pynput`'s `evdev` dependency from source requires:

```bash
sudo apt install gcc python3-dev linux-libc-dev
```

These are not needed on Windows.

### Brand assets

The SamWhispers "Ghost Ribbon" icons ship inside the package:

- `src/samwhispers/assets/tray/<state>/` — tray status icons (running, warning,
  not_running, error) in PNG sizes 16–256, plus `.ico` variants.
- `src/samwhispers/assets/app/` — desktop app icons for future packaging
  (`windows/SamWhispers.ico`, `macos/SamWhispers.icns`, and a PNG set 16–1024).
- `src/samwhispers/web/{favicon,pwa,logo}/` and `web/site.webmanifest` — favicon,
  PWA install icons, and the in-app header wordmark, served by the config UI
  under `/static/` (with `/favicon.ico`, `/apple-touch-icon.png`, and
  `/site.webmanifest` at the root).

## Known Limitations

- Wayland is not supported (X11 only on Linux)
- WSL hotkey detection uses polling (~15ms latency) instead of native hooks
- No per-application hotkey customization
- Maximum recording duration is configurable but defaults to 5 minutes
- Clipboard is overwritten during text injection
- The simulated Ctrl+V may not work in all applications (e.g., some terminal emulators use Ctrl+Shift+V)
- Auto-detect language quality depends on model size; `base` may struggle with short clips or code-switching

## License

MIT
