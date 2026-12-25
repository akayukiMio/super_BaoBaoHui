# 视频批量压缩工具 (Video Batch Compressor)

基于 **FFmpeg + H.265/HEVC** 的视频批量压缩工具，用于把大量视频转码压缩以节省存储空间。
项目提供两种形态：**Tkinter 桌面版** 与 **本地网页版**（同一套核心逻辑）。

- 作者：akayukimio
- 版本：v1.3.0

## 功能概览
- CPU 编码 `libx265`、GPU 编码 `hevc_nvenc` / `av1_nvenc`（自动检测可用编码器）
- 质量(CRF/CQ)、编码速度预设、最大分辨率智能缩放、音频码率
- 输出到源目录子文件夹，或自定义输出目录（镜像源文件夹结构）
- 强制压缩高效编码源文件、覆盖已存在输出
- 扫描/多选文件、勾选/全选、进度与速度/ETA、暂停/恢复/停止
- 删除已压缩源文件（移入 Windows 回收站，可恢复）
- **外部交接队列**：其它本地工具（如 IwaraTimeSaver）可 `POST /api/handoff` 入队，
  串行压缩并自动清理/归档源文件（见下文「与外部工作流交接」）
- 结果/错误/删除会话日志（UTF-8 BOM），配置持久化，明暗主题

## 依赖
- Python 3.8+
- Node.js + npm（仅网页版构建前端时需要）
- FFmpeg（需在系统 PATH 中，GPU 编码需对应版本）

## 目录结构
```
video_compressor/
├── video_compressor.py         # 桌面版（Tkinter，单文件）
├── icon.ico
├── logs/                       # 运行期日志（已 gitignore）
├── .processing_history.json    # 处理历史（含本地绝对路径，已 gitignore，绝不入库）
├── handoff_queue.json          # 外部交接队列（运行期生成，已 gitignore）
└── web/
    ├── backend/                # FastAPI 本地后端
    │   ├── core/               # 复用核心逻辑：ffmpeg/worker/history/logger/recycle/fsbrowse/task_manager/handoff
    │   ├── main.py             # REST + WebSocket + 托管前端构建产物
    │   ├── requirements.txt
    │   └── .venv/              # 后端虚拟环境（已 gitignore）
    ├── frontend/               # React + TypeScript + Vite + Tailwind + shadcn 风格
    │   └── src/
    ├── run_web.py              # 生产模式启动（单进程、无控制台窗口；--no-browser 只起后端）
    ├── stop_web.py             # 停止生产服务
    ├── run_dev.py              # 开发模式启动（后端 + vite，两个进程）
    ├── stop_dev.py             # 停止开发服务
    └── make_shortcut.py        # 生成桌面快捷方式（路径自动推导）
```

## 桌面版
```
python video_compressor.py
```

## 网页版（推荐：生产模式，无命令行窗口）
首次准备后端环境：
```
cd web/backend
python -m venv .venv
.venv\Scripts\python -m pip install -r requirements.txt
```
构建前端（改过前端代码后需重跑）：
```
cd web/frontend
npm install
npm run build
```
启动：双击桌面快捷方式，或
```
python web/run_web.py        # 后台隐藏启动 + 自动打开浏览器 http://127.0.0.1:8765
python web/stop_web.py       # 停止
```
生成/更新桌面快捷方式：
```
python web/make_shortcut.py
```

### 开发模式（热更新，会占用两个终端窗口）
```
python web/run_dev.py        # 后端 8765 + 前端 vite 5173（/api、/ws 由 vite 代理）
python web/stop_dev.py
```

## 与外部工作流交接（handoff）

给本地自动化工具（目前是 IwaraTimeSaver）用的入口：投递一个文件，压缩器自己排队、串行压完，
并按策略清理/归档源文件。接口只监听 `127.0.0.1`，**仅网页版后端提供**（桌面版不受影响）。

