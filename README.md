# H.U.E.

Offline-first local Windows AI desktop assistant and voice companion. Runs on `127.0.0.1` with a dual UI (Tkinter window + FastAPI/Jinja2 HUD), local LLM backends (Ollama or CUDA `llama-server` MoE), CPU speech-to-text (`faster-whisper`), optional GPU voice cloning TTS (**Chatterbox Nano** in `../voicelab/`), Windows UI Automation, Playwright browser control, SQLite memory/RAG, and background event watchers.

> **Status:** Personal experimental build packaged for Windows 10/11 (archived as-is).

---

## Expected Folder Layout (for Full Reproducibility)

`hue-ai/` is the git repository. The large models and the separate TTS Python environment live **next to** it (outside git):

```text
HUE/
├── hue-ai/                              # <-- This repo
│   ├── gui.py                           # Main entrypoint, Tkinter UI, brain loop
│   ├── web_ui.py                        # FastAPI + Jinja2 HUD (127.0.0.1:11436)
│   ├── templates/ & static/             # chat.html, app.css, app.js
│   ├── llm_backend.py                   # Ollama + CUDA 12 llama-server backend
│   ├── hue_paths.py                     # Source & PyInstaller frozen path helper
│   ├── hue_log.py                       # Colorized console + rotating logs/hue.log + VRAM
│   ├── tools.py / pc_skills.py          # Tool schemas, pruning & Windows PC skills
│   ├── desktop.py / uia_ground.py       # Mouse/keyboard primitives & Windows UIA
│   ├── browser_ctl.py / agent.py        # Playwright DOM refs & Observe→Act→Verify loop
│   ├── vision.py / overlay.py           # Screen/webcam capture & highlight ring
│   ├── ears.py                          # faster-whisper ("small", CPU int8) STT
│   ├── voice.py / speech.py             # Async TTS client & sentence chunker
│   ├── memory.py / chatlog.py / rag.py  # SQLite smart memory, history & FTS5 RAG
│   ├── watchers.py / web.py             # Background event watchers & web search
│   ├── mcp_client.py / art_gen.py       # Optional MCP client & Pillow vector art
│   ├── requirements.txt
│   └── .gitignore
│
├── models/
│   └── qwen35-35b-a3b/                  # Optional 35B MoE vision model (for llama-server)
│       ├── Qwen3.5-35B-A3B-Uncensored-HauhauCS-Aggressive-IQ3_M.gguf   (~14.4 GB)
│       └── mmproj-Qwen3.5-35B-A3B-Uncensored-HauhauCS-Aggressive-f16.gguf (~0.84 GB)
│
└── voicelab/                            # Optional Chatterbox Nano GPU TTS helper (separate venv!)
    ├── venv/                            # Separate venv (torch 2.7.1+cu128 + chatterbox-tts 0.1.7)
    ├── server.py                        # JSON-lines stdin/stdout TTS worker
    ├── make_ref.py                      # Helper script to record a 10–14s reference .wav
    ├── male.wav                         # Default voice clone reference (> 5s mono 24 kHz WAV)
    └── <any_other_voice>.wav            # Extra > 5s WAVs appear for live voice switching
```

> **Note:** `voicelab/` uses its own venv because `chatterbox-tts` pins `numpy==1.26.4` and `torch==2.7.1+cu128`, which conflict with newer `numpy 2.x` packages inside `hue-ai/venv`.

---

## Step-by-Step Setup (Fresh Windows Machine)

### 1. Clone & install `hue-ai` (Python 3.12)

```powershell
git clone <your-repo-url> hue-ai
cd hue-ai
py -3.12 -m venv venv
.\venv\Scripts\activate
pip install -r requirements.txt
```

- **STT (`ears.py`)** uses `faster-whisper` with `WhisperModel("small", device="cpu", compute_type="int8")` (`0` VRAM). It downloads the `small` model from Hugging Face **once** on first launch, then runs offline from cache.
- **Browser control (`browser_ctl.py`)** uses your already-installed **Chrome** or **Edge** (`channel="chrome"` / `"msedge"`) — no `playwright install` browser download required.

### 2. Set up at least one LLM backend

