<p align="center">
  <img src="static/stream-archive-icon.svg" width="88" alt="Stream Archive Manager" />
</p>

<h1 align="center">Stream Archive Manager</h1>

<p align="center">
  A local Windows application for monitoring live channels, recording video and chat, and managing searchable VOD archives.
</p>

<p align="center">
  <img src="https://img.shields.io/badge/version-2.4.14-238636?style=for-the-badge" alt="Version 2.4.14" />
  <img src="https://img.shields.io/badge/platform-Windows%2011-0078D4?style=for-the-badge&logo=windows" alt="Windows 11" />
  <img src="https://img.shields.io/badge/Python-3.10%2B-3776AB?style=for-the-badge&logo=python&logoColor=white" alt="Python 3.10 or newer" />
  <img src="https://img.shields.io/badge/player-Chrome%20%2B%20HTML5-EA4335?style=for-the-badge&logo=googlechrome&logoColor=white" alt="Chrome and HTML5 Video" />
</p>

<p align="center">
  <a href="https://github.com/rellaxa/SAM-downloads/archive/refs/heads/main.zip"><strong>Download source ZIP</strong></a>
  ·
  <a href="CHANGELOG-EN.txt">Changelog</a>
</p>

---

## Overview

Stream Archive Manager (SAM) keeps track of live channels across **Twitch, Kick, VK Video Live, and W.TV**. When a channel goes live, SAM can record its video and chat in parallel, organize the session into an archive, and make the result available in its built-in browser player.

The application runs locally. Its Python backend handles monitoring, recording workers, archive management, and the HTTP API. The dashboard and player run in Google Chrome.

## Features

| Area | What it does |
| --- | --- |
| **Channel monitoring** | Monitor channels from all supported platforms, inspect live/offline states, and check stream details. |
| **Recording** | Record video and chat in parallel, with per-channel quality and automatic-recording settings. |
| **Live controls** | Start or stop a recording from the dashboard and track the active session. |
| **Archive library** | Browse completed recordings, search the archive list, open source folders, and play saved VODs. |
| **Remuxing** | Create MP4 files with FFmpeg stream copy. The video is not re-encoded. |
| **Merge** | Find recording parts that may belong to one stream and combine selected parts without re-encoding. |
| **Storyboard** | Generate thumbnail sheets for VOD preview and timeline navigation. Generation can be cancelled and its elapsed time is recorded. |
| **Chat playback** | Browse recorded chat alongside video, adjust synchronization, and inspect chat activity on the timeline. |
| **Storage monitor** | Check free and used space on the configured archive drive. |

### Supported platforms

- Twitch
- Kick
- VK Video Live
- W.TV

Channel monitoring is separate from the **Auto record** setting: enabling Auto controls whether SAM starts recording automatically when a channel goes live. It does not remove the channel from monitoring.

## Video player

SAM uses the installed **Google Chrome** browser and its native HTML5 Video pipeline for normal playback.

- **Saved VODs** are served locally over HTTP with byte-range support. Chrome can buffer parts of a file and seek without loading the entire recording into memory.
- **Live DVR** uses HLS.js and Media Source Extensions (MSE), with the video presented by the same HTML5 player.
- **Chat** is displayed alongside the video and supports manual synchronization.
- **Storyboard previews** provide thumbnails for recorded VODs when a storyboard is available.
- **Live DVR preview** is generated from byte ranges of the growing `video.ts` file by FFmpeg. Preview segments are cached and duplicate concurrent requests are coalesced; it does not rely on a hidden HLS decoder.
- **Timeline activity** visualizes chat message density without taking part in video seeking.

HLS.js is loaded from a public CDN when Live DVR is opened, so playback of Live DVR requires access to jsDelivr or unpkg.

## Storyboard generation

Storyboard generation prefers the **NVIDIA NVDEC + CUDA** path when the configured FFmpeg build and source codec support it.

