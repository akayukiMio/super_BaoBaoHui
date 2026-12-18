#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""后台压缩处理线程（复用桌面版逻辑，把消息队列换成 emit 回调）。"""
from __future__ import annotations

import os
import shutil
import subprocess
import sys
import threading
import time
from collections import deque
from datetime import datetime
from pathlib import Path
from typing import Callable, List, Optional

from .consts import ALREADY_COMPRESSED_CODECS, ENCODERS
from .ffmpeg_helper import FFmpegHelper
from .history import load_processing_history, save_processing_history
from .logger import LogManager
from .models import CompressionSettings, VideoFile
from .recycle import send_to_recycle_bin

_NO_WINDOW = subprocess.CREATE_NO_WINDOW if sys.platform == "win32" else 0

Emit = Callable[[str, object], None]


class CompressionWorker:
    def __init__(self, emit: Emit):
        self.emit = emit
        self._stop_event = threading.Event()
        self._pause_event = threading.Event()
        self._pause_event.set()
        self._thread: Optional[threading.Thread] = None
        self.settings = CompressionSettings()
        self.files: List[VideoFile] = []
        self.source_dir: Optional[Path] = None

    @property
    def is_running(self) -> bool:
        return self._thread is not None and self._thread.is_alive()

    def start(self, files, settings, source_dir=None):
        self.files = files
        self.settings = settings
        self.source_dir = source_dir
        self._stop_event.clear()
        self._pause_event.set()
        self._thread = threading.Thread(target=self._run, daemon=True)
        self._thread.start()

    def stop(self):
        self._stop_event.set()
        self._pause_event.set()

    def pause(self):
        self._pause_event.clear()
        self._send("log", "[暂停] 处理已暂停")

    def resume(self):
        self._pause_event.set()
        self._send("log", "[恢复] 处理已继续")

    def _send(self, msg_type, data=None):
        try:
            self.emit(msg_type, data)
        except Exception:
            pass

    def _run(self):
        # 兜底：任何未捕获异常都不能让线程静默死掉（否则 is_processing 永远为真、队列卡死）
        try:
            self._run_inner()
        except Exception as e:
            import traceback
            try:
                crash_dir = LogManager.LOG_DIR / "崩溃日志"
                crash_dir.mkdir(parents=True, exist_ok=True)
                (crash_dir / f"crash_{datetime.now().strftime('%Y%m%d_%H%M%S')}.log").write_text(
                    traceback.format_exc(), encoding="utf-8")
            except Exception:
                pass
            self._send("log", f"[错误] 处理线程异常终止: {e}")
        finally:
            self._send("finished", None)

    def _run_inner(self):
        total = len(self.files)
        done_count = skipped_count = error_count = moved_count = 0
        total_original_size = total_compressed_size = 0
        start_time = time.time()
        total_bytes_all = sum(vf.size for vf in self.files)
        completed_bytes = 0

        logger = LogManager()
        enc_cfg = ENCODERS.get(self.settings.encoder, ENCODERS["libx265"])
        history = load_processing_history()
        header_lines = [
            f"开始时间   : {datetime.now().strftime('%Y-%m-%d %H:%M:%S')}",
            f"文件总数   : {total}",
            f"编码器     : {enc_cfg['label']}",
            f"质量值     : {enc_cfg['quality_param'].upper()} {self.settings.crf}",
            f"编码预设   : {self.settings.preset}",
            f"最大分辨率 : {self.settings.max_resolution}",
            f"音频码率   : {self.settings.audio_bitrate}",
            f"输出位置   : {self.settings.custom_output_dir + '（镜像源文件夹结构）' if self.settings.custom_output_dir else f'各源文件目录下的 {self.settings.output_subdir} 子文件夹'}",
        ]
        result_log_path, error_log_path, delete_log_path = logger.start_session(
            f"session_{datetime.now().strftime('%Y%m%d_%H%M%S')}", header_lines
        )
        self._send("log_session_paths", (result_log_path, error_log_path, delete_log_path))
        self._send("log", f"[开始] 共 {total} 个文件待处理")
        self._send("overall_progress", (0, total))

        for idx, vf in enumerate(self.files):
            if self._stop_event.is_set():
                self._send("log", "[中止] 用户中止了处理")
                break
            self._pause_event.wait()
            if self._stop_event.is_set():
                break

            self._send("current_file", (idx + 1, total, vf.path.name))

            if str(vf.path) in history:
                skipped_count += 1
                vf.status = "skipped"
                self._send("log", f"[跳过] {vf.path.name}  (已在处理历史中)")
                logger.write_result(
                    f"--- 文件 {idx + 1}/{total}  [跳过] ---\n"
                    f"  文件名    : {vf.path.name}\n"
                    f"  原因      : 已在处理历史记录中，无需重复处理\n\n"
                )
                self._send("file_status", (idx, vf.status))
                self._send("overall_progress", (idx + 1, total))
                completed_bytes += vf.size
                continue

            result = ""
            try:
                result = self._process_file(vf)
                if result == "done":
                    done_count += 1
                    total_original_size += vf.size
                    total_compressed_size += vf.output_size
                    ratio = (1 - vf.output_size / vf.size) * 100 if vf.size > 0 else 0
                    action = "，源已进回收站" if vf.source_action == "deleted" else (
                        "，已就地替换原文件" if vf.source_action == "replaced" else "")
                    self._send("log",
                        f"[完成] {vf.path.name}  "
                        f"{self._fmt_size(vf.size)} → {self._fmt_size(vf.output_size)}  "
                        f"({ratio:.1f}% 压缩率){action}")
                    logger.write_result(
                        f"--- 文件 {idx + 1}/{total}  [完成] ---\n"
                        f"  文件名    : {vf.path.name}\n"
                        f"  原始大小  : {self._fmt_size(vf.size)}  ({vf.size:,} 字节)\n"
                        f"  压缩后    : {self._fmt_size(vf.output_size)}  ({vf.output_size:,} 字节)\n"
                        f"  节省空间  : {self._fmt_size(vf.size - vf.output_size)}  (压缩率 {ratio:.1f}%)\n"
                        f"  编码耗时  : {self._fmt_time(vf.encode_seconds)}\n"
                        f"  源文件    : {'已移入回收站' if vf.source_action == 'deleted' else '保留'}\n\n"
                    )
                    history.add(str(vf.path))
                    save_processing_history(history)
                elif result == "moved":
                    moved_count += 1
                    self._send("log",
                        f"[归档原片] {vf.path.name}  没压动，源文件已搬到 {vf.archive_path}")
                    logger.write_result(
                        f"--- 文件 {idx + 1}/{total}  [原片归档] ---\n"
                        f"  文件名    : {vf.path.name}\n"
                        f"  原因      : 压缩产物不小于源，丢弃产物、保留原片\n"
                        f"  原片大小  : {self._fmt_size(vf.size)}\n"
                        f"  归档路径  : {vf.archive_path}\n\n"
                    )
                elif result == "skipped":
                    skipped_count += 1
                    if vf.error_msg:
                        self._send("log", f"[跳过] {vf.path.name}  {vf.error_msg}")
                        logger.write_result(
                            f"--- 文件 {idx + 1}/{total}  [跳过] ---\n"
                            f"  文件名    : {vf.path.name}\n  原因      : {vf.error_msg}\n\n"
                        )
                        history.add(str(vf.path))
                        save_processing_history(history)
                    else:
                        self._send("log", f"[跳过] {vf.path.name}  (已存在压缩版本)")
                        logger.write_result(
                            f"--- 文件 {idx + 1}/{total}  [跳过] ---\n"
                            f"  文件名    : {vf.path.name}\n  原因      : 输出文件已存在，未重复压缩\n\n"
                        )
                elif result == "error":
                    error_count += 1
                    self._send("log", f"[错误] {vf.path.name}  {vf.error_msg}")
                    self._log_error(logger, vf, idx, total)
            except Exception as e:
                error_count += 1
                vf.status = "error"
                vf.error_msg = str(e)
                self._send("log", f"[错误] {vf.path.name}  {e}")
                self._log_error(logger, vf, idx, total)

            self._send("file_status", (idx, vf.status))
            self._send("overall_progress", (idx + 1, total))

            if result in ("done", "skipped", "moved"):
                completed_bytes += vf.size
            elapsed = time.time() - start_time
            if elapsed > 3 and completed_bytes > 0:
                speed_bps = completed_bytes / elapsed
                remaining_bytes = total_bytes_all - completed_bytes
                eta_sec = remaining_bytes / speed_bps if speed_bps > 0 else 0
                self._send("speed_update", (speed_bps / (1024 * 1024), eta_sec, elapsed))

        elapsed = time.time() - start_time
        self._send("log", "")
        self._send("log", "=" * 50)
        self._send("log", f"[汇总] 处理完成！耗时 {self._fmt_time(elapsed)}")
        self._send("log", f"  成功: {done_count}  原片归档: {moved_count}  跳过: {skipped_count}  失败: {error_count}")
        summary_lines = [
            f"处理耗时   : {self._fmt_time(elapsed)}",
            f"成功       : {done_count} 个",
            f"原片归档   : {moved_count} 个",
            f"跳过       : {skipped_count} 个",
            f"失败       : {error_count} 个",
        ]
        if total_compressed_size > 0:
            saved = total_original_size - total_compressed_size
            ratio = (1 - total_compressed_size / total_original_size) * 100 if total_original_size > 0 else 0
            self._send("log",
                f"  原始大小: {self._fmt_size(total_original_size)}  "
                f"压缩后: {self._fmt_size(total_compressed_size)}  "
                f"节省: {self._fmt_size(saved)} ({ratio:.1f}%)")
            summary_lines.extend([
                f"原始总大小 : {self._fmt_size(total_original_size)}",
                f"压缩后大小 : {self._fmt_size(total_compressed_size)}",
                f"共节省空间 : {self._fmt_size(saved)}  (压缩率 {ratio:.1f}%)",
            ])
        logger.finish_session(summary_lines)

    def _log_error(self, logger, vf, idx, total):
        lines = [
            f"--- 文件 {idx + 1}/{total}  [错误] ---",
            f"  出错时间 : {datetime.now().strftime('%Y-%m-%d %H:%M:%S')}",
            f"  文件路径 : {vf.path}",
            f"  原因     : {vf.error_msg}",
        ]
        if vf.output_path:
            lines.append(f"  输出文件 : {vf.output_path}")
        if vf.error_detail:
            lines.append("  FFmpeg 输出片段:")
            for l in vf.error_detail.splitlines():
                lines.append(f"    {l}")
        lines.append("")
        logger.write_error("\n".join(lines))

    # ---------------- 源文件策略（交接工作流用） ----------------

    def _archive_target(self, src: Path) -> Path:
        """原片归档目标：与压缩产物同一套目录规则（平铺到 custom_output_dir）。"""
        if self.settings.custom_output_dir and self.source_dir:
            try:
                rel = src.parent.relative_to(self.source_dir)
            except ValueError:
                rel = Path("")
            base = Path(self.settings.custom_output_dir) / rel
        else:
            base = src.parent / self.settings.output_subdir
        base.mkdir(parents=True, exist_ok=True)
        target = base / src.name
        if target.exists() and target.stat().st_size != src.stat().st_size:
            stem, suffix = src.stem, src.suffix
            i = 2
            while (base / f"{stem} ({i}){suffix}").exists():
                i += 1
            target = base / f"{stem} ({i}){suffix}"
        return target

    def _archive_source(self, vf: VideoFile) -> bool:
        """把源文件搬到存储目录（跨盘：先写 .partial 再 os.replace，失败保留源）。"""
        if not self.settings.auto_archive_source:
            return False
        src = vf.path
        tmp = None
        try:
            if not src.exists():
                return False
            target = self._archive_target(src)
            if target.exists() and target.stat().st_size == src.stat().st_size:
                # 存储目录已有同大小副本：源是重复的，直接删
                if send_to_recycle_bin(str(src)):
                    vf.source_action = "deleted"
                    return True
                return False
            tmp = target.with_name(target.name + ".partial")
            shutil.copy2(str(src), str(tmp))
            if tmp.stat().st_size != src.stat().st_size:
                raise OSError("复制后大小不一致")
            os.replace(str(tmp), str(target))
            tmp = None
            if not send_to_recycle_bin(str(src)):
                # 删不掉源就回滚目标，避免出现两份
                try:
                    target.unlink()
                except OSError:
                    pass
                return False
            vf.archive_path = target
            vf.source_action = "moved"
            return True
        except Exception:
            if tmp is not None:
                try:
                    tmp.unlink()
                except OSError:
                    pass
            return False

    def _output_matches(self, vf: VideoFile, out: Path) -> bool:
        """产物有效性：非空 + 时长与源基本一致（无法探测时不阻断）。"""
        try:
            if not out.exists() or out.stat().st_size <= 0:
                return False
            d_src = vf.duration or FFmpegHelper.get_duration_from_probe(vf.path)
            d_out = FFmpegHelper.get_duration_from_probe(out)
            if d_src <= 1 or d_out <= 0:
                return True
            return abs(d_out - d_src) <= max(2.0, d_src * 0.01)
        except Exception:
            return False

    def _maybe_delete_source(self, vf: VideoFile) -> bool:
        """压缩成功且产物校验通过：把源文件移入回收站（可恢复）。"""
        if not self.settings.auto_delete_source:
            return False
        out = vf.output_path
        if not out or not self._output_matches(vf, out):
            return False
        try:
            if send_to_recycle_bin(str(vf.path)):
                vf.source_action = "deleted"
                return True
            self._send("log", f"[警告] 源文件移入回收站失败或超时，已保留原文件: {vf.path.name}")
        except Exception:
            pass
        return False

    def _process_file(self, vf: VideoFile) -> str:
        vf.status = "processing"
        self._send("file_status_update", vf.to_dict())

        in_place = bool(getattr(self.settings, "inplace", False))
        if in_place:
            # 就地压缩（beidewu 联动）：临时文件放源同目录（同卷 os.replace 原子替换），
            # 压小才替换原文件，最终位置/文件名不变；不进回收站、不搬存储目录
            output_dir = vf.path.parent
            output_path = output_dir / (vf.path.stem + ".compressing" + (vf.path.suffix or ".mp4"))
        elif self.settings.custom_output_dir and self.source_dir:
            rel_path = vf.path.parent.relative_to(self.source_dir)
            output_dir = Path(self.settings.custom_output_dir) / rel_path
            output_dir.mkdir(parents=True, exist_ok=True)
            output_path = output_dir / (vf.path.stem + ".mp4")
        else:
            output_dir = vf.path.parent / self.settings.output_subdir
            output_dir.mkdir(parents=True, exist_ok=True)
            output_path = output_dir / (vf.path.stem + ".mp4")

        if not in_place and output_path.exists() and output_path.stat().st_size > 0 and not self.settings.overwrite:
            vf.status = "skipped"
            vf.output_path = output_path
            vf.output_size = output_path.stat().st_size
            self._maybe_delete_source(vf)   # 产物已在存储目录：E: 里这份是重复下载
            return "skipped"

        if not self.settings.force_compress and vf.codec.lower() in ALREADY_COMPRESSED_CODECS:
            vf.status = "skipped"
            vf.error_msg = f"源文件已是 {vf.codec.upper()} 编码，无需重新压缩"
            if not in_place and self._archive_source(vf):
                vf.status = "moved"
                return "moved"
            return "skipped"

        duration = FFmpegHelper.get_duration_from_probe(vf.path)
        vf.duration = duration

        cmd = FFmpegHelper.build_compress_cmd(
            vf.path, output_path, self.settings, self.settings.overwrite,
            vf.width, vf.height
        )
        self._send("log", f"[编码] {vf.path.name}  (时长: {self._fmt_time(duration)})")

        encode_start = time.time()
        process = subprocess.Popen(
            cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
            text=True, encoding="utf-8", errors="replace", creationflags=_NO_WINDOW,
        )

        stderr_tail = deque(maxlen=15)
        last_progress_time = time.time()

        # 看门狗式 stderr 读取（实测坑：ffmpeg 退出后管道句柄可能被继承者持有、永不 EOF，
        # 直接 for-line 迭代会永久阻塞 → is_processing 永远为真、整条队列卡死，只能重启）。
        # 改由 daemon 子线程喂行，主循环带超时消费：
        #   ① 进程已死但 EOF 迟迟不来 → 宽限 10s 后强制断流；
        #   ② 进程活着但 180s 无任何输出 → 判定卡死，杀掉 ffmpeg；
        #   ③ 收尾 wait 也带超时，绝不无限等。
        import queue as _queue
        line_q: _queue.Queue = _queue.Queue()

        def _pump_stderr():
            try:
                for ln in process.stderr:
                    line_q.put(ln)
            except Exception:
                pass
            finally:
                line_q.put(None)   # EOF/异常哨兵

        threading.Thread(target=_pump_stderr, daemon=True, name="ffmpeg-stderr-pump").start()

        STALL_LIMIT = 180
        DEAD_EOF_GRACE = 10
        watchdog_killed = False
        eof = False
        last_line_time = time.time()
        while not eof:
            if self._stop_event.is_set():
                process.kill()
                vf.status = "error"
                vf.error_msg = "用户中止"
                vf.error_detail = "\n".join(stderr_tail)
                if output_path.exists():
                    try:
                        output_path.unlink()
                    except OSError:
                        pass
                return "error"
            try:
                item = line_q.get(timeout=2.0)
            except _queue.Empty:
                now = time.time()
                if process.poll() is not None and now - last_line_time > DEAD_EOF_GRACE:
                    break   # 进程已死、管道不关 → 句柄泄漏，断流进产物校验
                if now - last_line_time > STALL_LIMIT:
                    watchdog_killed = True
                    process.kill()
                    break   # 长期静默疑似 I/O 卡死，杀掉交给产物校验
                continue
            if item is None:
                break
            last_line_time = time.time()
            line = item
            stderr_tail.append(line.rstrip())

            # 注意：暂停不能阻塞这里的 stderr 读取。以前这里 wait() 会让 ffmpeg 写满管道后
            # 永久阻塞 → 进度停在 100% 但工人线程永远不结束。暂停只在“文件与文件之间”生效。

            if "time=" in line:
                try:
                    time_str = line.split("time=")[1].split()[0]
                    parts = time_str.split(":")
                    current_sec = (float(parts[0]) * 3600 + float(parts[1]) * 60 + float(parts[2]))
                    if duration > 0:
                        progress = min(current_sec / duration * 100, 99.9)
                        vf.progress = progress
                        now = time.time()
                        if now - last_progress_time > 0.3:
                            self._send("file_progress", progress)
                            last_progress_time = now
                except (IndexError, ValueError):
                    pass

        if watchdog_killed:
            self._send("log", f"[看门狗] {vf.path.name} ffmpeg 静默超 {STALL_LIMIT}s，已强制结束并校验产物")
        try:
            process.wait(timeout=15)
        except Exception:
            process.kill()
        vf.encode_seconds = time.time() - encode_start

        rc = process.returncode
        if rc is None:
            rc = process.poll()
        if rc != 0:
            # 异常退出/被看门狗杀：ffmpeg 正常完成但管道句柄泄漏的场景里产物其实是完整的，
            # 用产物校验（非空 + 时长吻合）救回，避免白压一遍；校验不过才判错
            if output_path.exists() and output_path.stat().st_size > 0 and self._output_matches(vf, output_path):
                self._send("log", f"[救回] {vf.path.name} ffmpeg 退出异常但产物校验通过，按完成处理")
            else:
                vf.status = "error"
                vf.error_msg = f"FFmpeg 返回码: {rc}" + ("（看门狗强制结束）" if watchdog_killed else "")
                vf.error_detail = "\n".join(stderr_tail)
                if output_path.exists():
                    try:
                        output_path.unlink()
                    except OSError:
                        pass
                return "error"

        if not output_path.exists() or output_path.stat().st_size == 0:
            vf.status = "error"
            vf.error_msg = "输出文件为空或不存在"
            vf.error_detail = "\n".join(stderr_tail)
            return "error"

        output_size = output_path.stat().st_size
        if output_size >= vf.size:
            vf.status = "skipped"
            vf.error_msg = f"压缩后反而变大 ({self._fmt_size(output_size)} > {self._fmt_size(vf.size)})，已丢弃产物"
            try:
                output_path.unlink()
            except OSError:
                pass
            if in_place:
                return "skipped"
            # 没压动：把源原片搬进存储目录，保证 E: 干净
            if self._archive_source(vf):
                vf.status = "moved"
                return "moved"
            return "skipped"

        if in_place:
            # 产物时长校验通过才替换原文件；校验/替换失败都保留原文件
            if not self._output_matches(vf, output_path):
                vf.status = "error"
                vf.error_msg = "压缩产物校验失败（时长不一致），已保留原文件"
                try:
                    output_path.unlink()
                except OSError:
                    pass
                return "error"
            try:
                os.replace(str(output_path), str(vf.path))
            except OSError as e:
                vf.status = "error"
                vf.error_msg = f"替换原文件失败: {e}"
                try:
                    output_path.unlink()
                except OSError:
                    pass
                return "error"
            vf.status = "done"
            vf.output_path = vf.path
            vf.output_size = output_size
            vf.progress = 100.0
            vf.source_action = "replaced"
            self._send("file_progress", 100.0)
            self._send("log", f"[就地替换] {vf.path.name} 已用压缩产物替换原文件")
            return "done"

        vf.status = "done"
        vf.output_path = output_path
        vf.output_size = output_size
        vf.progress = 100.0
        self._send("file_progress", 100.0)
        self._maybe_delete_source(vf)        # 产物有效才删源，删进回收站可恢复
        return "done"

    @staticmethod
    def _fmt_size(size_bytes: int) -> str:
        if size_bytes < 1024:
            return f"{size_bytes} B"
        elif size_bytes < 1024 * 1024:
            return f"{size_bytes / 1024:.1f} KB"
        elif size_bytes < 1024 * 1024 * 1024:
            return f"{size_bytes / (1024 * 1024):.1f} MB"
        else:
            return f"{size_bytes / (1024 * 1024 * 1024):.2f} GB"

    @staticmethod
    def _fmt_time(seconds: float) -> str:
        if seconds <= 0:
            return "--:--"
        if seconds < 60:
            return f"{seconds:.1f}秒"
        elif seconds < 3600:
            m, s = divmod(int(seconds), 60)
            return f"{m}分{s}秒"
        else:
            h, remainder = divmod(int(seconds), 3600)
            m, s = divmod(remainder, 60)
            return f"{h}时{m}分{s}秒"
