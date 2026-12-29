# Multi-Auto-Clip

[Simplified Chinese](README-zh.md) · [Operations guide in Chinese](docs/operations.md)

Multi-Auto-Clip helps teams turn English-language drama series into short videos on Windows. Import the episodes once, produce story edits and two versions of each highlight, then review clips as they arrive and verify delivery in a single report.

## What it does

| Output | What viewers see | Save location |
| --- | --- | --- |
| Cross-episode edit | A short story cut from 2, 3, or 4 consecutive episodes. Each combination yields at most one clip. | `output/<title>/混剪/` |
| Standalone highlight | A standout scene selected from the series. The engine removes duplicates, reviews the cuts, and exports them in rank order. | `output/<title>/高光/` |
| Highlight plus full episode | The highlight plays first, followed by the entire episode in which it starts, from the beginning. | `output/<title>/高光接原片/` |

Both highlight versions use the same selections. Choose either version or export both for review. As each MP4 becomes available, you can play it at different speeds and add timestamped notes. The workbench tracks progress, elapsed time, and estimated model charges.

## Who it’s for

- **Content operations teams** can import several series from one Excel sheet and review episode order, output counts, and charges for each title.
- **Editors and reviewers** can shortlist recommended clips, compare similar scenes, and check delivered files against a report.
- **Automation teams** can use the local MCP service to scan folders, preview batch plans, start production, and investigate issues.

## Quick start