- Timestamp-based FPS selection runs while frames remain in CUDA memory. CUDA downscaling and transfer to system memory happen only after the 2-second frames have been selected, avoiding full-stream frame downloads.
- If the CUDA filter path is unavailable, SAM falls back to NVDEC with CPU filters, then to software decoding.
- Filter and encoder thread counts are selected from the available logical CPU cores and capped at eight per stage.
- The selected processing mode is stored in `storyboard/index.json` and shown in the manager log.
- WebP is preferred; JPEG is used as a fallback when the configured FFmpeg build does not provide the WebP encoder.
- A running generation can be cancelled from the archive card. Queued work can also be removed before it starts.
- The manager log reports the selected hardware/software backend, decoder type, filter/encoder thread count, and elapsed generation time.
- The storyboard `index.json` stores processing details, source-file information, generation duration, and start/completion timestamps.
- For a diagnostic run, launch `Start-Storyboard-Benchmark.bat`. It measures decoder/encoder calls and adds per-filter timing for `fps`, `scale`, `pad`, and `tile`. The filter metrics and input/output frame counts are stored in `index.json`; the normal launcher does not enable debug logging.

Storyboard files are stored inside the corresponding archive folder:

```text
archive/
└── recording/
    └── storyboard/
        ├── index.json
        ├── 000001.webp
        ├── 000002.webp
        └── ...
```

## Merge and remux

SAM keeps video processing lossless where possible:

- **Remux** moves the existing compressed streams into an MP4 container using FFmpeg `-c copy`.
- **Merge** checks source parts with FFprobe, then joins compatible parts using FFmpeg stream copy.
- The original source recordings are not re-encoded as part of the merge operation.

Because these operations copy compressed packets instead of decoding and encoding the video, GPU video decoding does not accelerate the actual merge/remux step.

## Quick start

### Requirements

- Windows 11 x64
- 64-bit Python **3.10 or newer**
- Google Chrome
- FFmpeg and FFprobe for remuxing, merging, and storyboard generation
- Streamlink and Chat Downloader where required by the selected platform and features

External tool paths can be configured in **Settings**. The launcher checks for a suitable Python installation and starts the application.

### Install and run

**Option A: Download**

1. Download the [latest source ZIP](https://github.com/rellaxa/SAM-downloads/archive/refs/heads/main.zip).
2. Extract the archive to a folder.
3. Run `Start-Stream-Archive-Manager.bat`.

**Option B: Clone with Git**

```powershell
git clone https://github.com/rellaxa/SAM-downloads.git
cd SAM-downloads
.\Start-Stream-Archive-Manager.bat
```

### First launch

1. Open **Settings** and check the archive directory and paths to external tools.
2. Add channels from the **Channels** page.
3. Choose a stream quality for each channel.
4. Enable **Auto record** for channels that should start recording automatically, or use the **REC** control manually.
5. Open **Archives** to play, merge, remux, or generate storyboards for completed recordings.

The dashboard opens in a regular Chrome tab. Selecting Play opens the video player in a separate Chrome window.

## Project structure

| Path | Purpose |
| --- | --- |
| `app.py` | Python backend, local HTTP API, monitoring, recording and archive workers |
| `static/index.html` | Web dashboard |
| `static/SAM-VOD-Player-v30.html` | The single player file served by the local application |
| `Start-Stream-Archive-Manager.bat` | Windows launcher |
| `Start-Storyboard-Benchmark.bat` | Optional FFmpeg storyboard benchmark launcher |
| `VERSION.txt` | Application version |
| `CHANGELOG-EN.txt` | English version history |

The application version and the player filename/version are maintained independently.

## Playback notes

HTML5 Video relies on codecs supported by the installed version of Google Chrome and the Windows media components. H.264/MP4 is the primary playback path. HEVC and other formats may require additional Windows media extensions or browser support.

The Chrome/HTML5 player uses the standard browser media pipeline. There is no separate native video host or OpenGL surface to install and maintain.

## Contributing and issue reports

Bug reports are most useful when they include:

- The SAM version and Windows version.
- The platform and the affected channel or archive.
- Relevant entries from the **manager** log.
- The FFmpeg/FFprobe version and the configured executable paths, when the issue involves media processing.

Please remove access tokens, private URLs, and other sensitive information before posting logs.

---

<p align="center">
  <sub>Stream Archive Manager · Version 2.4.14</sub>
</p>
