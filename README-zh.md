# Multi-Auto-Clip

[英文版](README.md) · [操作与维护指南](docs/operations.md)

Multi-Auto-Clip 帮助英文短剧团队在 Windows 工作台上批量剪辑。导入一次整剧，就能制作跨集混剪和两版高光，边出片边审看，最后用一份报告核对交付。

## 产品功能

| 成片 | 剪辑方式 | 保存位置 |
| --- | --- | --- |
| 跨集混剪 | 从连续 2、3 或 4 集中选段，剪成一条剧情短片。每种组合最多交付一条 | `output/<剧名>/混剪/` |
| 独立高光 | 从全剧筛选精彩片段，去重、复核后按排名导出 | `output/<剧名>/高光/` |
| 高光接原片 | 先播放高光，再从头播放高光开始的那一整集 | `output/<剧名>/高光接原片/` |

两版高光共用选片结果。你可以只选其中一版，也可以同时导出两版，比较短片和接回整集的观看效果。每条 MP4 保存后即可预览、倍速播放和添加时间点备注。工作台同时显示制作进度、耗时和预估模型费用。

## 适用人群

- **短剧运营**可以用一张 Excel 地址表导入多部剧，在网页上逐剧核对集序、产量和费用。
- **剪辑与审片人员**可以查看推荐成片、对比相似片段，并通过报告核对交付文件。
- **自动化团队**可以通过本机 MCP 服务扫描目录、预览批量计划、启动制作和查询异常。

## 快速开始

