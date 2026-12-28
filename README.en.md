# Distributed-TTS-Bot

<div align="center">

![License](https://img.shields.io/badge/License-Apache_2.0-blue.svg)
![Python](https://img.shields.io/badge/Python-3.15-blue.svg)
![Docker](https://img.shields.io/badge/Docker-Ready-2496ED.svg)
![Discord](https://img.shields.io/badge/Discord-pycord-5865F2.svg)

**Next-Generation Distributed Compute & Ultra-Low-Latency Streaming TTS Bot for Discord**

[English Documentation](README.en.md) | [日本語ドキュメント (Japanese)](README.md) | [Technical Manual (MANUAL.md)](MANUAL.md)

</div>

---

## 📖 Overview

**Distributed-TTS-Bot** is an ultra-low-latency Japanese text-to-speech (TTS) Discord bot engineered for real-time natural voice playback in voice channels.

Designed to scale effortlessly from personal friend servers to massive community guilds, it features **distributed compute clustering**, **NAT-traversing volunteer worker nodes**, **dynamic bot slot scaling** for concurrent voice channels, and **high-availability (HA) master/slave failover** with split-brain protection.

This Project is made with the help of AI for my own purposes. So it might not be perfect.

```mermaid
graph TD
    User["Discord User<br>(Chat Message)"] --> Discord["Discord Gateway / VC"]
    Discord --> Bot["<b>Distributed-TTS-Bot (Manager)</b><br>・Ahead-of-Time 20ms Streaming<br>・Smart Chunking (30-char hard cap)<br>・Speculative Parallel Synthesis & Caching"]

    subgraph "Distributed Compute Worker Pool"
        LocalFast["Fast Local Engine<br>In-Memory Synthesis (Edge-TTS / Open JTalk)"]
        GPUWorker["Dedicated GPU Worker<br>AI Voice Synthesis (VOICEVOX / SHAREVOX / COEIROINK)"]
        WorkerVol["Volunteer Worker (Community PC)<br>Outbound WebSocket / Zero Open Ports"]
        Cloud["Cloud Fallback Engine<br>Azure / GCP / Edge-TTS"]
    end

    Bot -->|Instant Synthesis| LocalFast
    Bot -->|Cluster Inference| GPUWorker
    Bot -->|Matched Speaker UUID| WorkerVol
    Bot -.->|Latency Fallback| Cloud

    LocalFast --> Stream["20ms Opus Audio Frames<br>Real-time Stream"]
    GPUWorker --> Stream
    WorkerVol --> Stream
    Cloud --> Stream
    Stream --> Discord
```

> 📚 **Technical Specifications & Architecture Manual**
> For internal architecture details, NAT-traversing WebSocket protocols, dynamic bot pool scaling, database design, and HA failover procedures, please refer to the **[Technical Manual (MANUAL.md)](MANUAL.md)**.

---

## ✨ Key Features

### 1. ⚡ Ultra-Low-Latency & Speculative Streaming
- **Mecari × SudachiPy Hybrid Analysis & Fine-Grained Splitting**: Combines `google/mecari` with constrained `SudachiPy` analysis to preserve kanji orthography alongside accurate local reading hints, performing fine-grained mora chunking strictly along accent phrase boundaries (`^`) for distributed local engines (with a 30-character hard cap fallback).
- **Whole-Utterance Single Prosody Analysis & Parallel Synthesis**: Runs prosody estimation (`/audio_query` / `/v1/estimate_prosody`) once for the entire sentence, then slices and dispatches precomputed prosody with trimmed boundary silences across workers in parallel. If mora alignment diverges, it automatically rescues via `mecari`-derived AquesTalk kana (`is_kana=true`) or COEIROINK `prosodyDetail` (`prosody_kana_mode`: `fallback` / `always` / `off`), improving boundary pronunciation and reducing timeout-triggered cloud fallbacks.
- **Prosody-Signed Cache Isolation**: Encodes readings, accent nuclei, quantized F0 pitch contours, and boundary silence lengths into chunk cache keys so differing context intonations never collide with or pollute standalone caches while retaining 0ms cache hits for matching contexts.
- **20ms Frame Streaming**: Starts playing audio in the Discord voice channel the millisecond the first 20ms Opus frame arrives, completely eliminating initial playback buffering lag.

### 2. 🖥️ Distributed Compute & Volunteer Workers
- **NAT-Traversing Outbound WebSocket (WSS)**: Community members can contribute their gaming PCs or inference servers without opening router ports or exposing static IPs.
- **Smart Model Pinpoint Routing**: Automatically detects which speech models (e.g., specific COEIROINK characters or MYCOEIROINK UUIDs) each node owns, routing inference tasks exclusively to nodes that have the requested model ready.
- **Game-Friendly Low Resource Mode**: Features low process priority on Windows, automatic idle container sleep (releasing VRAM/RAM to the OS), and on-demand container waking.

### 3. 🎯 4-Tier Dynamic Routing & Per-Engine Customization
Automatically profiles connected worker hardware specs (GPU presence, RAMDisk resident models, storage bandwidth) and dispatches inference requests with minimal latency:
- **Tier 1: GPU + RAMDisk (Ultra-Fast / Default Top Priority)**: Zero disk I/O latency combined with dedicated GPU compute speed.
- **Tier 2: CPU + RAMDisk (High-Speed / GPU Conservation)**: RAMDisk-resident model inference on CPU, freeing up GPU compute for heavy workloads while providing instant response.
- **Tier 3: GPU + SSD (Medium-Speed / Large Models)**: Neural AI inference accelerated by GPU power with models stored on fast SSD.
- **Tier 4: CPU + SSD (Universal Fallback)**: General-purpose fallback inference across cluster nodes.
- **🎛️ Real-Time Dynamic Reordering in WebUI**: Administrators can reorder tiers using ▲/▼ buttons for each individual synthesis engine (COEIROINK, VOICEVOX, SHAREVOX, etc.) under the "Bot & Node Management" tab.


### 4. ☁️ Multi-Engine Cloud Fallback (Edge-TTS First)
- **Zero Configuration Required**: Works right out of the box using high-quality **Edge-TTS** and **Open JTalk** without needing proprietary GPU hardware or paid API keys.
- **Seamless Cloud Scalability**: Optional integration with Azure Cognitive Services Speech and Google Cloud Text-to-Speech.
- **Instant Fallback**: If a local GPU worker stalls or hits a network timeout, the request speculatively falls back to cloud TTS in parallel, ensuring conversations never stall.

### 5. 🛡️ High-Availability (HA) & Redundancy
- **Master/Slave Auto-Promotion**: Standby nodes monitor master health continuously and promote themselves automatically upon failure.
- **Split-Brain Mitigation**: Isolated master instances autonomously step down (`HTTP 410 Gone`) upon detecting a new active primary.

### 6. 🎛️ Comprehensive Web Management Dashboard
- Built-in responsive WebUI for guild settings, custom user dictionaries, live metrics, multi-bot pool scaling (Bots #1–#10), and one-click copyable worker setup commands.

### 8. ⚡ Modal Serverless GPU Integration & Measured-Speed Routing
- **Scale-to-Zero Co-located GPU Workers**: Connects with user/admin Modal accounts to auto-deploy VOICEVOX / COEIROINK / optional SHAREVOX into a single GPU-snapshot-enabled container (`\$0` when idle) with a monthly budget breaker (default `\$28`), 30-min hybrid Billing API sync, free `/tmp` NVMe caching, and RAM-Guard.
- **Measured-Speed GPU Routing**: Ranks GPU workers by recent median synthesis latency per text-length bucket, falling back to hardware power scores when samples are insufficient.
- **COEIROINK v2.15.1 CUDA 12.8 / Python 3.15**: Runs on Python 3.15 and CUDA 12.8 with compatibility guards for legacy Pascal GPUs.

### 7. 🚫 Robust NG Words & Streamer Incident Prevention (Moderation)
- **Real-Time Masking**: Instantly masks abusive, offensive, or sensitive terms into `＊＊＊` within milliseconds before synthesis.
- **Longest-Match Algorithm & Zero Overhead**: Scans terms ordered by length to prevent partial-match false positives. Fast in-memory caching ensures zero latency impact on speech.
- **Default Spam/Troll Preset**: Import standard moderation wordlists with a single click or command.
- **Dual Support (Slash Commands & WebUI)**: Full management available via Discord chat (`/ng add`, `/ng delete`, `/ng list`, `/ng preset`) and the web GUI dashboard.

---

## 🚀 Quick Start

### Prerequisites
- **Docker & Docker Compose** (Linux, macOS, or Windows WSL2 / Docker Desktop)
- **Discord Bot Token** (obtainable from the [Discord Developer Portal](https://discord.com/developers/applications))

### Installation Steps

```bash
# 1. Clone the repository
git clone https://github.com/Maximilian2022/Distributed-TTS-Bot.git
cd Distributed-TTS-Bot

# 2. Copy the environment configuration template
cp .env.example .env

# 3. Edit .env (configure your Discord Bot Token and WebUI admin password)
nano .env

# 4. Build and start the containers
docker compose up -d --build
```

Once started, open your web browser and navigate to `http://localhost:8088` (or your server's IP address) to access the management dashboard.

---

## 💬 Essential Discord Slash Commands

| Command | Description |
| :--- | :--- |
| `/join` | Summons the bot to your current voice channel |
| `/leave` | Disconnects the bot from the voice channel |
| `/skip` | Immediately skips the currently playing or preparing speech |
| `/voice` | Opens the interactive menu to select speakers, adjust speed, and tune pitch |
| `/userdict add\|delete\|list` | Manages your personal reading dictionary (applied with top priority to your messages) |
| `/dict add\|delete\|list` | Manages the guild-wide reading dictionary (admin / designated role) |
| `/ng add <word>` | Registers an NG word (automatically replaced with a censor beep) |
| `/ng delete <word>` | Removes a word from the NG word list |
| `/ng list` | Displays the server's registered NG words |
| `/ng preset` | Imports the default recommended troll/abuse protection preset |
| `/ignore list\|add\|delete\|set\|reset` | Configures prefixes (default `;`) to skip TTS playback |
| `/stt start\|stop\|status` | Real-time VC speech-to-text, multi-language translation, and game PC bridge |
| `/translate status\|set` | Configures automatic bidirectional text translation replies |
| `/disaster status\|test\|set` | Configures emergency earthquake/tsunami/weather voice alerts |
| `/info` | Displays supported engines, character terms of use, and attributions |
| `/help` | Displays a detailed list of all slash commands and usage tips |

---

## 🔄 Safe Zero-Downtime Update Guide

To keep Discord voice channels connected without interruption, an automated safe update script is included with **pre-downloading** and **HA failover guard**.

### Recommended: One-Liner or Script Execution (~2s Downtime)

```bash
# Run local script in repo (fastest & recommended)
./update.sh

# Or run via web one-liner
curl -sSL "https://<YOUR_DOMAIN>/update.sh" | sudo bash
```

### Safety Features
- ⚡ **Pre-Pulling (~2s Downtime)**: Pulls the latest Docker Hub image in the background *before* touching the running container, reducing switchover pause to ~2 seconds.
- 🛡️ **HA Split-Brain Guard**: Emits a maintenance signal (`data/.ha_updating`) so standby slave nodes gracefully delay failover decisions during master upgrades.
- 🤖 **Volunteer Worker Auto-Update**: Once master boots the new version, it automatically broadcasts an update signal to all connected volunteer workers via WebSocket, triggering immediate restart to latest code.
- 💾 **Automatic Database Backup**: Backs up SQLite databases and config files (`data/*.db`, `data/*.json`) into `data_backup/` before proceeding.

#### Command-Line Options:
```bash
./update.sh --build       # Build locally from Dockerfile instead of Docker Hub (uses prebuilt madpiero/ttsbot-mecari by default)
./update.sh --clean       # Prune obsolete dangling images after update
./update.sh --no-cache    # Completely discard build cache (use with --build)
```
> ℹ️ **Decoupled Mecari Artifact & Safe Fallback**: The main `Dockerfile` copies a compact ~42MB prebuilt image (`madpiero/ttsbot-mecari:20261214`) so builds complete in seconds. Passing `--build-arg ENABLE_MECARI=0` or building on non-`amd64` architectures automatically omits it and falls back cleanly to `SudachiPy`. Native rebuilds are isolated in `Dockerfile.mecari` (`.github/workflows/build-mecari.yml`).

---

## 🖥️ Connecting Worker Nodes

From the WebUI **"Bot & Node Management"** tab, you can easily copy one-liner scripts to expand your compute cluster:

### 1. Dedicated Inference Server Worker (Docker)
```powershell
# Windows (Docker Desktop / Administrator PowerShell)
irm "https://<YOUR_DOMAIN>/setup-worker.ps1" | iex
```
```bash
# Linux (Debian / Ubuntu / Docker)
curl -sSL "https://<YOUR_DOMAIN>/setup-worker.sh" | sudo bash
```

### 2. Volunteer Worker (Gaming PC / No Port Forwarding Required)
```powershell
# Windows Native GUI Launcher
$env:TTSBOT_SERVER_URL="wss://<YOUR_DOMAIN>/api/worker/ws"; $env:TTSBOT_WORKER_TOKEN="<YOUR_TOKEN>"; irm "https://<YOUR_DOMAIN>/volunteer/run_volunteer_gui.ps1" | iex
```

---

## 📜 License & Disclaimers

Distributed-TTS-Bot is open-source software licensed under the **[Apache License, Version 2.0](LICENSE)**.

For third-party software attributions, embedded voice models (MMDAgent Mei/Takumi), and voice engine (VOICEVOX, COEIROINK, SHAREVOX) character usage guidelines and disclaimers, please refer to **[NOTICE.md](NOTICE.md)**.

- [Technical Manual (MANUAL.md)](MANUAL.md)
- [Code of Conduct](CODE_OF_CONDUCT.en.md) ([日本語](CODE_OF_CONDUCT.md))
- [Contributing Guide](CONTRIBUTING.en.md) ([日本語](CONTRIBUTING.md))
- [Security Policy](SECURITY.en.md) ([日本語](SECURITY.md))