#### Option A — Ollama (`4b` / `9b`, easiest)
Install [Ollama](https://ollama.com/) and pull the default tags configured in `gui.py`:

```powershell
ollama pull huihui_ai/qwen3.5-abliterated:4b
ollama pull huihui_ai/qwen3.5-abliterated:9b
```

H.U.E. auto-starts `%LOCALAPPDATA%\Programs\Ollama\ollama.exe serve` (`127.0.0.1:11434`, `OLLAMA_VULKAN=0`, `OLLAMA_NO_CLOUD=1`) when needed. If Ollama isn't installed or running, H.U.E. automatically falls back to `35b`.

#### Option B — Local 35B MoE (`llamacpp:qwen35-35b-a3b`, best quality on 8 GB VRAM)
Requires **~15.2 GB disk**, **~32 GB system RAM**, and an NVIDIA GPU (`~2.8 GB` VRAM used with `--cpu-moe`, leaving `~5 GB` free for Chatterbox Nano TTS).

1. **Download the GGUF + vision projector** into `..\models\qwen35-35b-a3b\`:
   ```powershell
   pip install -U huggingface_hub
   hf download HauhauCS/Qwen3.5-35B-A3B-Uncensored-HauhauCS-Aggressive `
     Qwen3.5-35B-A3B-Uncensored-HauhauCS-Aggressive-IQ3_M.gguf `
     mmproj-Qwen3.5-35B-A3B-Uncensored-HauhauCS-Aggressive-f16.gguf `
     --local-dir ..\models\qwen35-35b-a3b
   ```
2. **Provide `llama-server.exe` (CUDA 12):** H.U.E. checks (in order):
   - `HUE_LLAMA_SERVER` environment variable
   - Next to `HUE.exe` (or `llama-server\llama-server.exe`)
   - `llama-server.exe` on `PATH`
   - **LM Studio's** CUDA 12 backend under `~\.lmstudio\extensions\backends\llama.cpp-win-x86_64-nvidia-cuda12-*`

`llm_backend.py` launches it automatically on `127.0.0.1:11435` with `--cpu-moe -np 1 -c 8192 -fa on`, GPU `mmproj`, PID tracking (`logs/llama_server.pid`), and clean VRAM unload on exit.

### 3. Set up Chatterbox Nano Voice TTS (`voicelab\`, optional)

The TTS helper scripts are included in `hue-ai\voicelab\` (`server.py`, `make_ref.py`, `requirements.txt`). You can set up its isolated venv directly inside `hue-ai\voicelab\` (or in a sibling `..\voicelab\` folder — `hue_paths.find_dir()` automatically picks whichever `voicelab\` contains `venv\Scripts\python.exe`).

H.U.E. still runs fine without `voicelab\venv\` (text-only mode). To enable local GPU voice cloning:

```powershell
cd voicelab
py -3.12 -m venv venv
.\venv\Scripts\activate
pip install torch==2.7.1 torchaudio==2.7.1 torchvision==0.22.1 --index-url https://download.pytorch.org/whl/cu128
pip install -r requirements.txt
```

#### Reference Voice `.wav` File (Required by `voicelab/server.py`)
Chatterbox Nano clones its speaking voice from a local reference audio file in `voicelab\`:

- **Default filename:** `voicelab\male.wav` (not included in git — provide your own).
- **Audio requirements:**
  - Standard `.wav` file, **mono**, **24 kHz** recommended.
  - **Duration MUST be strictly > 5.0 seconds** (`server.py` raises `ValueError` if ≤ 5s). **10–14 seconds** of clean, casual, conversational speech (minimal background noise/reverb, no music) works best.
- **Switching voices:** Any other `.wav` file > 5s placed in `voicelab\` (except generated `say*.wav` clips) is automatically listed in H.U.E. for live voice switching.
- **Recording your own:** You can record directly with `sounddevice` + `soundfile` (trim silence, DC-offset-center, save as 24 kHz mono WAV).
- **Default Chatterbox Nano sampling params (in `server.py`):**
  `temperature=0.72`, `top_p=0.88`, `top_k=120`, `repetition_penalty=1.18`.

#### First-Run Model Cache (Important!)
`voicelab/server.py` and `voice.py` set `HF_HUB_OFFLINE=1` so H.U.E. never waits on the network. On a **brand-new PC**, download the Chatterbox Nano weights **once while online** (with `HF_HUB_OFFLINE=0`) by running:

```powershell
$env:HF_HUB_OFFLINE = "0"
.\venv\Scripts\python.exe -c "from chatterbox.tts_turbo import ChatterboxTurboTTS; ChatterboxTurboTTS.from_pretrained(device='cuda', nano=True)"
```

After that succeeds once, weights are cached locally in Hugging Face's cache and run 100% offline.

#### IPC Protocol (`voice.py` ↔ `voicelab/server.py`)
`voice.py` spawns `voicelab\venv\Scripts\python.exe server.py` and talks over JSON lines on `stdin`/`stdout` (redirecting noisy library logs to `stderr` → `voicelab\voice_log.txt`):
- Startup emits `READY {"sr": 24000, "voice": "male.wav", "device": "cuda", "params": {...}}` after a CUDA warmup (`"Hey."`).
- Supports `ping`, `set_params`, voice switching (`load_voice`), generation, and clean `quit` on exit so GPU VRAM is freed.

### 4. Optional MCP Servers (`mcp.json`)

If `mcp.json` exists in `hue-ai/`, `mcp_client.py` loads stdio or Streamable HTTP MCP servers automatically (never blocks startup if offline/missing). Example template (replace `<USER>` with your Windows path and remove servers you don't use):

```json
{
  "mcpServers": {
    "filesystem": {
      "command": "mcp-server-filesystem",
      "args": ["C:\\Users\\<USER>\\Documents\\ai-folder"]
    },
    "Parallel Search MCP": {
      "url": "https://mcp.parallel.ai/mcp"
    }
  }
}
```

---

## Running H.U.E.

### From Source
```powershell
Set-Location C:\code-projects\HUE\hue-ai
.\venv\Scripts\python.exe gui.py --control-on --web-ui
```

### From Packaged `HUE.exe`
Keep `HUE.exe` inside its `dist\HUE\` folder next to `_internal\`:

```powershell
.\dist\HUE\HUE.exe --control-on --web-ui
```

### CLI Flags
| Flag | Effect |
|---|---|
| `--web-ui` | Hides the Tkinter window and opens only the Jinja2 HUD (`http://127.0.0.1:11436`). Click **OG** in the HUD to restore Tkinter. |
| `--control-on` | Enables desktop Control mode on startup (press `Esc` or slam mouse to top-left corner to abort). |

### Environment Variable Overrides
`hue_paths.py` automatically searches up to 5 parent folders from `HUE.exe` (or `hue-ai/`) for `models\` and `voicelab\`. Override any location with:

| Variable | Purpose |
|---|---|
| `HUE_GGUF_DIR` | Folder containing your `.gguf` model (and optional `mmproj` file) |
| `HUE_MODELS_DIR` | Parent `models\` folder to scan for GGUF subfolders |
| `HUE_LLAMA_SERVER` | Full path to `llama-server.exe` |
| `HUE_LLAMA_VENDOR` | Optional directory with CUDA vendor DLLs for `llama-server.exe` |
| `HUE_VOICELAB_DIR` | Path to optional `voicelab\` TTS directory |
| `HUE_OLLAMA_EXE` | Full path to `ollama.exe` |
| `HUE_LLAMA_PORT` | Override `llama-server` port (default `11435`) |
| `HUE_WEBUI_PORT` | Override Web UI port (default `11436`) |
| `OLLAMA_HOST` | Override Ollama URL (default `http://127.0.0.1:11434`) |

---

## Rebuilding `HUE.exe`

```powershell
pip install pyinstaller
pyinstaller --noconfirm --clean --onedir --console --name HUE `
  --add-data "templates;templates" `
  --add-data "static;static" `
  --collect-all fastapi `
  --collect-all uvicorn `
  --collect-all jinja2 `
  --collect-all faster_whisper `
  --collect-all playwright `
  --collect-all comtypes `
  --collect-all sounddevice `
  --collect-all pycaw `
  --hidden-import send2trash `
  --hidden-import win32com.client `
  --hidden-import pythoncom `
  --hidden-import PIL.Image `
  --hidden-import PIL.ImageDraw `
  --hidden-import PIL.ImageFont `
  --hidden-import hue_paths `
  gui.py
```

---

## Features Summary

- **Dual UI:** Tkinter desktop window + offline FastAPI/Jinja2 HUD (`127.0.0.1:11436`) with SSE token streaming, live log drawer, VRAM readout, loading progress bar, and Mini Mode.
- **Voice & Vision:** `faster-whisper` STT with hands-free/barge-in, Chatterbox Nano GPU TTS with sentence chunking, live screen/webcam capture, and on-screen highlight ring overlay.
- **PC & Browser Control:** Volume/mute/brightness/power, Start Menu/Desktop/Steam game launching, window control, file ops (wildcard glob search + Recycle Bin delete with confirm), Word COM `.docx` drafting, timers/alarms/background watchers, Playwright DOM refs, and confirmation-gated `run_powershell`.
- **Memory & Search:** SQLite persistent chat history, smart memory with trust tiers, and offline FTS5 local file/note RAG.

Runtime files created beside `gui.py` / `HUE.exe` (ignored by git): `logs/`, `notes/`, `*.db`, `watchers.json`, `smart_memory.state`.

---

## Known Limitations

- **Not a trained computer-use model:** Local quantized models (`4B`/`9B`/`35B-A3B`) rely on tool shortcuts (`open_app`, `write_document`, `browser_ctl`, etc.) and UIA grounding rather than continuous live video-token control. Complex multi-step GUIs, popups, or logged-in chat sites (e.g. `chatgpt.com` via Playwright's blank browser context) can still stall or require manual intervention.
- **Hardware ceiling:** On an 8 GB VRAM laptop GPU, `35B-A3B IQ3_M` (`--cpu-moe`) runs text tool turns in roughly `1–10s` and vision steps in `9–15s`; heavy background RAM usage slows it down.
- **Voice files not bundled:** You must supply your own `>5s` reference `.wav` (e.g. `voicelab\male.wav`) and cache Chatterbox Nano weights once online before using offline TTS.
- **Optional cleanup before pushing:** Scratch scripts (`audition.py`, `audition2.py`, `voice_pocket.py`, `benchmark.py`) and local `mcp.json` paths can be removed or templated before publishing.
