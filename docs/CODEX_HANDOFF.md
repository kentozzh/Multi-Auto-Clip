# 部署文件清单

## 现用工作台

[启动脚本](../bin/maac.cmd)和[启动工具](../tools/maac.py)使用 `runtime/host13`。只要仍使用这套部署，就需要其解释器、引擎、模型和运行工具。旧环境的清理范围不包括正在使用的文件。

新版发布还需保留根目录的 `workbench/` 源码、host13 内的 `desk_ui_*` 发布包和原 `workbench/`。历史素材库位于 `runtime/desk-v1/masters`，与任务素材共用只读硬链接。

清理旧环境时可直接跳过整个 `runtime/host13`。以下路径均相对于该目录。

| 路径 | 现用用途 |
|---|---|
| `.cache/` | 工作台使用的 OCR、Whisper、VAD 和 CUDA 依赖，与项目根目录的同名目录分开 |
| `runtime/local-reference/source.json` | 启动工作台及加载模型配置 |
| `runtime/sample/inputs.json`、`reference/files.json`、`tools/host-packages.json` | 引擎启动时核对实例身份 |
| `runtime/service-*.out` | 启动工具从日志识别在运行的实例和端口 |

`runtime/host13/runtime/desk-v1` 存放工作台数据库、服务绑定、素材及交付。业务记录按实际需要管理。删除相关数据可能影响任务恢复、复查、下载和再次导出。

操作方法见[项目说明](../README-zh.md)。
