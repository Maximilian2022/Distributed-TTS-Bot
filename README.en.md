# Distributed-TTS-Bot

<div align="center">

[![GitHub Release](https://img.shields.io/github/v/release/Maximilian2022/Distributed-TTS-Bot)](https://github.com/Maximilian2022/Distributed-TTS-Bot/releases)
[![Docker Pulls](https://img.shields.io/docker/pulls/madpiero/ttsbot)](https://hub.docker.com/r/madpiero/ttsbot)
![License](https://img.shields.io/badge/License-Apache_2.0-blue.svg)
![Python](https://img.shields.io/badge/Python-3.15-blue.svg)
![Docker](https://img.shields.io/badge/Docker-Ready-2496ED.svg)
![Discord](https://img.shields.io/badge/Discord-discord.py-5865F2.svg)

**Self-hosted Discord TTS Bot with distributed compute, voice cloning, and real-time speech-to-text**

[English Documentation](README.en.md) | [日本語ドキュメント (Japanese)](README.md) | [Technical Manual (MANUAL.md, Japanese)](MANUAL.md)

</div>

---

## 📖 Overview

**Distributed-TTS-Bot** is a self-hosted Japanese text-to-speech (TTS) bot for Discord, licensed under the Apache License 2.0.

It starts cleanly with GPU-free engines (**Edge-TTS** / **Open JTalk**) and scales optionally to distributed **VOICEVOX** / **COEIROINK (MYCOEIROINK)** / **SHAREVOX** workers, **Modal** serverless GPUs, watermarked **Irodori-TTS** voice cloning, **Hayamimi Live** real-time speech-to-text and translation, emergency weather/earthquake alerts, and master/standby high-availability (HA) operation.

### 🧩 Supported Engines

| Category | Engine | Highlights & Requirements |
| :--- | :--- | :--- |
| **No API Key / No GPU** | **Edge-TTS** / **Open JTalk** | Usable out of the box; also acts as an automatic fallback when local/worker engines stall |
| **Local / Distributed Inference** | **VOICEVOX** / **COEIROINK (MYCOEIROINK)** / **SHAREVOX** | Official and custom speakers with RAMDisk placement and parallel cluster dispatch |
| **Serverless GPU** | **Modal** (`VOICEVOX` / `COEIROINK` / optional `SHAREVOX`) | Scales to zero while idle, with GPU Memory Snapshots and monthly budget cutoff |
| **Voice Cloning** | **Irodori-TTS v5** + **SilentCipher** / **Chatterbox Multilingual** + **AudioSeal** | Consent-based voice collection, encrypted storage, and audio watermarking. Supported GPUs from the GTX 10 series onward (6 GB VRAM or more) and CPU (experimental) use Irodori-TTS; other GPUs use Chatterbox |
| **Cloud TTS APIs (Optional)** | **Azure Cognitive Services Speech** / **Google Cloud Text-to-Speech** | Optional multi-tier failover providers |
| **Speech-to-Text & Translation** | **Hayamimi Live** (`madpiero/hayamimi-cloud`) | Live captions, multi-language translation, game-PC bridge, and voice-clone overlap filtering |

```mermaid
graph TD
    User["Discord User (Text / Voice)"] --> Discord["Discord Gateway / VC"]
    Discord --> Bot["Distributed-TTS-Bot (Manager): Streaming / Chunking / Parallel Synthesis"]

    subgraph Pool["Worker Pool / Inference Backends"]
        LocalFast["Lightweight Engines (Edge-TTS / Open JTalk)"]
        GPUWorker["Distributed Workers (VOICEVOX / SHAREVOX / COEIROINK)"]
        WorkerVol["Volunteer Workers (Outbound WebSocket)"]
        ModalGPU["Modal Serverless GPU (Scale-to-Zero)"]
        VoiceClone["VoiceClone (Irodori-TTS / Chatterbox)"]
        Cloud["Cloud TTS (Azure / GCP / Edge-TTS)"]
    end

    Bot --> LocalFast
    Bot --> GPUWorker
    Bot --> WorkerVol
    Bot --> ModalGPU
    Bot --> VoiceClone
    Bot -.-> Cloud

    LocalFast --> Stream["20ms Opus Frame Streaming"]
    GPUWorker --> Stream
    WorkerVol --> Stream
    ModalGPU --> Stream
    VoiceClone --> Stream
    Cloud --> Stream
    Stream --> Discord

    Discord -->|"VC Audio Stream"| STT["Hayamimi Live STT (Captions / Translation)"]
    STT --> Bot
```

> 📚 **Technical Specifications & Architecture Manual**
> For internal architecture details, WebSocket communication protocols, dynamic bot pool scaling, database schema, and HA operations, please refer to the **[Technical Manual (MANUAL.md)](MANUAL.md)**.

---

## ✨ Key Features

### 1. Low-Latency Streaming & Prosody Analysis
- **Hybrid Morphological Analysis & Chunking**: Combines `google/mecari` with constrained `SudachiPy` analysis to preserve kanji orthography and reading accuracy while splitting utterances along accent phrase boundaries (`^`, targeting ~30 characters per chunk).
- **Single Whole-Utterance Prosody Pass & Parallel Dispatch**: Computes prosody once per utterance (`/audio_query` / `/v1/estimate_prosody`) and dispatches sliced intonation data with trimmed boundary silences to workers in parallel. When mora counts diverge, it falls back to `mecari`-derived kana (`is_kana=true`) or `prosodyDetail` (`prosody_kana_mode`: `fallback` / `always` / `off`).
- **Prosody-Signed Caching & Prewarm**: Includes readings, accent nuclei, quantized F0 pitch contours, and boundary silence lengths in chunk cache keys to avoid cross-context collisions across L1/L2 caches and speculative prewarming.
- **20ms Opus Streaming**: Begins playback as soon as the first chunk completes, reducing time-to-first-speech.

### 2. Personal Voice Cloning (Irodori-TTS / Chatterbox)
- **Consent-Based Sample Collection**: Supports opt-in automatic VC speech collection as well as explicit scripted recording via `/myvoice enroll`. Collection can be toggled or fully revoked and purged at any time.
- **Lexical-Overlap-Guarded Merging**: When Hayamimi Live captions are available, diverse audio clips (2–4 segments / 8–15s) are merged while filtering lexically redundant utterances. Up to 3 composite candidates are retained for comparison, switching, or manual merging in the WebUI.
- **Encryption, Watermarking & Access Control**: Reference audio and transcripts are encrypted with per-user keys (`AES-256-GCM`), and synthesized audio carries a watermark (`SilentCipher` or `AudioSeal`). Access defaults to the speaker only.
- **Sharing**: Only people chosen by the owner can use the voice. "Everyone in the server" becomes available after a server administrator allows it (off by default). Shared voices are listed under the owner's name, and the sender's name is read in the default voice before each message. Reporting tools are also provided.
- **Laughter for "笑" and "w"**: With the Irodori-TTS engine, "笑", "w" and "www" are spoken as laughter in the owner's cloned voice, guided by laughs found during auto-collection. Turn it off at any time with `/myvoice laugh`.
- **Speaking energy**: With the Irodori-TTS engine, the delivery is adjusted using words and symbols in each message. Select My Voice in the WebUI to pin it to high energy, cheerful, normal, or calm.
- **Custom Voices (off by default)**: Once the bot admin allows it, server administrators can register an audio file and offer that voice to members of the same server. A 20-180 second range of a YouTube video can also be imported. Register only voices you have permission or the right to use.
- **WebUI Deployment & Async Synthesis**: Deploys `madpiero/ttsbot-voice-clone` to workers from the WebUI (GPU recommended; in CPU mixed mode, workers without a GPU run on CPU, which is experimental and limited to 40 characters). Synthesis runs asynchronously so standard TTS queues remain unblocked.

### 3. Distributed Compute & Volunteer Workers
- **Outbound WebSocket Connectivity**: Supports both persistent LAN Docker workers and NAT-traversing volunteer worker PCs connecting over outbound WSS without router port forwarding.
- **Model-Aware Routing**: Detects speaker models held by each node (including COEIROINK / MYCOEIROINK models) and routes requests accordingly.
- **Low-Impact Operation**: Includes low process priority options on Windows and automatic idle container shutdown.

### 4. 4-Tier & Measured-Speed Routing
- **Hardware-Based Tiers**: Orders workers into 4 tiers by hardware and storage class, editable per engine (VOICEVOX, COEIROINK, SHAREVOX, etc.) from the WebUI:
  - Tier 1: GPU + RAMDisk
  - Tier 2: CPU + RAMDisk
  - Tier 3: GPU + SSD
  - Tier 4: CPU + SSD
- **Measured-Speed Selection**: Selects workers using recent median synthesis latency per text-length bucket, falling back to hardware scores when sample counts are insufficient.

### 5. Modal Serverless GPU Integration
- **Scale-to-Zero Deployment**: Connects with a Modal account to deploy VOICEVOX / COEIROINK / optional SHAREVOX in a GPU Memory Snapshot-enabled container that scales to zero when idle.
- **Cost & Lifecycle Controls**: Includes a configurable monthly budget cutoff (auto-breaker), periodic Billing API sync, ephemeral NVMe caching, memory guardrails, and idle auto-update.

### 6. Real-Time STT, Translation & Emergency Alerts
- **Hayamimi Live Integration (`/stt`)**: Provides live voice-channel captions, multi-language translation, and game-PC bridging. `madpiero/hayamimi-cloud` (standalone without a tunnel) can be deployed, stopped, and switched directly from the WebUI onto the master host or any worker.
- **Bidirectional Text Translation (`/translate`)**: Automatically translates foreign-language messages with reply and optional TTS playback.
- **Emergency Alerts (`/disaster`)**: Interrupts VC playback with earthquake, tsunami, and weather alerts configurable by intensity threshold, prefecture filter, and dedicated volume.

### 7. Multi-Tier Cloud Failover (Zero Config Start)
- **Ready Out of the Box**: Operates without GPUs or paid API keys via Edge-TTS and Open JTalk.
- **Automatic Fallback**: Falls back to configured cloud providers (Edge-TTS, Azure Speech, Google Cloud TTS) if local or worker nodes are overloaded, slow, or unreachable.

### 8. Dictionaries, Text Normalization & Moderation
- **Layered Dictionaries**: Combines server-wide dictionaries (`/dict`), higher-priority per-user dictionaries (`/userdict`), and an English-to-katakana reading dictionary.
- **Optional Reading Tutor**: With a Gemini API key, runs asynchronous background reading suggestions without delaying live speech.
- **Filtering & NG Words**: Supports skip prefixes (`/ignore`, default `;`), duplicate-message suppression, and NG-word masking/beep replacement (`/ng`, including preset imports).

### 9. Multi-Bot Pool & Auto-Join
- **Concurrent Multi-VC Scaling**: Dynamically assigns up to 10 bot slots under a single management instance for simultaneous playback across multiple voice channels.
- **External Webhooks**: External scripts can send text over HTTP to be read in a chosen voice channel ([specification, in Japanese](MANUAL.md#312-外部-webhook)).
- **Channel Automation**: Supports paired text/voice channel auto-join, join/leave announcements, and idle disconnect timeouts.

### 10. High-Availability (HA) & Monitoring
- **Master / Standby Slave Architecture**: Continuously checks primary health and promotes a standby node automatically upon failure.
- **Not Synchronized**: Voice-clone and custom-voice data is not copied to standby nodes. While a standby is active, those messages are read in the default voice.
- **Split-Brain Mitigation**: Uses maintenance signals (`data/.ha_updating`) and autonomous step-down (`HTTP 410 Gone`) to suppress duplicate active primaries.
- **Alerting & Logs**: Sends operational alerts via Discord DM (`/alert_test`) and aggregates worker logs.

### 11. WebUI Management Dashboard
- **Authentication**: Supports Discord OAuth2, one-tap app approval, magic links, and administrator password login.
- **Sections**:
  - **My Voice Settings**: Speaker, speed, pitch, volume, and My Voice clone
  - **Dictionaries & NG Words**: Server, personal, and shared dictionaries, and NG words
  - **Volunteer Participation**: Worker tokens and setup one-liners
  - **Server Management**: Bot settings (auto-join, reading, skip rules, translation, emergency alerts, permissions), voice sharing & custom voices, member voices, and webhooks
  - **System Control**: Status, logs, bots & redundancy, workers & load balancing (including Modal), voice clone, voice models, cache, and integrations & keys (including Hayamimi Live setup)

---

## 🚀 Quick Start

### Prerequisites
- **Docker & Docker Compose** (Linux, macOS, or Windows Docker Desktop)
- **Discord Bot Token** (from the [Discord Developer Portal](https://discord.com/developers/applications))

### Installation Steps

```bash
# 1. Clone the repository
git clone https://github.com/Maximilian2022/Distributed-TTS-Bot.git
cd Distributed-TTS-Bot

# 2. Create an environment file
cp .env.example .env

# 3. Edit .env (set your Discord Bot Token, admin password, etc.)
nano .env

# 4. Build and start the container
docker compose up -d --build
```

Once started, open `http://localhost:8088` (or your host IP/domain) in a browser to access the dashboard.

---

## 💬 Slash Commands

| Command | Description |
| :--- | :--- |
| `/join` | Connects to your current VC and binds the text channel for TTS |
| `/leave` | Disconnects from the voice channel and stops playback |
| `/skip` | Skips the currently playing utterance (posting just `；：` in chat cancels your own playing and queued messages; the word is configurable in the WebUI) |
| `/voice` | Configures your speaker, speed, pitch, and volume |
| `/volume` | Sets or checks your playback volume (0%–200%, default 80%) |
| `/myvoice consent\|status\|enroll\|candidates\|activate\|autocollect\|laugh\|delete\|report` | Manages voice-clone consent, status, enrollment, candidates, auto-collection, laughter, deletion, and reporting |
| `/userdict add\|delete\|list` | Manages your personal reading dictionary (prioritized for your messages) |
| `/dict add\|delete\|list` | Manages the guild-wide reading dictionary |
| `/ng add\|delete\|list\|preset` | Manages NG words (masking/beep replacement) and standard presets |
| `/ignore list\|add\|delete\|set\|reset` | Configures prefixes (default `;`) to skip TTS playback |
| `/stt start\|stop\|status` | Controls Hayamimi Live real-time captions, translation, and game-PC bridge |
| `/translate status\|set` | Configures automatic bidirectional translation replies |
| `/disaster status\|test\|set` | Configures and tests earthquake/tsunami/weather voice alerts |
| `/reload` | Hot-reloads `config.yaml` / `.env` (system administrator only) |
| `/alert_test` | Sends a test error-alert DM notification (bot administrator only) |
| `/info` | Shows supported engines, model terms of use, and attributions |
| `/help` | Displays all slash commands and usage notes |

---

## 🔄 Safe Update Procedure

An update script with image pre-pulling and HA failover guards is included to minimize service interruption.

```bash
# Run the local update script
./update.sh

# Or run the web-served script
curl -sSL "https://<YOUR_DOMAIN>/update.sh" | sudo bash
```

### Built-In Safeguards
- **Pre-Pulling**: Pulls the latest image from Docker Hub before touching the running container to shorten switchover downtime.
- **HA Failover Guard**: Writes a maintenance signal (`data/.ha_updating`) so standby nodes delay failover during updates.
- **Worker Auto-Update**: Notifies connected volunteer workers via WebSocket after the master updates.
- **Automatic Database Backup**: Copies SQLite databases and config files from `data/` into `data_backup/` before applying updates. The latest 10 backups are kept and older ones are deleted (change the number with, for example, `TTSBOT_BACKUP_KEEP=30 ./update.sh`; `0` keeps all). Voice-clone data (`data/voice_clone/`) is not included, so keep a separate copy.

```bash
./update.sh --build       # Build locally from Dockerfile (uses prebuilt madpiero/ttsbot-mecari by default)
./update.sh --clean       # Remove obsolete Docker images after updating
./update.sh --no-cache    # Build without cache (use with --build)
```

> ℹ️ **Decoupled Mecari Artifact & Fallback**: The main `Dockerfile` copies a prebuilt ~42MB image (`madpiero/ttsbot-mecari:20261227`). Passing `--build-arg ENABLE_MECARI=0` or building on non-`amd64` architectures skips it and falls back to `SudachiPy`. Native rebuilds are handled via `Dockerfile.mecari` (`.github/workflows/build-mecari.yml`).

---

## 🖥️ Connecting Worker Nodes

Setup one-liners for adding worker nodes can be copied from **System Control → Workers & Load Balancing** in the WebUI. They include your token, so use them exactly as shown there; the commands below only illustrate the format.

### 1. Dedicated Cluster Worker (Docker)
```powershell
# Windows (Docker Desktop / Administrator PowerShell)
$env:TTSBOT_WORKER_SECRET="<YOUR_TOKEN>"; irm "https://<YOUR_DOMAIN>/setup-worker.ps1" | iex
```
```bash
# Linux (Debian / Ubuntu / Docker)
curl -sSL "https://<YOUR_DOMAIN>/setup-worker.sh" | sudo bash -s -- --secret "<YOUR_TOKEN>"
```

### 2. Volunteer Worker (Personal PC / No Port Forwarding)
```powershell
# Windows GUI Launcher
$env:TTSBOT_SERVER_URL="wss://<YOUR_DOMAIN>/api/worker/ws"; $env:TTSBOT_WORKER_TOKEN="<YOUR_TOKEN>"; irm "https://<YOUR_DOMAIN>/volunteer/run_volunteer_gui.ps1" | iex
```

---

## 📜 License & Disclaimers

Distributed-TTS-Bot is licensed under the **[Apache License, Version 2.0](LICENSE)**.

For third-party library attributions, embedded voice models, and voice engine (VOICEVOX, COEIROINK, SHAREVOX, etc.) usage guidelines and disclaimers, please refer to **[NOTICE.md](NOTICE.md)**.

- [Technical Manual (MANUAL.md)](MANUAL.md)
- [Code of Conduct](CODE_OF_CONDUCT.en.md) ([日本語](CODE_OF_CONDUCT.md))
- [Contributing Guide](CONTRIBUTING.en.md) ([日本語](CONTRIBUTING.md))
- [Security Policy](SECURITY.en.md) ([日本語](SECURITY.md))