```http
POST /api/handoff
{ "job_id": "视频ID", "paths": ["E:\\...\\xxx.mp4"], "source_dir": "E:\\...\\out", "size": 12345678 }

202 {"ok":true,"job_id":"...","state":"queued","position":1}
409 {"ok":false,"reason":"duplicate_active_job"}   // 同 job/路径已在队列或运行中
```

- `GET /api/handoff`：队列快照（含每个 job 的逐文件结果）
- `GET /api/handoff/{job_id}`：单个 job
- `POST /api/handoff/{job_id}/cancel`：取消排队中的 job
- 队列持久化在 `handoff_queue.json`，进程重启后未完成的 job 会继续
- 单 worker：手动会话在跑时，交接任务排队等待，不会并发抢 GPU
- 交接任务使用**当前保存的压缩配置**（`~/.video_compressor/compressor_config.json`）

交接任务会**自动开启**下面两个开关（手动会话保持原行为）：

| 结果 | 产物 | 源文件 |
|---|---|---|
| 压缩后更小 | 留在输出目录 | 移入回收站（删前用 ffprobe 校验产物时长） |
| 压缩后更大 | 丢弃 | 搬到输出目录（平铺；跨盘先写 `.partial` 再替换） |
| 源已是 HEVC/AV1/VP9（未开强制压缩） | 无 | 搬到输出目录 |
| 产物已存在且有效 | 保留 | 移入回收站（视为重复下载） |
| FFmpeg 出错 | 清理残留 | 保留原位置，等重试 |

`python web/run_web.py --no-browser` 供外部工具代拉起：只启动后端，不打开浏览器。

### 就地压缩模式（`inplace`，供下载工具"下载完成即压缩"）

`POST /api/handoff` 的 `settings_override` 可带 `{"inplace": true}`：

- 不写自定义输出目录、不删源、不归档；在**源文件同目录**写 `<name>.compressing.mp4` 临时文件；
- 编码完成且 ffprobe 时长校验通过、体积变小时才 `os.replace` 覆盖原文件（位置/文件名不变）；
- 压不小 / 校验失败 / 出错时：保留原文件、清掉临时文件；
- 该模式下强制 `auto_delete_source=false`、`auto_archive_source=false`、`overwrite=true`。

适合"先把完整原片下载到本地，再交压缩器就地替换"的下载工具联动（下载与压缩可并行，
但压缩的是已经完整的文件，不是流式边下边压）。

其它稳定性改动：

- Windows 回收站 `SHFileOperationW` 偶发卡死在 combase 初始化（表现为进度 100% 不动、整个队列堵死）：
  现在放到独立 daemon 线程并显式 STA `CoInitializeEx`，调用方带 20 秒超时，超时按失败处理（源文件保留），
  worker 不再被拖死。
- 交接消费者 30 分钟看门狗触发强制停止后，会复位 `is_processing`，避免僵尸任务永久堵队列。
- **交接队列保留策略修复**（2026-12-25）：队列只保留最近 200 条已完成记录，旧实现 `self.jobs = active + done`
  会把排队/运行中的任务移到列表前面，下一轮裁剪又按列表顺序把它们当"最旧"丢掉——被丢的任务虽然实际已压完，
  外部工具轮询 `/api/handoff/<job_id>` 却永远 404，会卡在等待（实测：beidewu 卡在「已完成 18/21，剩余 3」）。
  现在保持队列原始顺序，只按 `finished_at` 丢弃最旧的已完成记录，`queued`/`running` 永不裁剪。

## 安全说明
- 服务仅监听 `127.0.0.1`，不暴露到局域网。
- `.processing_history.json`、`handoff_queue.json`、`logs/`、`.venv/`、`node_modules/`、`dist/`、`web/.run/` 均已 `.gitignore` 排除，不会入库。

## 版本与维护
- 语义化版本标签（如 `v1.3.0`）。
- 回退到桌面版基线：`git checkout desktop-baseline`。
- 日常同步：`git add -A && git commit -m "..." && git push`。
