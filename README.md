# Multi-Auto-Clip

[Simplified Chinese](README-zh.md) · [Operations guide in Chinese](docs/operations.md)

Multi-Auto-Clip helps teams turn English-language drama series into short videos on Windows. Import the episodes once, produce story edits and two versions of each highlight, then review clips as they arrive and verify delivery in a single report.

[Quick start](#quick-start) · [Import options](#choose-an-import-method) · [15-episode example](#worked-example) · [Delivery and review](#verify-delivery-and-review-clips-offline) · [Batch automation](#preview-a-batch-with-mcp) · [Troubleshooting](#troubleshooting)

## What it does

| Output | What viewers see | Report `variant` |
| --- | --- | --- |
| Cross-episode edit | A short story cut from 2, 3, or 4 consecutive episodes. Each combination yields at most one clip. | `enhanced` |
| Standalone highlight | A standout scene selected from the series. The engine removes duplicates, reviews the cuts, and exports them in rank order. | `highlight` |
| Highlight plus full episode | The highlight plays first, followed by the entire episode in which it starts, from the beginning. | `prefixed` |

The workbench saves each format in a separate subfolder under `output/<title>/`. To locate a clip, find its `variant` in the [full-series report](#verify-delivery-and-review-clips-offline) and follow the `file` path relative to the report directory.

Both highlight versions use the same selections. Choose either version or export both for review. As each MP4 becomes available, you can play it at different speeds and add timestamped notes. The workbench tracks progress, elapsed time, and estimated model charges.

## Who it’s for

- **Content operations teams** can import several series from one Excel sheet and review episode order, output counts, and charges for each title.
- **Editors and reviewers** can shortlist recommended clips, compare similar scenes, and check delivered files against a report.
- **Automation teams** can use the local MCP service to scan folders, preview batch plans, start production, and investigate issues.

## Quick start

Start on a Windows x64 machine with `runtime/host13` already installed. **A Git clone alone cannot launch the workbench.** If the launcher reports `Missing host13 installation`, check the [deployment file list](docs/CODEX_HANDOFF.md#%E7%8E%B0%E7%94%A8%E5%B7%A5%E4%BD%9C%E5%8F%B0).

For a first launch, review the [local dependencies](#project-dependencies-and-local-setup). When you [move a complete installation](#portable-deployment-and-task-history), the launcher repairs Python paths automatically.

The workbench interface is in Simplified Chinese. Open PowerShell in the project root and run the following command.

```powershell
.\bin\maac.cmd web --port 8000
```

1. Open the [local workbench](http://127.0.0.1:8000/). It reads `DASHSCOPE_API_KEY` at startup. You can also open [local settings](http://127.0.0.1:8000/settings), select manual configuration, enter your Alibaba Cloud Model Studio API key, test the connection, then save and apply.
2. Wait for both engines to become ready. Start a new task, choose local video files, select consecutively numbered MP4 or MOV episodes, and enter the title and starting episode number.
3. Click the primary button below the file list to import and preview. Expand the episode list and check each filename, size, and duration. Review the file limit and disk space estimate. **This preview makes no paid model calls.**

Before starting production, make sure you can share the footage with Model Studio. Both CPU and GPU modes send proxy videos and prompts to the service and may incur charges. In the web interface, confirm the selected outputs and charges for each series, then start production.

### Choose an import method

| Input | How the workbench assigns episodes | What to check |
| --- | --- | --- |
| Local videos | Automatic sorting uses the last group of digits before the extension, then numbers the files from your chosen starting episode. | Use `1080p-EP01.mp4`. Both `EP01-1080p.mp4` and `EP02-1080p.mp4` would sort as 1080. Use the ↑ and ↓ arrows to adjust the order manually. |
| Direct links or TXT | Enter one public video URL per line. Numbering starts at your chosen episode and follows line order, skipping blank lines. | Use a different direct link for each episode in a series. Temporary links must stay valid until downloads finish. |
| Multi-series XLSX | The workbench groups rows by title and sorts each group by episode number, starting at its lowest number. | Use only the three columns below on the first worksheet. A gap or duplicate episode number causes the workbench to skip that series. |

To create a blank workbook with the exact headers the importer requires, run this PowerShell command from the project root. It creates `series.xlsx` and leaves any existing file of that name untouched.

```powershell
@'
import sys
sys.path.insert(0, "engines/a/src")
from auto_clip.media.episode_sheet import template

with open("series.xlsx", "xb") as workbook:
    workbook.write(template())
'@ | & '.\runtime\host13\runtime\python-a\Scripts\python3.exe' -EB -X utf8 -
```

**Keep row 1 unchanged.** The English labels below describe columns A through C. Enter the data starting in row 2 and replace the example URLs with direct video links. This creates two tasks starting at episodes 1 and 5 respectively. The workbook limits are 5 MiB on disk, 32 MiB uncompressed, and 10,000 data rows.

| A (series title) | B (episode number) | C (video URL) |
| --- | ---: | --- |
| Night Shift | 1 | `https://example.org/night/01.mp4` |
| Night Shift | 2 | `https://example.org/night/02.mp4` |
| Day Shift | 5 | `https://example.org/day/05.mp4` |
| Day Shift | 6 | `https://example.org/day/06.mp4` |

Check the episode list for each title. If a transfer stops, use the button on the missing episode’s row to supply the file with its original name or update its link. Verify and seal the task once all episodes have arrived. You can start one series and review its clips before confirming the others.

### Save production defaults

In local settings, choose the outputs, highlight target rule, and scheduling mode for new tasks. Save the defaults in your current browser. They apply to that workbench address and port. You can adjust pending tasks before confirmation. Confirmed tasks keep their settings.

- **Highlight target.** Choose the episode count, half the count rounded up, or a fixed positive integer. Half of 15 episodes gives 8 selections, up to 8 files for one version or 16 for both.
- **Automatic scheduling.** CPU mode runs the engines in sequence. When both engines are selected, GPU mode also runs them in sequence for two episodes. With three or more episodes and one highlight version, highlights start after the first story edit is ready. With all three outputs, GPU mode can stagger work across series. The next engine waits if resources are low.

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

**How much free space do you need?** Suppose the 15 episodes total 1.5 GB, none exceeds 180 seconds, and this is the only task on a single drive. Both highlight versions share one processing branch. Story edits use the other.

| Allocation | Reservation |
| --- | ---: |
| Source and working files | 1.5 GB × (2 + 2) = 6 GB |
| Story edits | 39 × 200 MB = 7.8 GB |
| Standalone highlights | 8 × 40 MB = 0.32 GB |
| Highlights plus full episodes | 8 × 180 MB = 1.44 GB |

Including the 10 GiB safety margin, the preview should show **24.5 GiB** of required free space. Longer episodes and overlapping series can increase the [reservation at dispatch](docs/operations.md#%E4%BA%A7%E5%87%BA%E7%B1%BB%E5%9E%8B%E9%AB%98%E5%85%89%E7%9B%AE%E6%A0%87%E6%9D%A1%E6%95%B0%E4%B8%8E%E7%A3%81%E7%9B%98%E9%A2%84%E7%95%99).

### Verify delivery and review clips offline

1. Filter clips by branch, attempt, or version during production. When the task finishes, recheck delivery and generate the full-series report. Note the returned `output/Night Shift/report-*.json` path. The report checks the latest attempt for each branch without copying the videos.
2. Open the JSON and confirm `series.title`, `id`, and `choice.max_files`. Each entry in `files` has a `file` path relative to the report directory, a size in `bytes`, and a `sha256` digest. Check `missing` alongside the branch status to distinguish unsuitable scenes, processing failures, and failed file checks.
3. For a manual review, replace the sample filename below with the full-series report you just generated. Run the commands from the project root. The tool checks report records, file sizes, and hashes, then prints the path to a `review-*.html` page beside the report.

```powershell
$report = '.\output\Night Shift\report-0123456789.json'
& '.\runtime\host13\runtime\python-a\Scripts\python3.exe' -EB -X utf8 -m workbench.review $report
```

Open the HTML file to check story continuity, subtitle timing, audio, and cuts. Add timestamped notes as needed. The page plays MP4s directly from the adjacent subfolders. **Export your review records as JSON before closing the page.** Reopening it starts a fresh review with every clip unchecked.

## What’s included

| Component | Entry points |
| --- | --- |
| Local web workbench and Windows launcher | [Workbench source](workbench/) · [Launch script](bin/maac.cmd) |
| Two editing engines | [Cross-episode editing](engines/a/src/auto_clip/) · [Series highlights](engines/b/clipper/) |
| Optional local MCP service | [Install the SDK, allow input folders, and connect a client](docs/operations.md#%E6%9C%AC%E6%9C%BA-mcp-%E6%89%B9%E9%87%8F%E5%89%AA%E8%BE%91) |
| Local verification tools | [CPU test with synthetic footage](tools/cpu_smoke.py) · [Workspace checks](tools/check_workspace.py) |

The Git repository excludes the `host13` runtime, local models, API keys, source media, and rendered clips.

### Preview a batch with MCP

Follow the [connection guide](docs/operations.md#%E5%AE%89%E8%A3%85%E4%B8%8E%E8%BF%9E%E6%8E%A5) to configure the SDK and an allowed input root. Arrange the files as `root/title/episode`. In your MCP client, call the tools below in order. Substitute your allowed folder and the `manifest_id` returned by the scan. This previews every story edit and both highlight versions with a target of half the episode count. It stops before production.

```text
get_system_status {}
scan_directory {"root":"C:\\Examples\\Media"}
get_manifest {"manifest_id":"<manifest_id>","view":"issues"}
preview_batch {"manifest_id":"<manifest_id>","defaults":{"mix":{"mode":"all"},"highlights":{"target":{"mode":"half"}}}}
```

Check `blockers` and any manifest issues, then review the titles and counts in the plan. To cap the number of story edits produced, use `produce_n`. Use `select_n` to shortlist clips after producing all combinations and budget for the full run. See the [examples for starting, tracking, and recovering batches](docs/operations.md#%E7%BB%99-agent-%E7%9A%84%E8%B0%83%E7%94%A8%E7%A4%BA%E4%BE%8B).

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
- **GPU mode** uses NVIDIA device 0. It requires a CUDA-compatible driver, a working `nvidia-smi`, cuBLAS 12 in `.cache/cuda-whisper/bin/`, and cuDNN 9 in engine A’s CTranslate2 package. A single branch requires at least 8 GiB of free RAM and 3 GiB of free VRAM. Overlapping branches require 12 GiB and 4.5 GiB respectively. See [load limits and hardware recommendations](docs/operations.md#%E7%A1%AC%E4%BB%B6%E8%A6%81%E6%B1%82%E4%B8%8E%E9%85%8D%E7%BD%AE%E9%80%89%E6%8B%A9).
- **Local ports.** Services listen only on `127.0.0.1`. The quick start uses port 8000 for the workbench and 8001 and 8002 for the engines. Omitting `--port` selects 8100–8102. Reserve three consecutive ports before the first launch.
- **Model Studio.** Allow HTTPS access to the Beijing endpoint at `https://dashscope.aliyuncs.com/compatible-mode/v1`. Set `DASHSCOPE_API_KEY` in the launch environment or enter the key in local settings. Windows encrypts a manually saved key under the current account. The connection test checks authentication against the model list. Production also requires access to the configured models and sufficient quota.
- **Optional MCP dependencies.** Only agent integrations need the SDK. Follow the [connection guide](docs/operations.md#%E5%AE%89%E8%A3%85%E4%B8%8E%E8%BF%9E%E6%8E%A5) to install the [pinned packages](tools/mcp-requirements.txt) in a separate `runtime/mcp-venv/` under the project root and allow access to specific local folders.

### Portable deployment and task history

1. Finish production and transfers at the original location. Resolve paused, queued, and unconfirmed tasks. Close MCP clients and run `.\bin\maac.cmd stop` to shut down the idle workbench. Closing the browser tab alone leaves the service running.
2. Copy the project together with `bin/`, `tools/`, `workbench/`, all of `runtime/host13/` (including the hidden `.cache/`), `output/`, and `runtime/mcp-venv/` if installed. Keep the original until you verify the copy. Run only one copy at a time.
3. Run `.\bin\maac.cmd web --port 8000` from the new root. The web and MCP launchers repair paths for both engines, OCR, and the installed MCP environment. To check and repair Python paths alone, run `.\bin\maac.cmd repair`. This does not start services or contact Model Studio.
4. Select the original CPU or GPU mode. Open a previous task, preview a clip, recheck delivery, and generate the full-series report. Keep `portable.json`, `bindings.json`, and the databases in each mode’s working directory. The workbench locates historical exports under the new root and preserves task records. Restore missing or damaged files from backup.

The workbench saves new bindings only after both engines are ready. Resolve unfinished production and uncertain submissions at the original location. Migration never resubmits clips. Switching computers or Windows accounts may require entering the API key again. Update any external PATH entries, MCP client commands, and allowed input folders in your [client configuration](docs/operations.md#%E5%AE%89%E8%A3%85%E4%B8%8E%E8%BF%9E%E6%8E%A5) as needed.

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

- **Media.** Import 1–200 episodes per series. Cross-episode edits require at least 2. The limits are 500 MB per episode and 50 GB per series. Use local videos, public direct links, a TXT file with one link per line, or a multi-series XLSX workbook. For XLSX files, use the [workbook template](#choose-an-import-method) and preserve the first row of the first worksheet.
- **Storage.** Use a local NTFS SSD with hard-link support if possible. The preview includes a 10 GiB safety margin. Once all branches finish, the workbench removes its copies of the episodes and retains detailed analysis for 30 days. **Keep the originals and back up your exports.** The workbench stores only one copy of each finished clip.
- **Automation.** Connect only trusted local MCP clients. Both `start_batch` and `start_series` start production directly and may incur charges. If the submission status is unclear, [check the original batch](docs/operations.md#%E8%BF%9B%E5%BA%A6%E4%BA%A4%E4%BB%98%E5%92%8C%E5%BC%82%E5%B8%B8) before submitting again.

### Troubleshooting

| Symptom | What to do |
| --- | --- |
| The start button is disabled | Verify and seal the import, select at least one engine, and confirm charges. Story edits need at least two episodes with distinct content. Highlights need a version and a positive integer target. |
| The task is waiting for resources | Run hardware detection again in local settings. Check free RAM, VRAM, current load, and disk space. Free resources and let the original task continue. |
| A task seems to have disappeared after closing the tab | Production continues in the background. Reopen the same workbench, search the task list by title, and check whether you used CPU or GPU mode. |
| Submission is unconfirmed | Keep the task and use the option to reconcile the original batch. MCP clients can pass the original `request_id` to `list_batches`. Resubmitting with a new ID or restarting production may incur duplicate charges. |
| A clip moved or failed verification | Restore the original file from backup at the relative path in the report. Recheck delivery and regenerate the report. If the workbench has removed the imported episodes, import them again before remaking a clip. |

## License and support

**Non-exclusive commercial source code license**. The repository provides neither full license terms nor a public support contact.

For startup or API key issues, see the [local configuration guide](docs/operations.md#%E6%9C%AC%E5%9C%B0%E9%85%8D%E7%BD%AE%E4%B8%8E%E7%BA%AF-cpu-%E5%85%BC%E5%AE%B9%E6%A8%A1%E5%BC%8F). To investigate missing clips, recheck delivery in the task details and consult the [file retention guide](docs/operations.md#%E6%9C%AC%E6%9C%BA%E8%87%AA%E5%8A%A8%E6%B8%85%E7%90%86).