以下步骤适用于已部署 `runtime/host13` 的 Windows x64 电脑。**只克隆源码无法启动工作台。** 如果启动器提示 `Missing host13 installation`，请先核对[现用部署所需文件](docs/CODEX_HANDOFF.md#现用工作台)。

首次使用请核对[项目依赖与本地环境](#项目依赖与本地环境)。已有完整部署可以[迁移到新目录](#便携部署与历史任务)，首次启动会自动修复 Python 路径。

在项目根目录打开 PowerShell，运行以下命令。

```powershell
.\bin\maac.cmd web --port 8000
```

1. 打开[剪辑工作台](http://127.0.0.1:8000/)。工作台默认读取启动时的环境变量 `DASHSCOPE_API_KEY`。也可以在[本地配置](http://127.0.0.1:8000/settings)选择「手动配置」，填入阿里云百炼 API Key，点击「测试连接」，再点击「保存并应用」。
2. 等待两个引擎就绪。点击「新建任务」→「本地视频」，选择连续编号的 MP4 或 MOV 文件，填写剧名和起始集号。
3. 点击「接收并预览」，展开「集序与母本」。核对每集的文件名、大小和时长，再查看预计文件上限和预留空间。**到这一步不会调用付费模型。**

开始制作前，请确认素材可以发送给百炼。CPU 和 GPU 版都会向百炼发送代理视频和提示词，可能产生模型费用。网页任务需要逐剧勾选「确认分支和费用」并点击「开始制作」。

## 完整示例

### 用 15 集制作全量混剪和两版高光

1. 准备 `EP01.mp4` 至 `EP15.mp4`，按快速开始导入。剧名填 `Night Shift`，起始集号填 `1`，确认预览覆盖第 1～15 集。
2. 在「选择制作方式」勾选「增强剧情剪辑」和「整剧高光」。将「目标条数」设为 `8`，同时勾选「独立高光」和「高光＋完整起始集」。
3. 提交前核对下表，确认磁盘空间充足。勾选「确认分支和费用」，点击「开始制作」。

| 预览项 | 应显示 | 计算方式 |
| --- | ---: | --- |
| A 组合 | 39 | 连续 2 集有 14 组，3 集有 13 组，4 集有 12 组 |
| B 文件上限 | 16 | 8 个高光片段，每个导出两版 |
| 文件上限 | 55 | 39 条混剪加 16 条高光 |

**55 是文件上限。** 如果某个组合没有合适片段，或通过复核的高光不足 8 个，实际交付会更少。

制作结束后点击「生成全剧报告」。打开 `output/Night Shift/report-*.json`，在 `files` 中查看通过核验的 MP4 路径和 SHA-256，在 `missing` 中检查未交付或未通过核验的项目。生成报告不会复制视频。

## 交付内容

| 组件 | 入口 |
| --- | --- |
| 本机网页工作台与 Windows 启动器 | [工作台源码](workbench/) · [启动命令](bin/maac.cmd) |
| 两套剪辑引擎 | [增强剧情剪辑](engines/a/src/auto_clip/) · [整剧高光](engines/b/clipper/) |
| 可选的本机 MCP 服务 | [安装独立 SDK、配置允许目录及连接客户端](docs/operations.md#本机-mcp-批量剪辑) |
| 本地验证工具 | [CPU 合成素材测试](tools/cpu_smoke.py) · [工作区检查](tools/check_workspace.py) |

Git 仓库不包含 `host13` 运行环境、本地模型、API Key、业务素材或成片。

## 使用要求与限制

### 项目依赖与本地环境

当前部署使用 Windows x64。请保留完整的 `runtime/host13/` 目录。下表中的路径均相对于该目录，版本号对应现用部署。

| 组件 | 版本与用途 | 本地位置 |
| --- | --- | --- |
| 启动器与基础解释器 | CPython 3.11.18 和 3.12.16，均为 x64。启动器使用 3.11 | `runtime/python311/`、`runtime/python312/` |
| 工作台与混剪引擎 A | Python 3.11，使用 FastAPI、PyAV、OpenCV、ONNX Runtime、faster-whisper 1.2.1 和 CTranslate2 4.9.0 | `runtime/python-a/` |
| 高光引擎 B | Python 3.12，使用 FastAPI、openpyxl 和 silero-vad-lite 0.4.0 | `runtime/python-b/` |
| 英文字幕识别 | 独立的 Python 3.11 环境，使用 PaddleOCR 2.10.0、PaddlePaddle 2.6.2（CPU）、检测与识别模型和英文词典 | `.cache/hive-ocr/` |
| 本地语音模型 | Whisper base.en 用于转写，Silero VAD 用于检测人声。引擎 B 另用随包提供的模型 | `.cache/models/faster-whisper-base.en/`、`.cache/models/silero_vad.onnx` |
| 媒体工具与字体 | FFmpeg 和 FFprobe 必须来自同一构建。Windows 需安装 Consolas 或 Arial | `tools/ffmpeg.exe`、`tools/ffprobe.exe` |
| 引擎配置 | 启动时读取模型配置并核对部署文件 | `runtime/local-reference/source.json`、`runtime/sample/inputs.json`、`reference/files.json`、`tools/host-packages.json` |

请分开维护 A、B 和 OCR 三个环境。参见[混剪依赖](engines/a/pyproject.toml)、[高光依赖](engines/b/pyproject.toml)、[各环境的包版本](tools/host-packages.json)和[模型与运行文件清单](phasezero/inventory.py)。仅安装 Python 包无法补齐模型、原生库和部署配置。

### 设备、网络与密钥

- **CPU 兼容版**可顺序制作全部三种成片，无需独显或 CUDA。仅做独立高光至少需要 4 GiB 空闲内存，含高光接原片时需要 6 GiB，任何包含混剪的任务都需要 8 GiB。
- **GPU 高性能版**使用 0 号 NVIDIA 显卡，需要支持 CUDA 的驱动、可用的 `nvidia-smi`、`.cache/cuda-whisper/bin/` 中的 cuBLAS 12 和引擎 A 的 CTranslate2 包内的 cuDNN 9。单路至少需要 8 GiB 空闲内存和 3 GiB 空闲显存，双路重叠时分别需要 12 GiB 和 4.5 GiB。详见[负载门槛与选机建议](docs/operations.md#硬件要求与配置选择)。
- **本机端口**仅监听 `127.0.0.1`。快速开始使用 8000，两个引擎依次使用 8001、8002。省略 `--port` 时使用 8100～8102。首次启动前请预留三个连续端口。
- **百炼服务**需要通过 HTTPS 访问 `https://dashscope.aliyuncs.com/compatible-mode/v1`（北京地域）。启动前设置进程可读取的 `DASHSCOPE_API_KEY`，或在「本地配置」中手动输入，由当前 Windows 账户加密保存。「测试连接」只验证模型列表接口的鉴权，实际制作还需相应模型权限和额度。
- **MCP 可选依赖**仅在使用 Agent 时安装。按[接入指南](docs/operations.md#安装与连接)使用[锁定版本清单](tools/mcp-requirements.txt)在项目根目录下的 `runtime/mcp-venv/` 独立安装 SDK，并配置允许读取的本地目录。

### 便携部署与历史任务

1. 在原位置完成制作和传输，处理暂停、排队或待核实的任务。退出 MCP 客户端，运行 `.\bin\maac.cmd stop` 让空闲工作台退出。仅关闭浏览器标签页不会停止后台服务。
2. 整体复制项目，保留 `bin/`、`tools/`、`workbench/`、完整的 `runtime/host13/`（含隐藏的 `.cache/`）、`output/` 和已安装的 `runtime/mcp-venv/`。保留原目录直到验收完成。不要同时运行两份副本。
3. 在新目录用 `.\bin\maac.cmd web --port 8000` 启动。网页和 MCP 启动器会按当前位置修复 A、B、OCR 及已安装的 MCP 虚拟环境。只检查和修复 Python 路径时可运行 `.\bin\maac.cmd repair`，无需启动服务或连接百炼。
4. 切回原来的 CPU 或 GPU 版本，在「剧集任务」打开一部旧剧，预览成片，点击「复查交付」并生成全剧报告。保留两版工作目录中的 `portable.json`、`bindings.json` 和数据库。工作台会按新目录定位历史成片，保留原任务记录。缺失或校验失败的文件需要从备份恢复。

迁移时，两套引擎就绪后才会保存新的绑定。遇到未结束的制作或待核实的批次，先回原环境处理。迁移不会自动重做成片。换 Windows 账户或电脑后可能需要重新输入百炼密钥。用户 PATH、外部 MCP 客户端命令和素材允许目录不会自动改写，请按需更新[客户端配置](docs/operations.md#安装与连接)。

### 启动前自检

在项目根目录运行以下 PowerShell 命令。检查不会启动制作或调用百炼。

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

四次 Python 检查应依次显示 `3.11.18`、`3.11.18`、`3.12.16`、`3.11.18`。两个媒体工具的首行版本号应一致，最后一项应返回 `True`。这些命令只检查解释器和媒体工具能否启动，以及配置文件是否存在。启动工作台后，还需确认两个引擎就绪。

如果提示 `No Python at`，先从新项目根目录运行 `.\bin\maac.cmd repair`，再重复自检。路径修复依赖随项目部署的解释器，无法补齐丢失的文件。直接运行虚拟环境中的程序会跳过启动器。

CPU 与 GPU 版分别保存任务历史，共用 `output/`。请在任务和传输结束后再切换设备。

### 素材与交付限制

- **素材**　每剧 1～200 集，混剪至少需要 2 集。每集最大 500 MB，每剧最大 50 GB。可导入本地视频、公网直链、逐行列出直链的 TXT 或多剧 XLSX。工作簿首张表的三列表头依次为 `短剧名`、`短剧集号`、`video_url`。
- **存储**　建议使用支持硬链接的本地 NTFS 固态硬盘。预览显示的空间需求已包含 10 GiB 安全余量。所有分支结束后，工作台会清理导入的原片副本，详细分析保留 30 天。**请另存原片并备份成片**，工作台没有第二份成片副本。
- **自动化**　仅向可信的本机客户端开放 MCP。`start_batch` 和 `start_series` 会直接开始制作，可能产生费用。提交结果不明时，请先[核对原批次](docs/operations.md#进度交付和异常)，避免重复提交。

## 许可与支持

**非独占商业源码许可**。仓库未附完整许可条款，也未列出公开支持联系方式。

遇到启动或密钥问题，请查阅[本地配置指南](docs/operations.md#本地配置与纯-cpu-兼容模式)。核对成片时，可在任务详情点击「复查交付」，再查看[报告与文件保留说明](docs/operations.md#本机自动清理)。