Start on a Windows x64 machine with `runtime/host13` already installed. **A Git clone alone cannot launch the workbench.** If the launcher reports `Missing host13 installation`, check the [deployment file list](docs/CODEX_HANDOFF.md#现用工作台).

For a first launch, review the [local dependencies](#project-dependencies-and-local-setup). When you [move a complete installation](#portable-deployment-and-task-history), the launcher repairs Python paths automatically.

The workbench interface is in Simplified Chinese. Open PowerShell in the project root and run the following command.

```powershell
.\bin\maac.cmd web --port 8000
```

1. Open the [local workbench](http://127.0.0.1:8000/). It reads `DASHSCOPE_API_KEY` at startup. You can also open [local settings](http://127.0.0.1:8000/settings), select manual configuration, enter your Alibaba Cloud Model Studio API key, test the connection, then save and apply.
2. Wait for both engines to become ready. Start a new task, choose local video files, select consecutively numbered MP4 or MOV episodes, and enter the title and starting episode number.
3. Click the primary button below the file list to import and preview. Expand the episode list and check each filename, size, and duration. Review the file limit and disk space estimate. **This preview makes no paid model calls.**

Before starting production, make sure you can share the footage with Model Studio. Both CPU and GPU modes send proxy videos and prompts to the service and may incur charges. In the web interface, confirm the selected outputs and charges for each series, then start production.

## Worked example

### Produce all story edits and both highlight versions from 15 episodes

1. Import `EP01.mp4` through `EP15.mp4` as described above. Enter `Night Shift` as the title and `1` as the starting episode. Check that the preview covers episodes 1–15.
2. Enable both editing engines. Set the highlight target to `8` and select both versions, standalone and highlight plus full episode.
3. Check the preview against the table below and confirm you have enough disk space. Acknowledge the selected outputs and charges, then start production.

| Preview metric | Expected value | Calculation |
| --- | ---: | --- |
| A combinations | 39 | 14 pairs, 13 groups of three, and 12 groups of four consecutive episodes |
| B file limit | 16 | 8 highlights in two versions each |
| Total file limit | 55 | 39 story edits plus 16 highlight files |

**55 is the upper limit.** You may receive fewer clips if a combination has no suitable scene or fewer than 8 highlights pass review.

When production finishes, generate the full-series report. Open `output/Night Shift/report-*.json` and look under `files` for verified MP4 paths and SHA-256 hashes. Check `missing` for undelivered items or failed checks. Generating the report does not duplicate the videos.

## What’s included

| Component | Entry points |
| --- | --- |
| Local web workbench and Windows launcher | [Workbench source](workbench/) · [Launch script](bin/maac.cmd) |
| Two editing engines | [Cross-episode editing](engines/a/src/auto_clip/) · [Series highlights](engines/b/clipper/) |
| Optional local MCP service | [Install the SDK, allow input folders, and connect a client](docs/operations.md#本机-mcp-批量剪辑) |
| Local verification tools | [CPU test with synthetic footage](tools/cpu_smoke.py) · [Workspace checks](tools/check_workspace.py) |

The Git repository excludes the `host13` runtime, local models, API keys, source media, and rendered clips.

## Requirements and limitations

### Project dependencies and local setup

The current deployment runs on Windows x64. Keep the complete `runtime/host13/` directory. All paths in the table are relative to that directory. Versions describe the deployed environment.

| Component | Versions and purpose | Local path |
| --- | --- | --- |
| Launcher and base interpreters | CPython 3.11.18 and 3.12.16, both x64. The launcher uses 3.11. | `runtime/python311/`, `runtime/python312/` |
| Workbench and story editing engine A | Python 3.11 with FastAPI, PyAV, OpenCV, ONNX Runtime, faster-whisper 1.2.1, and CTranslate2 4.9.0 | `runtime/python-a/` |
| Highlight engine B | Python 3.12 with FastAPI, openpyxl, and silero-vad-lite 0.4.0 | `runtime/python-b/` |
| English subtitle recognition | Separate Python 3.11 environment with PaddleOCR 2.10.0, PaddlePaddle 2.6.2 (CPU), detection and recognition models, and the English dictionary | `.cache/hive-ocr/` |
| Local speech models | Whisper base.en for transcription and Silero VAD for speech detection. Engine B uses its own bundled VAD model. | `.cache/models/faster-whisper-base.en/`, `.cache/models/silero_vad.onnx` |
| Media tools and fonts | FFmpeg and FFprobe from the same build. Windows needs either Consolas or Arial. | `tools/ffmpeg.exe`, `tools/ffprobe.exe` |
| Engine configuration | The launcher loads model settings and checks the deployment against its manifests. | `runtime/local-reference/source.json`, `runtime/sample/inputs.json`, `reference/files.json`, `tools/host-packages.json` |

Keep the A, B, and OCR environments separate. See the [engine A dependencies](engines/a/pyproject.toml), [engine B dependencies](engines/b/pyproject.toml), [package versions by environment](tools/host-packages.json), and [model and runtime file inventory](phasezero/inventory.py). Installing Python packages alone leaves out required models, native libraries, and deployment settings.

### Hardware, network, and API key

- **CPU mode** runs all three formats sequentially without a dedicated GPU or CUDA. Allow at least 4 GiB of free RAM for standalone highlights, 6 GiB when appending full episodes, and 8 GiB for any job that includes story edits.
- **GPU mode** uses NVIDIA device 0. It requires a CUDA-compatible driver, a working `nvidia-smi`, cuBLAS 12 in `.cache/cuda-whisper/bin/`, and cuDNN 9 in engine A’s CTranslate2 package. A single branch requires at least 8 GiB of free RAM and 3 GiB of free VRAM. Overlapping branches require 12 GiB and 4.5 GiB respectively. See [load limits and hardware recommendations](docs/operations.md#硬件要求与配置选择).
- **Local ports.** Services listen only on `127.0.0.1`. The quick start uses port 8000 for the workbench and 8001 and 8002 for the engines. Omitting `--port` selects 8100–8102. Reserve three consecutive ports before the first launch.
- **Model Studio.** Allow HTTPS access to the Beijing endpoint at `https://dashscope.aliyuncs.com/compatible-mode/v1`. Set `DASHSCOPE_API_KEY` in the launch environment or enter the key in local settings. Windows encrypts a manually saved key under the current account. The connection test checks authentication against the model list. Production also requires access to the configured models and sufficient quota.
- **Optional MCP dependencies.** Only agent integrations need the SDK. Follow the [connection guide](docs/operations.md#安装与连接) to install the [pinned packages](tools/mcp-requirements.txt) in a separate `runtime/mcp-venv/` under the project root and allow access to specific local folders.

### Portable deployment and task history

1. Finish production and transfers at the original location. Resolve paused, queued, and unconfirmed tasks. Close MCP clients and run `.\bin\maac.cmd stop` to shut down the idle workbench. Closing the browser tab alone leaves the service running.
2. Copy the project together with `bin/`, `tools/`, `workbench/`, all of `runtime/host13/` (including the hidden `.cache/`), `output/`, and `runtime/mcp-venv/` if installed. Keep the original until you verify the copy. Run only one copy at a time.
3. Run `.\bin\maac.cmd web --port 8000` from the new root. The web and MCP launchers repair paths for both engines, OCR, and the installed MCP environment. To check and repair Python paths alone, run `.\bin\maac.cmd repair`. This does not start services or contact Model Studio.
4. Select the original CPU or GPU mode. Open a previous task, preview a clip, recheck delivery, and generate the full-series report. Keep `portable.json`, `bindings.json`, and the databases in each mode’s working directory. The workbench locates historical exports under the new root and preserves task records. Restore missing or damaged files from backup.

The workbench saves new bindings only after both engines are ready. Resolve unfinished production and uncertain submissions at the original location. Migration never resubmits clips. Switching computers or Windows accounts may require entering the API key again. Update any external PATH entries, MCP client commands, and allowed input folders in your [client configuration](docs/operations.md#安装与连接) as needed.

### Preflight checks

Run these PowerShell commands from the project root. They do not start production or contact Model Studio.

```powershell
$root = '.\runtime\host13'
& "$root\runtime\python311\python.exe" -IB --version
& "$root\runtime\python-a\Scripts\python3.exe" -IB --version
& "$root\runtime\python-b\Scripts\python.exe" -IB --version
& "$root\.cache\hive-ocr\Scripts\python.exe" -IB --version
& "$root\tools\ffmpeg.exe" -version
& "$root\tools\ffprobe.exe" -version
Test-Path -LiteralPath "$root\runtime\local-reference\source.json" -PathType Leaf
```

Expect Python versions `3.11.18`, `3.11.18`, `3.12.16`, and `3.11.18`, in that order. The media tools should print matching build identifiers on their first lines. The last check should return `True`. These checks cover the executables and the presence of the configuration file. After launch, confirm that both engines are ready.

If you see `No Python at`, run `.\bin\maac.cmd repair` from the new root and repeat the checks. Repair needs the bundled interpreters and cannot replace missing files. Calling a virtual environment directly skips the launcher.

CPU and GPU modes keep separate task histories and share `output/`. Wait for all tasks and transfers to finish before switching modes.

### Media and delivery limits

- **Media.** Import 1–200 episodes per series. Cross-episode edits require at least 2. The limits are 500 MB per episode and 50 GB per series. Use local videos, public direct links, a TXT file with one link per line, or a multi-series XLSX workbook. The first worksheet requires these exact headers in order — `短剧名`, `短剧集号`, `video_url`.
- **Storage.** Use a local NTFS SSD with hard-link support if possible. The preview includes a 10 GiB safety margin. Once all branches finish, the workbench removes its copies of the episodes and retains detailed analysis for 30 days. **Keep the originals and back up your exports.** The workbench stores only one copy of each finished clip.
- **Automation.** Connect only trusted local MCP clients. Both `start_batch` and `start_series` start production directly and may incur charges. If the submission status is unclear, [check the original batch](docs/operations.md#进度交付和异常) before submitting again.

## License and support

**Non-exclusive commercial source code license**. The repository provides neither full license terms nor a public support contact.

For startup or API key issues, see the [local configuration guide](docs/operations.md#本地配置与纯-cpu-兼容模式). To investigate missing clips, recheck delivery in the task details and consult the [file retention guide](docs/operations.md#本机自动清理).
