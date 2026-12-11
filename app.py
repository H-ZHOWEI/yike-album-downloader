# -*- coding: utf-8 -*-
"""一刻相册批量下载器 - 图形界面。"""
from __future__ import annotations

import os
import subprocess
import sys
import threading
import time
import tkinter as tk
import traceback
from pathlib import Path
from tkinter import filedialog, messagebox, ttk

import core
import updater
from core import Database, DownloadEngine, EngineStats, YikeError, human_size

APP_TITLE = f"一刻相册批量下载器 v{updater.LOCAL_VERSION}"


def human_time(seconds: float) -> str:
    """把秒数格式化成易读的时长。"""
    seconds = int(seconds)
    if seconds < 0:
        return "--"
    if seconds < 60:
        return f"{seconds} 秒"
    if seconds < 3600:
        return f"{seconds // 60} 分 {seconds % 60} 秒"
    if seconds < 86400:
        return f"{seconds // 3600} 小时 {seconds % 3600 // 60} 分"
    return f"{seconds // 86400} 天 {seconds % 86400 // 3600} 小时"


class App:
    def __init__(self, root: tk.Tk):
        self.root = root
        self.root.title(APP_TITLE)
        self.root.geometry("1120x780")
        self.root.minsize(960, 700)
        self.cfg = core.load_config()
        # 两个来源各自独立任务库，避免清单跳过逻辑互相污染
        self.db_yike = Database()
        self.db_netdisk = Database(core.APP_DIR / "tasks_netdisk.db")
        self.db_albums: dict[str, Database] = {}
        self.album_map: dict[str, dict] = {}
        self.db = self.db_yike
        self.engine: DownloadEngine | None = None
        self.manifest_stop = threading.Event()
        self.update_stop = threading.Event()
        self.skipped_version: str | None = None
        self.current_batch_id: str = ""
        self._last_written = 0
        self._last_time = 0.0
        self._speed = 0.0
        self._stats_loop_started = False
        self._build_ui()
        self._apply_config_to_ui()
        self._refresh_stats()
        self.root.after(600, self._silent_update_check)
        self.root.protocol("WM_DELETE_WINDOW", self._on_close)

    # ---------------------------------------------------------------- UI --

    def _build_ui(self) -> None:
        style = ttk.Style()
        try:
            style.theme_use("clam")
        except Exception:
            pass

        # 顶部常驻抬头
        header = ttk.Frame(self.root, padding=(12, 8))
        header.pack(fill="x")
        ttk.Label(header, text=APP_TITLE, font=("Microsoft YaHei UI", 14, "bold")).pack(side="left")
        self.var_online = tk.StringVar(value="线上版本：检查中…")
        ttk.Label(header, textvariable=self.var_online, foreground="#555").pack(side="left", padx=16)
        ttk.Button(header, text="检查更新", command=self.on_check_update, width=10).pack(side="right")
        ttk.Button(header, text="使用说明", command=self.on_help, width=10).pack(side="right", padx=6)

        # 非模态更新横幅
        self.banner = ttk.Frame(self.root, padding=(12, 8))
        self.banner_var = tk.StringVar()
        self.banner_label = ttk.Label(self.banner, textvariable=self.banner_var, foreground="#8a4b00")
        self.banner_label.pack(side="left")
        ttk.Button(self.banner, text="立即更新", command=self.on_apply_update, width=10).pack(side="right", padx=4)
        ttk.Button(self.banner, text="跳过此版本", command=self.on_skip_update, width=12).pack(side="right", padx=4)
        ttk.Button(self.banner, text="稍后再说", command=self.on_hide_banner, width=10).pack(side="right", padx=4)
        self.banner.pack(fill="x")
        self.banner.pack_forget()

        # 非模态自动关机横幅
        self.shutdown_banner = ttk.Frame(self.root, padding=(12, 8))
        self.var_shutdown = tk.StringVar()
        ttk.Label(self.shutdown_banner, textvariable=self.var_shutdown,
                  foreground="#a01515", font=("Microsoft YaHei UI", 10, "bold")).pack(side="left")
        ttk.Button(self.shutdown_banner, text="取消关机（电脑今晚不用关）",
                   command=self.on_cancel_shutdown, width=22).pack(side="right", padx=4)
        self.shutdown_banner.pack(fill="x")
        self.shutdown_banner.pack_forget()

        self.main_frame = ttk.Frame(self.root, padding=(12, 4, 12, 8))
        self.main_frame.pack(fill="both", expand=True)

        # 登录区
        login = ttk.LabelFrame(self.main_frame, text="1. 登录", padding=10)
        login.pack(fill="x", pady=(0, 8))
        self.var_login = tk.StringVar(value="未登录")
        self.lbl_login = ttk.Label(login, textvariable=self.var_login, foreground="#a00")
        self.lbl_login.pack(side="left")
        ttk.Button(login, text="扫码登录", command=self.on_login, width=12).pack(side="right", padx=4)
        ttk.Button(login, text="手动粘贴 Cookie", command=self.on_manual_cookie, width=16).pack(side="right", padx=4)
        ttk.Button(login, text="清除登录", command=self.on_clear_cookie, width=10).pack(side="right", padx=4)

        # 配置区
        cfgf = ttk.LabelFrame(self.main_frame, text="2. 下载设置", padding=10)
        cfgf.pack(fill="x", pady=(0, 8))
        self.var_dir = tk.StringVar()
        ttk.Label(cfgf, text="保存到：").grid(row=0, column=0, sticky="w")
        ttk.Entry(cfgf, textvariable=self.var_dir, width=64).grid(row=0, column=1, columnspan=4, sticky="ew", padx=4)
        ttk.Button(cfgf, text="浏览…", command=self.on_browse, width=8).grid(row=0, column=5, padx=4)

        ttk.Label(cfgf, text="并发线程：").grid(row=1, column=0, sticky="w", pady=(8, 0))
        self.var_conc = tk.IntVar(value=8)
        ttk.Spinbox(cfgf, from_=1, to=32, textvariable=self.var_conc, width=6).grid(row=1, column=1, sticky="w", pady=(8, 0), padx=4)
        ttk.Label(cfgf, text="整理方式：").grid(row=1, column=2, sticky="w", pady=(8, 0), padx=(12, 0))
        self.var_org = tk.StringVar(value="年月")
        ttk.Combobox(cfgf, textvariable=self.var_org, values=["年月", "日期", "不分类"], state="readonly", width=10).grid(row=1, column=3, sticky="w", pady=(8, 0), padx=4)
        ttk.Label(cfgf, text="下载范围：").grid(row=1, column=4, sticky="w", pady=(8, 0), padx=(12, 0))
        self.var_scope = tk.StringVar(value="全部")
        ttk.Combobox(cfgf, textvariable=self.var_scope, values=["全部", "仅照片", "仅视频"], state="readonly", width=10).grid(row=1, column=5, sticky="w", pady=(8, 0), padx=4)

        self.var_md5 = tk.BooleanVar(value=False)
        ttk.Checkbutton(cfgf, text="下载后校验 MD5（更慢，但更保险）", variable=self.var_md5,
                        command=self.on_save_config).grid(row=2, column=0, columnspan=3, sticky="w", pady=(8, 0))
        self.var_auto_shutdown = tk.BooleanVar(value=False)
        ttk.Checkbutton(cfgf, text="下载完成后自动关机（60 秒倒计时，可取消）", variable=self.var_auto_shutdown,
                        command=self.on_save_config).grid(row=2, column=3, sticky="w", pady=(8, 0))
        ttk.Label(cfgf, text="提示：500GB 级别建议使用固态/机械硬盘单独存放，预留足够空间。",
                  foreground="#666").grid(row=2, column=4, columnspan=2, sticky="w", pady=(8, 0))

        ttk.Label(cfgf, text="下载来源：").grid(row=3, column=0, sticky="w", pady=(8, 0))
        self.var_source = tk.StringVar(value="一刻相册")
        self.cmb_source = ttk.Combobox(cfgf, textvariable=self.var_source, values=["一刻相册", "百度网盘文件夹"],
                                       state="readonly", width=14)
        self.cmb_source.grid(row=3, column=1, sticky="w", pady=(8, 0), padx=4)
        self.cmb_source.bind("<<ComboboxSelected>>", lambda _e: self.on_source_change())
        self.lbl_netdisk_dir = ttk.Label(cfgf, text="网盘文件夹路径：")
        self.lbl_netdisk_dir.grid(row=3, column=2, sticky="w", pady=(8, 0), padx=(12, 0))
        self.var_netdisk_dir = tk.StringVar(value="/")
        self.ent_netdisk_dir = ttk.Entry(cfgf, textvariable=self.var_netdisk_dir, width=42)
        self.ent_netdisk_dir.grid(row=3, column=3, sticky="w", pady=(8, 0), padx=4)
        self.btn_browse_netdisk = ttk.Button(cfgf, text="浏览…", width=8,
                                             command=self.on_browse_netdisk)
        self.btn_browse_netdisk.grid(row=3, column=4, sticky="w", pady=(8, 0), padx=(0, 4))
        ttk.Label(cfgf, text="点“浏览…”直接选文件夹，或粘贴网盘路径",
                  foreground="#666").grid(row=3, column=5, sticky="w", pady=(8, 0))

        # 指定相册（仅一刻相册来源使用）
        self.lbl_album = ttk.Label(cfgf, text="指定相册：")
        self.lbl_album.grid(row=4, column=0, sticky="w", pady=(8, 0))
        self.var_album = tk.StringVar(value="全部照片（默认）")
        self.cmb_album = ttk.Combobox(cfgf, textvariable=self.var_album, state="readonly", width=30,
                                      values=["全部照片（默认）"])
        self.cmb_album.grid(row=4, column=1, sticky="w", pady=(8, 0), padx=4)
        self.cmb_album.bind("<<ComboboxSelected>>", lambda _e: self.on_select_album())
        self.btn_refresh_albums = ttk.Button(cfgf, text="刷新相册列表", command=self.on_refresh_albums, width=14)
        self.btn_refresh_albums.grid(row=4, column=2, sticky="w", pady=(8, 0), padx=4)
        self.var_album_hint = tk.StringVar(value="默认下载全部照片；选相册后只下载该相册")
        ttk.Label(cfgf, textvariable=self.var_album_hint, foreground="#666").grid(
            row=4, column=3, columnspan=3, sticky="w", pady=(8, 0))
        cfgf.columnconfigure(1, weight=1)

        # 操作区
        ops = ttk.LabelFrame(self.main_frame, text="3. 获取清单并下载", padding=10)
        ops.pack(fill="x", pady=(0, 8))
        self.btn_manifest = ttk.Button(ops, text="① 获取完整清单", command=self.on_manifest, width=18)
        self.btn_manifest.pack(side="left", padx=4)
        self.btn_start = ttk.Button(ops, text="② 开始下载", command=self.on_start, width=14)
        self.btn_start.pack(side="left", padx=4)
        self.btn_pause = ttk.Button(ops, text="暂停", command=self.on_pause, width=10, state="disabled")
        self.btn_pause.pack(side="left", padx=4)
        self.btn_stop = ttk.Button(ops, text="停止", command=self.on_stop, width=10, state="disabled")
        self.btn_stop.pack(side="left", padx=4)
        ttk.Button(ops, text="重试失败项", command=self.on_retry, width=12).pack(side="left", padx=4)
        ttk.Button(ops, text="打开保存目录", command=self.on_open_dir, width=14).pack(side="left", padx=4)

        # 校验/补全日期区（第二行，含可处理任意目录的“扫描文件夹”）
        ops2 = ttk.Frame(ops)
        ops2.pack(fill="x", pady=(8, 0))
        ttk.Button(ops2, text="校验本地文件", command=self.on_verify, width=14).pack(side="left", padx=4)
        ttk.Button(ops2, text="批量补全拍摄日期", command=self.on_rebuild_dates, width=18).pack(side="left", padx=4)
        ttk.Button(ops2, text="扫描文件夹补全日期", command=self.on_scan_dir_dates, width=20).pack(side="left", padx=4)
        ttk.Label(ops2, text="（扫描文件夹可处理任意目录的图片视频，不限于本软件下载）",
                  foreground="#666").pack(side="left", padx=(4, 0))

        # 分批下载区
        batchf = ttk.LabelFrame(self.main_frame, text="4. 分批下载（本地空间不够时，先下一批备份走再下下一批）", padding=10)
        batchf.pack(fill="x", pady=(0, 8))
        ttk.Label(batchf, text="拍摄时间从").grid(row=0, column=0, sticky="w")
        self.var_date_from = tk.StringVar()
        ttk.Entry(batchf, textvariable=self.var_date_from, width=12).grid(row=0, column=1, padx=3)
        ttk.Label(batchf, text="到").grid(row=0, column=2, sticky="w")
        self.var_date_to = tk.StringVar()
        ttk.Entry(batchf, textvariable=self.var_date_to, width=12).grid(row=0, column=3, padx=3)
        ttk.Label(batchf, text="（格式 2024-01-01，留空=不限）").grid(row=0, column=4, sticky="w", columnspan=2)

        ttk.Label(batchf, text="顺序：").grid(row=1, column=0, sticky="w", pady=(8, 0))
        self.var_batch_order = tk.StringVar(value="最早优先")
        ttk.Combobox(batchf, textvariable=self.var_batch_order, values=["最早优先", "最新优先"],
                     state="readonly", width=10).grid(row=1, column=1, sticky="w", pady=(8, 0), padx=3)
        ttk.Label(batchf, text="本批最多：").grid(row=1, column=2, sticky="w", pady=(8, 0))
        self.var_max_count = tk.IntVar(value=0)
        ttk.Spinbox(batchf, from_=0, to=1000000, textvariable=self.var_max_count, width=9).grid(row=1, column=3, sticky="w", pady=(8, 0), padx=3)
        ttk.Label(batchf, text="张（0=不限）").grid(row=1, column=4, sticky="w", pady=(8, 0))
        self.var_max_gb = tk.DoubleVar(value=0.0)
        ttk.Spinbox(batchf, from_=0, to=10000, increment=10, textvariable=self.var_max_gb, width=8).grid(row=1, column=5, sticky="w", pady=(8, 0), padx=3)
        ttk.Label(batchf, text="GB（0=不限）").grid(row=1, column=6, sticky="w", pady=(8, 0))

        self.btn_preview_batch = ttk.Button(batchf, text="预览本批", command=self.on_preview_batch, width=12)
        self.btn_preview_batch.grid(row=2, column=0, sticky="w", pady=(10, 0))
        self.btn_start_batch = ttk.Button(batchf, text="开始本批下载", command=self.on_start_batch, width=16)
        self.btn_start_batch.grid(row=2, column=1, sticky="w", pady=(10, 0), padx=4)
        ttk.Button(batchf, text="取消分批标记", command=self.on_clear_batch, width=14).grid(row=2, column=2, sticky="w", pady=(10, 0), padx=4)
        ttk.Button(batchf, text="全部标记已备份", command=self.on_archive_batch, width=15).grid(row=2, column=3, sticky="w", pady=(10, 0), padx=4)
        self.var_batch_info = tk.StringVar(value="尚未筛选")
        ttk.Label(batchf, textvariable=self.var_batch_info, foreground="#0a5a8a").grid(row=2, column=4, columnspan=3, sticky="w", pady=(10, 0))

        # 进度与统计
        prog = ttk.LabelFrame(self.main_frame, text="进度", padding=10)
        prog.pack(fill="x", pady=(0, 8))
        ttk.Label(prog, text="清单：").grid(row=0, column=0, sticky="w")
        self.pb_manifest = ttk.Progressbar(prog, mode="determinate", maximum=100)
        self.pb_manifest.grid(row=0, column=1, columnspan=5, sticky="ew", padx=4)
        self.var_manifest = tk.StringVar(value="尚未获取清单")
        ttk.Label(prog, textvariable=self.var_manifest).grid(row=0, column=6, sticky="w", padx=8)

        ttk.Label(prog, text="下载：").grid(row=1, column=0, sticky="w", pady=(8, 0))
        self.pb_download = ttk.Progressbar(prog, mode="determinate", maximum=100)
        self.pb_download.grid(row=1, column=1, columnspan=5, sticky="ew", padx=4, pady=(8, 0))
        self.var_download_pct = tk.StringVar(value="0%")
        ttk.Label(prog, textvariable=self.var_download_pct).grid(row=1, column=6, sticky="w", padx=8, pady=(8, 0))

        self.var_stats = tk.StringVar(value="总计 0 项（0 B）｜已下载 0｜失败 0｜待下载 0")
        ttk.Label(prog, textvariable=self.var_stats, font=("Microsoft YaHei UI", 10)).grid(row=2, column=0, columnspan=5, sticky="w", pady=(8, 0))
        self.var_speed = tk.StringVar(value="速度：0 B/s")
        ttk.Label(prog, textvariable=self.var_speed).grid(row=2, column=5, columnspan=2, sticky="e", pady=(8, 0))
        prog.columnconfigure(1, weight=1)

        # 日志
        logf = ttk.LabelFrame(self.main_frame, text="日志", padding=6)
        logf.pack(fill="both", expand=True)
        self.log_text = tk.Text(logf, height=14, wrap="none", font=("Consolas", 9))
        self.log_text.pack(side="left", fill="both", expand=True)
        sb = ttk.Scrollbar(logf, orient="vertical", command=self.log_text.yview)
        sb.pack(side="right", fill="y")
        self.log_text.configure(yscrollcommand=sb.set)
        self.log_text.tag_configure("ok", foreground="#0a7a32")
        self.log_text.tag_configure("bad", foreground="#c00000")
        self.log_text.tag_configure("warn", foreground="#c77000")

    def _apply_config_to_ui(self) -> None:
        self.var_dir.set(self.cfg.get("download_dir", ""))
        self.var_conc.set(int(self.cfg.get("concurrency", 8)))
        self.var_org.set(self.cfg.get("organize", "年月"))
        self.var_scope.set(self.cfg.get("scope", "全部"))
        self.var_md5.set(bool(self.cfg.get("verify_md5", False)))
        self.var_auto_shutdown.set(bool(self.cfg.get("auto_shutdown", False)))
        self.var_date_from.set(self.cfg.get("batch_date_from", ""))
        self.var_date_to.set(self.cfg.get("batch_date_to", ""))
        self.var_batch_order.set(self.cfg.get("batch_order", "最早优先"))
        self.var_max_count.set(int(self.cfg.get("batch_max_count", 0) or 0))
        self.var_max_gb.set(float(self.cfg.get("batch_max_gb", 0) or 0))
        self.var_source.set(self.cfg.get("source", "一刻相册"))
        self.var_netdisk_dir.set(self.cfg.get("netdisk_dir", "/"))
        saved_album_id = str(self.cfg.get("yike_album_id", "") or "")
        if saved_album_id:
            self.var_album.set(str(self.cfg.get("yike_album_title", "") or f"相册 {saved_album_id}"))
            self.var_album_hint.set(f"已选相册（ID {saved_album_id}），点“获取完整清单”只下载它")
        self._apply_source(silent=True)
        self._refresh_login_status()
        self._user_stopped = False
        self.root.after(800, self._log_resume_hint)

    def on_save_config(self) -> None:
        self.cfg.update({
            "download_dir": self.var_dir.get().strip(),
            "concurrency": int(self.var_conc.get()),
            "organize": self.var_org.get(),
            "scope": self.var_scope.get(),
            "verify_md5": bool(self.var_md5.get()),
            "auto_shutdown": bool(self.var_auto_shutdown.get()),
            "batch_date_from": self.var_date_from.get().strip(),
            "batch_date_to": self.var_date_to.get().strip(),
            "batch_order": self.var_batch_order.get(),
            "batch_max_count": int(self.var_max_count.get() or 0),
            "batch_max_gb": float(self.var_max_gb.get() or 0),
            "source": self.var_source.get(),
            "netdisk_dir": self.var_netdisk_dir.get().strip() or "/",
            "yike_album_id": str(self.cfg.get("yike_album_id", "") or ""),
            "yike_album_title": str(self.cfg.get("yike_album_title", "") or ""),
        })
        core.save_config(self.cfg)
        if self.engine:
            self.engine.cfg = self.cfg

    def _ui(self, func, *args):
        try:
            self.root.after(0, lambda: func(*args))
        except Exception:
            pass

    def log(self, msg: str, tag: str | None = None) -> None:
        def inner():
            self.log_text.insert("end", msg + "\n", tag or ())
            self.log_text.see("end")
        self._ui(inner)
        core.append_log(msg)

    def _refresh_login_status(self) -> None:
        target = "pan" if self._is_netdisk() else "yike"
        site = "网盘" if target == "pan" else "相册"
        ok = core.cookie_is_logged_in(target)
        self.var_login.set(f"已登录{site}（Cookie 已保存）" if ok else f"未登录{site}")
        self.lbl_login.configure(foreground="#0a7a32" if ok else "#a00")

    def _refresh_stats(self, schedule: bool = True) -> None:
        # 统计刷新只从数据库读一次，速度用短时间窗口平滑
        s = self.db.stats()
        self.var_stats.set(
            f"总计 {s['total']} 项（{human_size(s['total_size'])}）｜"
            f"已下载 {s['done']}｜已归档 {s.get('archived', 0)}｜"
            f"失败 {s['failed']}｜待下载 {s['pending'] + s['downloading']}"
        )
        done_bytes = s["done_size"]
        if s["total_size"]:
            pct = min(100.0, done_bytes / s["total_size"] * 100)
        else:
            pct = 100.0 * s["done"] / s["total"] if s["total"] else 0
        self.pb_download["value"] = pct
        self.var_download_pct.set(f"{pct:.1f}%")
        now = time.time()
        running = bool(self.engine and self.engine._running)
        if not running:
            # 没在下载时速度直接归零，避免平滑残留的极小速度算出天文数字
            self._speed = 0.0
            self._last_time = 0.0
            self._last_written = 0
        elif self._last_time and now - self._last_time >= 0.5:
            # 速度用引擎实时写入的字节流计算；数据库的 done_size 只有文件
            # 全部下完才更新，用它算速度会长时间显示 0
            written = self.engine.stats.written
            instant = max(0.0, (written - self._last_written) / (now - self._last_time))
            # 指数平滑，避免速度跳动
            self._speed = self._speed * 0.6 + instant * 0.4
            self._last_time = now
            self._last_written = written
        elif not self._last_time:
            self._last_time = now
            self._last_written = self.engine.stats.written if self.engine else 0
        remain = max(0, s["total_size"] - done_bytes)
        # 只有真实速度超过 1KB/s 才估算剩余时间（时长按 天/小时/分 秒 显示，不再误用容量单位）
        if self._speed >= 1024 and remain > 0:
            eta = f"，预计剩余 {human_time(remain / self._speed)}"
        else:
            eta = ""
        lanes = ""
        if running and getattr(self.engine, "_limiter", None):
            lanes = f"（{self.engine._limiter.limit} 路）"
        self.var_speed.set(f"速度：{human_size(int(self._speed))}/s{lanes}{eta}")
        # 单一循环：只有一个 after 在跑，避免多个下载线程各自投递造成定时器链爆炸
        if schedule and not self._stats_loop_started:
            self._stats_loop_started = True
            self.root.after(500, self._tick_stats)

    def _tick_stats(self) -> None:
        """唯一的统计轮询循环。"""
        self._refresh_stats(schedule=False)
        self.root.after(500, self._tick_stats)

    # ------------------------------------------------------------ actions --

    def _is_netdisk(self) -> bool:
        return getattr(self, "_source_current", "") == "百度网盘文件夹"

    def _cookies_for_source(self) -> dict:
        """按当前下载来源取对应站点的 Cookie（相册与网盘的 STOKEN 不互通）。"""
        return core.load_cookie_dict("pan.baidu.com" if self._is_netdisk() else "photo.baidu.com")

    def on_login(self) -> None:
        if self.engine and self.engine._running:
            messagebox.showwarning("请先暂停", "下载进行中，请先停止再重新登录。")
            return
        target = "pan" if self._is_netdisk() else "yike"
        site = "百度网盘" if target == "pan" else "一刻相册"

        def work():
            try:
                core.browser_login(lambda m: self._ui(self.log, m), target=target)
                self._ui(self._refresh_login_status)
                self._ui(self.log, f"{site}登录成功，Cookie 已保存。", "ok")
                if target == "yike":
                    self._ui(self.on_refresh_albums, True)
            except Exception as exc:
                detail = traceback.format_exc()
                core.append_log(f"{site}登录失败：{exc}\n{detail}")
                core.flush_log_buffer()
                self._ui(self.log, f"{site}登录失败：{exc}", "bad")
                self._ui(messagebox.showerror, f"{site}登录失败",
                         f"{exc}\n\n详细信息已写入日志：\n{core.LOG_FILE}")

        threading.Thread(target=work, daemon=True).start()

    def on_manual_cookie(self) -> None:
        is_nd = self._is_netdisk()
        win = tk.Toplevel(self.root)
        win.title("手动粘贴 Cookie")
        win.geometry("720x420")
        if is_nd:
            hint = ("打开浏览器登录 pan.baidu.com（百度网盘）→ F12 → 网络/Network → "
                    "随便点一个请求 → 请求标头里找到 Cookie，整行复制粘贴到下面"
                    "（必须含 BDUSS 和 STOKEN，两者缺一不可）。")
        else:
            hint = ("打开浏览器登录 photo.baidu.com（一刻相册）→ F12 → 网络/Network → 随便点一个请求 → "
                    "请求标头里找到 Cookie，整行复制粘贴到下面。")
        ttk.Label(win, text=hint, wraplength=680).pack(padx=12, pady=8)
        text = tk.Text(win, wrap="word")
        text.pack(fill="both", expand=True, padx=12)

        def save():
            try:
                cookies = core.parse_manual_cookie(text.get("1.0", "end"), target="pan" if is_nd else "yike")
                host = "pan.baidu.com" if is_nd else "photo.baidu.com"
                core.save_cookies([{"name": k, "value": v, "domain": host} for k, v in cookies.items()])
                self._refresh_login_status()
                self.log("Cookie 已保存。", "ok")
                win.destroy()
            except Exception as exc:
                messagebox.showerror("无法识别", str(exc), parent=win)

        ttk.Button(win, text="保存", command=save).pack(pady=8)

    def on_browse_netdisk(self) -> None:
        """打开一个只读的网盘目录浏览器，双击进入子目录，选中后填回路径框。"""
        cookies = self._cookies_for_source()
        if not cookies:
            messagebox.showwarning("未登录", "请先登录百度网盘（切到“百度网盘文件夹”后点“扫码登录”）。")
            return

        win = tk.Toplevel(self.root)
        win.title("选择百度网盘文件夹")
        win.geometry("600x460")
        win.transient(self.root)
        var_cur = tk.StringVar(value=core.normalize_netdisk_path(self.var_netdisk_dir.get() or "/"))

        ttk.Label(win, text="当前目录（可直接粘贴网盘路径后回车）：").pack(anchor="w", padx=12, pady=(10, 2))
        ent = ttk.Entry(win, textvariable=var_cur, width=70)
        ent.pack(fill="x", padx=12)
        lst = tk.Listbox(win, height=16, activestyle="dotbox")
        lst.pack(fill="both", expand=True, padx=12, pady=8)
        var_status = tk.StringVar(value="正在读取目录…")
        ttk.Label(win, textvariable=var_status, foreground="#555").pack(anchor="w", padx=12)
        bar = ttk.Frame(win)
        bar.pack(fill="x", pady=10)
        ttk.Button(bar, text="↑ 上一级", width=10,
                   command=lambda: go_up()).pack(side="left", padx=(12, 4))
        ttk.Button(bar, text="刷新", width=8,
                   command=lambda: load()).pack(side="left", padx=4)
        ttk.Button(bar, text="选择此目录", width=14,
                   command=lambda: choose()).pack(side="right", padx=12)

        def fill(dirs: list[dict], path: str) -> None:
            lst.delete(0, "end")
            if path != "/":
                lst.insert("end", ".. （上一级）")
            for d in dirs:
                lst.insert("end", d["name"])
            var_status.set(f"{path}｜{len(dirs)} 个子文件夹（双击进入）")

        def load() -> None:
            path = core.normalize_netdisk_path(var_cur.get())
            var_cur.set(path)
            var_status.set(f"正在读取 {path} …")
            lst.delete(0, "end")

            def work():
                try:
                    dirs = core.netdisk_list_dirs(cookies, path)
                    self._ui(fill, dirs, path)
                except Exception as exc:
                    self._ui(lambda: (lst.delete(0, "end"), var_status.set(f"读取失败：{exc}")))

            threading.Thread(target=work, daemon=True).start()

        def go_up() -> None:
            path = core.normalize_netdisk_path(var_cur.get())
            if path == "/":
                return
            var_cur.set(path.rsplit("/", 1)[0] or "/")
            load()

        def on_double(_event) -> None:
            sel = lst.curselection()
            if not sel:
                return
            name = lst.get(sel[0])
            if name.startswith(".."):
                go_up()
                return
            path = core.normalize_netdisk_path(var_cur.get())
            child = (path.rstrip("/") + "/" + name) if path != "/" else ("/" + name)
            var_cur.set(child)
            load()

        def choose() -> None:
            path = core.normalize_netdisk_path(var_cur.get())
            self.var_netdisk_dir.set(path)
            self.on_save_config()
            self.log(f"已选择网盘文件夹：{path}", "ok")
            win.destroy()

        lst.bind("<Double-Button-1>", on_double)
        ent.bind("<Return>", lambda _e: load())
        load()

    def on_clear_cookie(self) -> None:
        if messagebox.askyesno("确认", "确定要清除本机保存的登录信息吗？清除后需要重新扫码登录。"):
            core.clear_cookies()
            self._refresh_login_status()
            self.log("已清除登录信息。")

    def on_browse(self) -> None:
        d = filedialog.askdirectory(title="选择保存目录", initialdir=self.var_dir.get() or None)
        if d:
            self.var_dir.set(d)
            self.on_save_config()

    def _bind_album_db(self) -> None:
        """按来源/相册切换任务库：每个相册一个独立任务库，互不干扰。"""
        if self._is_netdisk():
            self.db = self.db_netdisk
            return
        aid = str(self.cfg.get("yike_album_id", "") or "")
        if aid:
            if aid not in self.db_albums:
                self.db_albums[aid] = Database(core.APP_DIR / f"tasks_album_{aid}.db")
            self.db = self.db_albums[aid]
        else:
            self.db = self.db_yike

    def on_select_album(self) -> None:
        disp = self.var_album.get()
        alb = self.album_map.get(disp)
        if self.engine and self.engine._running:
            self.var_album.set(str(self.cfg.get("yike_album_title", "") or "全部照片（默认）"))
            messagebox.showwarning("下载中", "请先停止下载再切换相册。")
            return
        self.cfg["yike_album_id"] = alb["album_id"] if alb else ""
        self.cfg["yike_album_title"] = alb["title"] if alb else ""
        self.on_save_config()
        self._bind_album_db()
        self.var_album_hint.set(
            f"已选《{alb['title']}》，点“获取完整清单”只下载这个相册" if alb
            else "默认下载全部照片；选相册后只下载该相册")
        self._refresh_stats()
        self.log("已切换为：" + disp)

    def on_refresh_albums(self, silent: bool = False) -> None:
        cookies = core.load_cookie_dict("photo.baidu.com")
        if not cookies:
            if not silent:
                messagebox.showwarning("未登录", "请先登录一刻相册，再刷新相册列表。")
            return
        if not silent:
            self.log("正在读取相册列表……")
        self.btn_refresh_albums.configure(state="disabled")

        def work():
            try:
                albums = core.list_albums(
                    cookies,
                    page_cb=lambda p, n: self._ui(
                        self.var_album_hint.set, f"正在读取相册列表…第 {p} 页，已发现 {n} 个"))

                def done():
                    self.album_map = {"全部照片（默认）": {"album_id": "", "title": "全部照片（默认）"}}
                    for a in albums:
                        disp = f"{a['title']}（{a['amount']} 项）"
                        self.album_map[disp] = a
                    values = list(self.album_map)
                    self.cmb_album.configure(values=values)
                    sel_id = str(self.cfg.get("yike_album_id", "") or "")
                    match = next((d for d, a in self.album_map.items()
                                  if a["album_id"] == sel_id), values[0])
                    self.var_album.set(match)
                    self._bind_album_db()
                    self.var_album_hint.set(
                        f"发现 {len(albums)} 个相册；选一个后点“获取完整清单”")
                    self.btn_refresh_albums.configure(state="normal")
                    self._refresh_stats()
                    if not silent:
                        self.log(f"相册列表已刷新：{len(albums)} 个相册。", "ok")

                self._ui(done)
            except Exception as exc:
                def fail():
                    self.btn_refresh_albums.configure(state="normal")
                    self.log(f"读取相册列表失败：{exc}", "bad")
                    if isinstance(exc, core.LoginRequired) and not silent:
                        messagebox.showwarning("登录失效", "一刻相册登录已失效，请重新扫码登录。")
                    elif not silent:
                        messagebox.showerror("读取失败", str(exc))
                self._ui(fail)

        threading.Thread(target=work, daemon=True).start()

    def on_source_change(self) -> None:
        try:
            self._apply_source()
        except RuntimeError:
            # 下载中不允许切换，回退下拉框
            self.var_source.set(self._source_current)

    def _apply_source(self, silent: bool = False) -> None:
        src = self.var_source.get()
        is_netdisk = src == "百度网盘文件夹"
        if self.engine and self.engine._running:
            raise RuntimeError("engine-running")
        self._source_current = src
        self._bind_album_db()
        state = "normal" if is_netdisk else "disabled"
        self.lbl_netdisk_dir.configure(state=state, foreground="#000" if is_netdisk else "#999")
        self.ent_netdisk_dir.configure(state=state)
        self.btn_browse_netdisk.configure(state=state)
        album_state = "disabled" if is_netdisk else "readonly"
        self.cmb_album.configure(state=album_state)
        self.btn_refresh_albums.configure(state="disabled" if is_netdisk else "normal")
        self.on_save_config()
        self._refresh_stats()
        self._refresh_login_status()
        if not silent:
            self.log(f"已切换下载来源：{src}。" + ("填写网盘文件夹路径后点“获取完整清单”。" if is_netdisk else ""), "ok")

    def on_manifest(self) -> None:
        self.on_save_config()
        cookies = self._cookies_for_source()
        if not cookies:
            site = "百度网盘" if self._is_netdisk() else "一刻相册"
            messagebox.showwarning("未登录", f"还没有登录{site}。请先点“扫码登录”（会打开{site}页面），"
                                          "或用“手动粘贴 Cookie”。")
            return
        if not self.cfg.get("download_dir"):
            messagebox.showwarning("未设置目录", "请先选择保存目录。")
            return
        self.manifest_stop.clear()
        self.btn_manifest.configure(state="disabled")
        self.pb_manifest["value"] = 0

        def page_cb(page, seen, added):
            self._ui(self.var_manifest.set, f"第 {page} 页，已发现 {seen} 项")
            self._ui(lambda: self.pb_manifest.configure(mode="indeterminate"))
            self._ui(self.pb_manifest.start, 12)

        def work():
            try:
                if self._source_current == "百度网盘文件夹":
                    root = core.normalize_netdisk_path(self.var_netdisk_dir.get() or "/")
                    self._ui(self.var_netdisk_dir.set, root)
                    files = core.netdisk_list_recursive(cookies, root, page_cb=page_cb,
                                                        stop_event=self.manifest_stop)
                    items = core.netdisk_normalize_items(files, root)
                    self.db.upsert_items(items)
                    self.db.skip_others({it["fsid"] for it in items})
                    total = sum(it["size"] for it in items)
                    self._ui(self.pb_manifest.stop)
                    self._ui(lambda: self.pb_manifest.configure(mode="determinate", maximum=100, value=100))
                    self._ui(self.var_manifest.set,
                             f"{len(items)} 个文件，共 {human_size(total)}（含子目录，已保留网盘目录结构）")
                    self._ui(self.log, f"网盘清单获取完成：{len(items)} 个文件，共 {human_size(total)}。", "ok")
                    self._ui(self._refresh_stats)
                    return
                scope = self.cfg.get("scope", "全部")
                delay = float(self.cfg.get("request_delay", 0.15))
                self._ui(self.pb_manifest.stop)
                self._ui(lambda: self.pb_manifest.configure(mode="determinate", maximum=100, value=100))
                album_id = str(self.cfg.get("yike_album_id", "") or "")
                if album_id:
                    result = core.fetch_album_manifest(
                        cookies, self.db, album_id, scope, delay,
                        page_cb=page_cb, stop_event=self.manifest_stop)
                    title = str(self.cfg.get("yike_album_title", "") or album_id)
                    self._ui(self.var_manifest.set,
                             f"《{title}》：{result.total} 项 / {result.pages} 页"
                             f"（照片 {result.photos}，视频 {result.videos}，共 {human_size(result.total_size)}）")
                    self._ui(self.log, f"相册《{title}》清单完成：{result.total} 项，共 {human_size(result.total_size)}。", "ok")
                else:
                    result = core.fetch_manifest(cookies, self.db, scope, delay,
                                                 page_cb=page_cb, stop_event=self.manifest_stop)
                    self._ui(self.var_manifest.set,
                             f"{result.total} 项 / {result.pages} 页（照片 {result.photos}，视频 {result.videos}，共 {human_size(result.total_size)}）")
                    self._ui(self.log, f"清单获取完成：{result.total} 项，照片 {result.photos}，视频 {result.videos}，共 {human_size(result.total_size)}。", "ok")
                self._ui(self._refresh_stats)
            except Exception as exc:
                self._ui(self.pb_manifest.stop)
                self._ui(self.log, f"获取清单失败：{exc}", "bad")
                if isinstance(exc, core.LoginRequired):
                    self._ui(messagebox.showwarning, "登录失效", "请重新扫码登录。")
                elif isinstance(exc, core.ApiError) and exc.errno == -9 and self._is_netdisk():
                    def ask_browse():
                        if messagebox.askyesno("目录不存在", f"{exc}\n\n要打开目录浏览器重新选择吗？"):
                            self.on_browse_netdisk()
                    self._ui(ask_browse)
                else:
                    self._ui(messagebox.showerror, "获取清单失败", str(exc))
            finally:
                self._ui(lambda: self.btn_manifest.configure(state="normal"))

        threading.Thread(target=work, daemon=True).start()

    def _batch_filters(self) -> dict:
        return {
            "date_from": self.var_date_from.get().strip(),
            "date_to": self.var_date_to.get().strip(),
            "order": self.var_batch_order.get(),
            "max_count": int(self.var_max_count.get() or 0),
            "max_gb": float(self.var_max_gb.get() or 0),
        }

    def on_preview_batch(self) -> None:
        self.on_save_config()
        try:
            info = self.db.preview_batch(self._batch_filters())
        except Exception as exc:
            messagebox.showerror("筛选失败", str(exc))
            return
        msg = f"符合 {info['count']} 项，约 {human_size(info['size'])}"
        if info["oversized"]:
            msg += f"（{info['oversized']} 项单个文件超过大小上限，已跳过）"
        self.var_batch_info.set(msg)
        self.log("分批预览：" + msg)

    def on_clear_batch(self) -> None:
        self.db.clear_batch()
        self.current_batch_id = ""
        self.var_batch_info.set("已取消分批标记，全部待下载项恢复")
        self.log("已取消分批标记。")

    def on_archive_batch(self) -> None:
        # 语义：把"所有已下载、还没标记备份"的文件一次性标记为已归档——
        # 不限于最近一批，这样之前批次漏标的、重启软件后的，都能正常补标记。
        if self.engine and self.engine._running:
            messagebox.showwarning("请先停止", "下载进行中，请先停止再标记备份。")
            return
        st = self.db.stats()
        done = st["done"]
        if done == 0:
            messagebox.showinfo("提示", "没有已下载、还未标记备份的文件。\n\n"
                                       "（如果之前已经标记过，这里显示 0 是正常的。）")
            return
        if not messagebox.askyesno("确认备份",
                                   f"共有 {done} 项已下载、还未标记备份（包括本批和之前所有批次）。\n\n"
                                   "点“是”会把它们全部标记为“已备份并移走”：\n"
                                   "之后不再校验本地文件、也不会重复下载。\n\n"
                                   "请确认这些文件都已经复制到移动硬盘或其他地方了。"):
            return
        n = self.db.archive_done(None)
        self.current_batch_id = ""
        self.var_batch_info.set(f"共 {n} 项已标记为已备份")
        self._refresh_stats()
        self.log(f"已标记 {n} 项为已备份，可以继续下一批。", "ok")

    def _check_ready(self) -> bool:
        if not self._cookies_for_source():
            site = "百度网盘" if self._is_netdisk() else "一刻相册"
            messagebox.showwarning("未登录", f"还没有登录{site}，请先扫码登录或手动粘贴 Cookie。")
            return False
        try:
            Path(self.cfg["download_dir"]).mkdir(parents=True, exist_ok=True)
        except Exception as exc:
            messagebox.showerror("目录不可用", str(exc))
            return False
        return True

    def on_start(self) -> None:
        self.on_save_config()
        if not self._check_ready():
            return
        if self.db.stats()["pending"] == 0:
            messagebox.showinfo("没有待下载项", "请先获取完整清单，或点击“重试失败项”。")
            return
        self.db.clear_batch()
        self.current_batch_id = ""
        self._launch_engine("")

    def on_start_batch(self) -> None:
        self.on_save_config()
        if not self._check_ready():
            return
        try:
            info = self.db.prepare_batch(self._batch_filters())
        except Exception as exc:
            messagebox.showerror("筛选失败", str(exc))
            return
        if info["count"] == 0:
            messagebox.showinfo("没有符合条件的项目", "请放宽时间范围、数量或大小上限。")
            return
        self.current_batch_id = info["batch_id"]
        msg = f"本批 {info['count']} 项，约 {human_size(info['size'])}，正在下载"
        self.var_batch_info.set(msg)
        self.log("分批下载：" + msg, "ok")
        self._launch_engine(info["batch_id"])

    def _launch_engine(self, batch_id: str) -> None:
        cookies = self._cookies_for_source()
        source = "netdisk" if self._source_current == "百度网盘文件夹" else "yike"
        self.engine = DownloadEngine(cookies, self.db, self.cfg,
                                     log_cb=self._log_engine, stats_cb=self._stats_engine,
                                     batch_id=batch_id, source=source)
        self.engine.start()
        if source == "netdisk":
            lim = getattr(self.engine, "_limiter", None)
            start_lanes = lim.limit if lim else 2
            self.log(f"网盘已启用并发保护：从 {start_lanes} 路起步，"
                     "连接被百度掐断时自动减少路数，稳定后逐步提速。", "ok")
        self.btn_start.configure(state="disabled")
        self.btn_manifest.configure(state="disabled")
        self.btn_start_batch.configure(state="disabled")
        self.btn_preview_batch.configure(state="disabled")
        self.btn_pause.configure(state="normal", text="暂停")
        self.btn_stop.configure(state="normal")
        self._user_stopped = False
        core.keep_system_awake(True)
        self.log("下载期间电脑不会自动睡眠（锁屏、黑屏都不影响下载，可以放心离开）。", "ok")
        self.log("开始下载。", "ok")

        def monitor():
            for t in list(self.engine._threads):
                t.join()
            self.engine._running = False
            core.keep_system_awake(False)

            def reset():
                # 自然下载完成（不是手动停止）且勾选了自动关机 → 安排关机
                auto = False
                try:
                    auto = bool(self.var_auto_shutdown.get())
                except Exception:
                    auto = False
                if auto and not self._user_stopped:
                    self._arm_shutdown()
                self.btn_start.configure(state="normal")
                self.btn_manifest.configure(state="normal")
                self.btn_start_batch.configure(state="normal")
                self.btn_preview_batch.configure(state="normal")
                self.btn_pause.configure(state="disabled", text="暂停")
                self.btn_stop.configure(state="disabled")
                self._refresh_stats()
                if batch_id:
                    st = self.db.batch_stats(batch_id)
                    self.var_batch_info.set(
                        f"本批结束：完成 {st['done']}，失败 {st['failed']}，剩余 {st['pending']}。"
                    )
                    self.log(f"本批结束：完成 {st['done']}，失败 {st['failed']}，剩余 {st['pending']}。", "ok")
                    if st["done"]:
                        messagebox.showinfo("本批完成", f"本批完成 {st['done']} 项，失败 {st['failed']} 项。\n\n"
                                                        "请把已下载文件备份到其他地方，回到软件点“全部标记已备份”，\n"
                                                        "然后点“预览本批 / 开始本批下载”继续下一批。")
                else:
                    self.log("本轮下载结束。", "ok")

            self._ui(reset)

        threading.Thread(target=monitor, daemon=True).start()

    def _log_engine(self, msg: str) -> None:
        tag = "ok" if msg.startswith("[完成]") or msg.startswith("[跳过]") else ("bad" if msg.startswith("[失败]") or msg.startswith("[放弃]") or msg.startswith("[缺失]") else None)
        self.log(msg, tag)

    def _stats_engine(self, stats: EngineStats) -> None:
        # 统计由 _tick_stats 单一循环定时刷新；这里若再投递 _refresh_stats，
        # 每个文件完成都会开一条新的 after 链，几万个文件会把主线程拖垮。
        pass

    def on_pause(self) -> None:
        if not self.engine:
            return
        if self.engine.is_paused():
            self.engine.resume()
            self.btn_pause.configure(text="暂停")
        else:
            self.engine.pause()
            self.btn_pause.configure(text="继续")

    def on_stop(self) -> None:
        self._user_stopped = True
        if self.engine:
            engine = self.engine
            engine.stop()
            self.btn_stop.configure(state="disabled")
            self.btn_pause.configure(state="disabled")
            self.log("正在停止，已下载的文件会保留……")

            def wait_and_reset():
                engine.wait()

                def reset():
                    self.btn_start.configure(state="normal")
                    self.btn_manifest.configure(state="normal")
                    self.btn_start_batch.configure(state="normal")
                    self.btn_preview_batch.configure(state="normal")
                    self.btn_pause.configure(state="disabled", text="暂停")
                    self._refresh_stats()
                    self.log("已停止。已下载的文件会保留，下一批会自动跳过。")

                self._ui(reset)

            threading.Thread(target=wait_and_reset, daemon=True).start()

    def _arm_shutdown(self) -> None:
        """下载自然完成后安排关机（60 秒倒计时，界面横幅可取消）。"""
        if core.schedule_shutdown(60):
            self.var_shutdown.set("下载完成，60 秒后自动关机。正在保存最后的数据……")
            self.shutdown_banner.pack(fill="x", before=self.main_frame)
            self.log("下载完成，已安排 60 秒后自动关机。点横幅上的“取消关机”可停止。", "ok")
        else:
            self.log("下载完成。自动关机安排失败（系统拒绝），请手动关机。", "bad")

    def on_cancel_shutdown(self) -> None:
        if core.cancel_shutdown():
            self.log("已取消自动关机。", "ok")
        else:
            self.log("取消关机失败（可能倒计时已结束或系统未安排关机）。", "bad")
        try:
            self.shutdown_banner.pack_forget()
        except Exception:
            pass

    def _log_resume_hint(self) -> None:
        """启动时检测上次任务，提示可断点续传。"""
        try:
            s = self.db.stats()
        except Exception:
            return
        total = sum(v for v in s.values() if isinstance(v, int))
        if not total:
            return
        parts = []
        if s.get("done"):
            parts.append(f"已下载 {s['done']}")
        if s.get("pending"):
            parts.append(f"待下载 {s['pending']}")
        if s.get("failed"):
            parts.append(f"失败 {s['failed']}")
        if s.get("downloading"):
            parts.append(f"中断 {s['downloading']}")
        if not parts:
            return
        self.log("检测到上次任务：" + "、".join(parts)
                 + "。直接点“② 开始下载”即可从断点继续，已完成的不会重复下载。", "ok")

    def on_retry(self) -> None:
        n = self.db.retry_failed()
        self._refresh_stats()
        self.log(f"已重置 {n} 个失败项为待下载。")

    def on_verify(self) -> None:
        self.on_save_config()

        def work():
            try:
                self._ui(self.log,
                         "开始校验本地文件（仅核对本软件下载并登记过的文件；"
                         "其他来源的目录请用「扫描文件夹补全日期」）", "ok")
                core.verify_local_files(self.db, self.cfg, log_cb=self.log)
                self._ui(self._refresh_stats)
            except Exception as exc:
                self._ui(self.log, f"校验失败：{exc}", "bad")

        threading.Thread(target=work, daemon=True).start()

    def on_scan_dir_dates(self) -> None:
        """扫描任意文件夹，补全图片/视频拍摄日期（不限于本软件下载的文件）。"""
        init = self.cfg.get("download_dir", "") or str(Path.home())
        d = filedialog.askdirectory(title="选择要扫描并补全拍摄日期的文件夹", initialdir=init)
        if not d:
            return
        recursive = messagebox.askyesno(
            "是否包含子文件夹",
            f"是否递归扫描「{Path(d).name}」下所有子文件夹？\n\n"
            "选“是”：扫描整个目录树（推荐，相册一般按年月分子文件夹）；\n"
            "选“否”：只扫描这一层。")
        if not messagebox.askokcancel(
                "扫描文件夹补全日期",
                "将扫描所选文件夹中的所有图片/视频：\n\n"
                "• 本身已有拍摄日期的，原样保留、不做任何改动；\n"
                "• 没有拍摄日期的，用文件名、文件夹名、同目录相邻文件推断补全；\n"
                "• 只改文件时间，不动图片内容和 EXIF。\n\n"
                "本功能不依赖下载任务库，任何来源的文件都能处理。确定继续吗？"):
            return

        def work():
            try:
                self._ui(self.log,
                         f"开始扫描文件夹：{d}（{'含子文件夹' if recursive else '仅当前层'}）", "ok")
                res = core.scan_dir_dates(d, log_cb=self.log, recursive=recursive)
                self._ui(self.log,
                         f"扫描完成：共 {res['scanned']} 个，已有拍摄日期 {res['has_exif']}（未改动），"
                         f"本次补全 {res['fixed']}，无法推断 {res['no_date']}。", "ok")
            except Exception as exc:
                self._ui(self.log, f"扫描失败：{exc}", "bad")

        threading.Thread(target=work, daemon=True).start()

    def on_rebuild_dates(self) -> None:
        """批量补全拍摄日期：只补没有拍摄日期的文件，已有拍摄日期的不动。"""
        self.on_save_config()
        if not messagebox.askokcancel(
                "批量补全拍摄日期",
                "将扫描当前数据源已下载的全部文件：\n\n"
                "• 本身已有拍摄日期的文件，原样保留、不做任何改动；\n"
                "• 只对没有拍摄日期的文件，用文件名日期、文件夹名、同组相邻照片推断补全；\n"
                "• 只改文件时间，不改动任何图片内容。\n\n"
                "确定继续吗？"):
            return

        def work():
            try:
                self._ui(self.log, "开始批量补全拍摄日期（仅处理没有拍摄日期的文件），请稍候…", "ok")
                core.rebuild_all_dates(self.db, self.cfg, log_cb=self.log)
                self._ui(self._refresh_stats)
            except Exception as exc:
                self._ui(self.log, f"补全失败：{exc}", "bad")

        threading.Thread(target=work, daemon=True).start()

    def on_open_dir(self) -> None:
        d = Path(self.cfg.get("download_dir", ""))
        if d.exists():
            os.startfile(str(d))
        else:
            messagebox.showwarning("目录不存在", str(d))

    # ------------------------------------------------------------- update --

    def _silent_update_check(self) -> None:
        threading.Thread(target=self._check_update_work, args=(True,), daemon=True).start()

    def on_check_update(self) -> None:
        self.var_online.set("线上版本：检查中…")
        threading.Thread(target=self._check_update_work, args=(False,), daemon=True).start()

    def _check_update_work(self, silent: bool) -> None:
        try:
            info = updater.check_update(self.update_stop)
            if not info:
                self._ui(self.var_online.set, "线上版本：获取失败（不影响下载）")
                return
            self._update_info = info
            ver = str(info.get("version", "?"))
            self._ui(self.var_online.set, f"线上版本：v{ver}（来源 {info.get('source', '?')}）")
            if not info.get("has_update"):
                if not silent:
                    self._ui(messagebox.showinfo, "已是最新", "当前已是最新版本。")
                return
            if self.skipped_version == ver:
                return
            notes = str(info.get("notes", "")).strip()
            text = f"发现新版本 v{ver}：{notes[:120]}"
            self._ui(self._show_banner, text)
            # 横幅本身就是提示，不再往日志里重复刷同一句话
        except Exception:
            self._ui(self.var_online.set, "线上版本：获取失败（不影响下载）")

    def _show_banner(self, text: str) -> None:
        self.banner_var.set(text)
        # 必须先于 main 重新 pack，否则会被排到窗口最底部而看不见
        self.banner.pack(fill="x", before=self.main_frame)
        self.banner.lift()

    def on_hide_banner(self) -> None:
        self.banner.pack_forget()

    def on_skip_update(self) -> None:
        info = getattr(self, "_update_info", None)
        if info:
            self.skipped_version = str(info.get("version", ""))
        self.banner.pack_forget()

    def on_apply_update(self) -> None:
        if messagebox.askyesno("更新", "将下载新版并替换当前程序，下载过程中仍可继续使用本软件。是否继续？"):
            threading.Thread(target=self._update_work, daemon=True).start()

    def _update_work(self) -> None:
        try:
            info = updater.check_update(self.update_stop)
            if not info or not info.get("download_url"):
                raise RuntimeError("没有找到可用的更新包地址")
            self._update_info = info
            path = updater.download_update(info, progress_cb=lambda p, m: self._ui(self.var_online.set, f"更新：{m} {int(p*100)}%"))
            self._ui(self.var_online.set, "更新：校验通过，准备安装")
            if getattr(sys, "frozen", False):
                ok = updater.install_update(path)
                if ok:
                    ans = messagebox.askyesno("更新完成", "新版已安装。是否立即重启软件？选择“否”则下次打开生效。")
                    if ans:
                        updater.restart_app()
                else:
                    raise RuntimeError("安装失败，已还原旧版本")
            else:
                messagebox.showinfo("开发环境", f"更新包已下载：{path}\n源码运行时不会自动替换。")
        except Exception as exc:
            self._ui(self.log, f"更新失败：{exc}", "bad")
            self._ui(messagebox.showerror, "更新失败", str(exc))

    def on_help(self) -> None:
        d = Path(getattr(sys, "_MEIPASS", str(Path(__file__).parent))) / "操作说明.md"
        if d.exists():
            os.startfile(str(d))
        else:
            messagebox.showinfo("使用说明", "请先扫码登录，获取完整清单，再开始下载。\n\n详细说明见随附的《操作说明.md》。")

    def _on_close(self) -> None:
        if self.engine:
            self.engine.stop()
        core.keep_system_awake(False)
        # 手动关窗口说明人在电脑前，取消之前安排的自动关机（避免人还在用电脑却关机）
        try:
            core.cancel_shutdown()
        except Exception:
            pass
        try:
            core.flush_log_buffer()
        except Exception:
            pass
        try:
            self.db.close()
        except Exception:
            pass
        self.root.destroy()


def _log_uncaught(exc_type, exc, tb) -> None:
    """把任何未捕获异常的完整堆栈写进 run.log，方便定位（界面上看不到控制台）。"""
    try:
        core.append_log("未捕获异常：\n" + "".join(traceback.format_exception(exc_type, exc, tb)))
        core.flush_log_buffer()
    except Exception:
        pass


def main() -> None:
    updater.cleanup_stale_mei()
    sys.excepthook = _log_uncaught
    threading.excepthook = lambda a: _log_uncaught(a.exc_type, a.exc_value, a.exc_traceback)
    root = tk.Tk()
    root.report_callback_exception = _log_uncaught
    app = App(root)
    root.mainloop()


if __name__ == "__main__":
    main()
