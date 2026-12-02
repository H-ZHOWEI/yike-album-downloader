# -*- coding: utf-8 -*-
"""内置版本更新模块：并发探测清单、分段下载、校验、程序内替换。"""
from __future__ import annotations

import hashlib
import json
import os
import shutil
import subprocess
import sys
import tempfile
import threading
import time
from concurrent.futures import ThreadPoolExecutor, as_completed
from pathlib import Path
from typing import Callable, Optional

import httpx

from core import APP_DIR, append_log, load_config, human_size

LOCAL_VERSION = "1.3.0"
UA = "Mozilla/5.0 (Windows NT 10.0; Win64; x64) Chrome/120.0.0.0 Safari/537.36"

# 额外加速镜像：与旧配置里保存的镜像合并使用（不改写用户配置文件）。
# GitHub raw 直连和常见代理在国内速度差异很大，多几个候选能明显提速。
_EXTRA_MIRRORS = [
    "https://ghfast.top/https://raw.githubusercontent.com/H-ZHOWEI/yike-album-downloader/main/",
    "https://gh.api.99988866.xyz/https://raw.githubusercontent.com/H-ZHOWEI/yike-album-downloader/main/",
]


def _merged_mirrors() -> list[str]:
    """配置里保存的镜像 + 内置加速镜像，按顺序去重。"""
    cfg = load_config()
    saved = [str(m).strip().rstrip("/") for m in cfg.get("mirrors", []) if str(m).strip()]
    seen, result = set(), []
    for m in saved + _EXTRA_MIRRORS:
        m = m.rstrip("/")
        if m and m not in seen:
            seen.add(m)
            result.append(m)
    return result


def parse_version(text: str) -> tuple[int, ...]:
    parts: list[int] = []
    for p in str(text or "").lstrip("vV").split("."):
        try:
            parts.append(int(p))
        except Exception:
            parts.append(0)
    while len(parts) < 4:
        parts.append(0)
    return tuple(parts[:4])


def version_newer(remote: str) -> bool:
    return parse_version(remote) > parse_version(LOCAL_VERSION)


def _manifest_urls() -> list[str]:
    cfg = load_config()
    base = str(cfg.get("update_url", "")).strip()
    if not base:
        return []
    urls = []
    for m in _merged_mirrors():
        urls.append(str(m).rstrip("/") + "/version.json")
    if base not in urls:
        urls.insert(0, base)
    seen = set()
    result = []
    for u in urls:
        if u not in seen:
            seen.add(u)
            result.append(u)
    return result


def check_update(stop_event: Optional[threading.Event] = None) -> Optional[dict]:
    """并发请求多个清单镜像，按版本号取最高。失败返回 None（静默）。"""
    stamp = int(time.time() * 1000)
    urls = _manifest_urls()
    if not urls:
        return None

    def fetch(url: str) -> Optional[dict]:
        if stop_event and stop_event.is_set():
            return None
        try:
            with httpx.Client(timeout=httpx.Timeout(8, connect=6), headers={"User-Agent": UA},
                              follow_redirects=True) as client:
                sep = "&" if "?" in url else "?"
                r = client.get(f"{url}{sep}_t={stamp}")
                r.raise_for_status()
                text = r.text.strip()
                if not text.startswith("{"):
                    return None
                data = json.loads(text)
                if not data.get("version"):
                    return None
                return {"source": url.split("/")[2], "data": data}
        except Exception:
            return None

    best: Optional[dict] = None
    with ThreadPoolExecutor(max_workers=max(1, len(urls))) as pool:
        futures = [pool.submit(fetch, u) for u in urls]
        for f in as_completed(futures):
            try:
                got = f.result()
            except Exception:
                continue
            if not got:
                continue
            if best is None or parse_version(got["data"]["version"]) > parse_version(best["data"]["version"]):
                best = got
    if not best:
        return None
    data = dict(best["data"])
    data["source"] = best["source"]
    data["has_update"] = version_newer(str(data.get("version", "0")))
    return data


def _download_urls(relative_or_url: str) -> list[str]:
    raw = str(relative_or_url or "").strip()
    mirrors = _merged_mirrors()
    if raw.startswith("http://") or raw.startswith("https://"):
        name = raw.rsplit("/", 1)[-1]
        return [m + "/" + name for m in mirrors] + [raw]
    return [m + "/" + raw.lstrip("/") for m in mirrors]


def _fetch_range(urls: list[str], start: int, end: int, dest: Path,
                 stop_event: Optional[threading.Event],
                 progress_cb: Optional[Callable[[int], None]] = None,
                 retries: int = 4) -> bool:
    """下载一个分段到独立的 part 文件。重试时轮换镜像，带总时间预算。"""
    seg_total = end - start + 1
    if not urls:
        return False
    for attempt in range(retries):
        if stop_event and stop_event.is_set():
            return False
        url = urls[attempt % len(urls)]
        try:
            deadline = time.time() + 300  # 单次尝试总预算，防止慢速流挂死
            got = 0
            with httpx.Client(timeout=httpx.Timeout(30, connect=10), headers={"User-Agent": UA},
                              follow_redirects=True) as client:
                with client.stream("GET", url, headers={"Range": f"bytes={start}-{end}"}) as resp:
                    if resp.status_code != 206:
                        # 200 说明镜像忽略 Range，整段会写错；直接换下一个镜像
                        raise RuntimeError(f"镜像不支持分段下载（HTTP {resp.status_code}）")
                    dest.parent.mkdir(parents=True, exist_ok=True)
                    with dest.open("wb") as f:
                        for chunk in resp.iter_bytes(65536):
                            if stop_event and stop_event.is_set():
                                return False
                            f.write(chunk)
                            got += len(chunk)
                            if progress_cb:
                                progress_cb(min(seg_total, got))
                            if time.time() > deadline:
                                raise TimeoutError("分段下载超时")
            if got >= seg_total:
                return True
        except Exception:
            try:
                dest.unlink(missing_ok=True)
            except Exception:
                pass
            time.sleep(1 + attempt)
    return False


def download_update(info: dict, progress_cb: Optional[Callable[[float, str], None]] = None,
                    stop_event: Optional[threading.Event] = None) -> Path:
    """分段并发下载新版 exe，返回本地路径。失败抛异常。"""
    url = str(info.get("download_url") or "")
    if not url:
        raise RuntimeError("更新清单里没有下载地址")
    expected_size = int(info.get("size") or 0)
    expected_sha = str(info.get("sha256") or "").lower()
    name = url.rsplit("/", 1)[-1] or "update.exe"
    folder = APP_DIR / "updates"
    folder.mkdir(parents=True, exist_ok=True)
    final = folder / name
    urls = _download_urls(url)

    def report(p: float, msg: str) -> None:
        if progress_cb:
            progress_cb(max(0.0, min(1.0, p)), msg)

    report(0.01, "正在探测更新服务器……")
    total = expected_size
    support_range = False

    def _probe(u: str):
        """返回 (响应秒数, url, 文件大小, 是否支持分段)；失败返回 None。"""
        t0 = time.time()
        try:
            with httpx.Client(timeout=httpx.Timeout(12, connect=6), headers={"User-Agent": UA},
                              follow_redirects=True) as client:
                r = client.get(u, headers={"Range": "bytes=0-0"})
                cr = r.headers.get("content-range", "")
                if r.status_code == 206 and "/" in cr:
                    return (time.time() - t0, u, int(cr.split("/")[-1]), True)
                if r.status_code == 200:
                    return (time.time() - t0, u, int(r.headers.get("content-length", 0)), False)
        except Exception:
            return None
        return None

    # 全部镜像并发竞速：谁响应快谁排前面，避免在坏镜像上干等十几秒
    results = []
    with ThreadPoolExecutor(max_workers=max(1, len(urls))) as pool:
        for res in pool.map(_probe, urls):
            if res:
                results.append(res)
    results.sort(key=lambda x: x[0])
    if results:
        good = [r for r in results if r[3]]
        pick = good if good else results
        support_range = bool(good)
        total = next((r[2] for r in pick if r[2]), 0)
        fast_first = [r[1] for r in results]  # 可用的排前面，其余镜像垫后
        urls = fast_first + [u for u in urls if u not in fast_first]
    if not total:
        raise RuntimeError("无法获取更新文件大小，请稍后重试")

    if final.exists() and final.stat().st_size == total and _verify(final, expected_sha, expected_size):
        report(1.0, "已存在校验通过的更新包")
        return final

    if support_range and total > 2 * 1024 * 1024:
        parts = 8
        chunk = total // parts
        ranges = []
        for i in range(parts):
            s = i * chunk
            e = total - 1 if i == parts - 1 else (i + 1) * chunk - 1
            ranges.append((s, e))
        part_files = [folder / f"{name}.part{i}" for i in range(parts)]
        done_sizes = [p.stat().st_size if p.exists() else 0 for p in part_files]
        # 若分片大小已正确，视为已完成（配合校验）
        report(0.05, f"分 {parts} 段并发下载更新包（{human_size(total)}）……")
        completed = [False] * parts
        seg_done = [0] * parts
        report_lock = threading.Lock()
        last_report = [0.0]
        speed_state = {"t": 0.0, "got": 0, "speed": 0.0}

        def seg_progress(i: int) -> Callable[[int], None]:
            def cb(got: int) -> None:
                seg_done[i] = got
                with report_lock:
                    now = time.time()
                    if now - last_report[0] >= 0.5:
                        last_report[0] = now
                        total_got = sum(seg_done)
                        if speed_state["t"]:
                            dt = now - speed_state["t"]
                            if dt > 0:
                                instant = (total_got - speed_state["got"]) / dt
                                speed_state["speed"] = (
                                    speed_state["speed"] * 0.5 + instant * 0.5
                                    if speed_state["speed"] else instant)
                        speed_state["t"], speed_state["got"] = now, total_got
                        speed_text = ""
                        if speed_state["speed"] > 1:
                            speed_text = f"，约 {human_size(int(speed_state['speed']))}/s"
                        report(0.05 + 0.85 * total_got / max(1, total),
                               f"正在分段下载更新包…… {human_size(total_got)}/{human_size(total)}{speed_text}")
            return cb

        with ThreadPoolExecutor(max_workers=parts) as pool:
            futures = {}
            for i, (s, e) in enumerate(ranges):
                if done_sizes[i] == e - s + 1:
                    completed[i] = True
                    seg_done[i] = e - s + 1
                    continue
                futures[pool.submit(_fetch_range, urls, s, e, part_files[i], stop_event,
                                    progress_cb=seg_progress(i))] = i
            for f in as_completed(futures):
                i = futures[f]
                try:
                    completed[i] = bool(f.result())
                except Exception:
                    completed[i] = False
        if not all(completed):
            raise RuntimeError("更新包分段下载失败（网络不稳定），请点击“检查更新”重试")
        report(0.92, "正在合并更新包……")
        with final.open("wb") as out:
            for p in part_files:
                with p.open("rb") as inp:
                    shutil.copyfileobj(inp, out, 1024 * 1024)
        for p in part_files:
            p.unlink(missing_ok=True)
    else:
        report(0.05, f"正在下载更新包（{human_size(total)}）……")
        tmp = folder / (name + ".downloading")
        ok = False
        for u in urls:
            try:
                with httpx.Client(timeout=httpx.Timeout(120, connect=15), headers={"User-Agent": UA},
                                  follow_redirects=True) as client:
                    with client.stream("GET", u) as resp:
                        resp.raise_for_status()
                        with tmp.open("wb") as f:
                            got = 0
                            for chunk in resp.iter_bytes(65536):
                                if stop_event and stop_event.is_set():
                                    raise RuntimeError("用户取消")
                                f.write(chunk)
                                got += len(chunk)
                                report(0.05 + 0.85 * got / max(1, total), "正在下载更新包……")
                ok = True
                break
            except Exception:
                continue
        if not ok:
            raise RuntimeError("所有下载源均失败，请稍后重试")
        tmp.replace(final)

    report(0.96, "正在校验更新包……")
    if not _verify(final, expected_sha, expected_size or total):
        final.unlink(missing_ok=True)
        raise RuntimeError("更新包校验失败（大小或 SHA256 不符），已删除，请重试")
    report(1.0, "更新包已就绪")
    return final


def _verify(path: Path, sha: str, size: int) -> bool:
    try:
        if not path.exists() or path.stat().st_size <= 0:
            return False
        if size and path.stat().st_size != size:
            return False
        with path.open("rb") as f:
            if f.read(2) != b"MZ":
                return False
        if sha:
            h = hashlib.sha256()
            with path.open("rb") as f:
                for chunk in iter(lambda: f.read(1024 * 1024), b""):
                    h.update(chunk)
            return h.hexdigest().lower() == sha.lower()
        return True
    except Exception:
        return False


def install_update(new_exe: Path) -> bool:
    """替换当前 exe：先重命名旧 exe 为 .bak，再写入新文件。失败自动还原。"""
    if not getattr(sys, "frozen", False):
        return False
    current = Path(sys.executable)
    backup = current.with_suffix(current.suffix + ".bak")
    try:
        if backup.exists():
            backup.unlink(missing_ok=True)
        os.rename(current, backup)
        shutil.copy2(str(new_exe), str(current))
        if not _verify(current, "", new_exe.stat().st_size):
            raise RuntimeError("替换后校验失败")
        append_log(f"更新安装成功：{new_exe.name}")
        return True
    except Exception as exc:
        try:
            if backup.exists() and not current.exists():
                os.rename(backup, current)
        except Exception:
            pass
        append_log(f"更新安装失败：{exc}")
        return False


def restart_app() -> None:
    """清理 PyInstaller 环境变量后重启，避免复用同一个解包目录。"""
    env = os.environ.copy()
    for key in ("_MEIPASS2", "_PYI_APPLICATION_HOME_DIR", "_PYI_ARCHIVE_FILE"):
        env.pop(key, None)
    env["PYINSTALLER_RESET_ENVIRONMENT"] = "1"
    exe = sys.executable if getattr(sys, "frozen", False) else None
    if not exe:
        return

    def do_restart() -> None:
        time.sleep(1.0)
        try:
            flags = 0x00000008 | 0x00000200  # DETACHED_PROCESS | CREATE_NEW_PROCESS_GROUP
            subprocess.Popen([exe], env=env, creationflags=flags, cwd=str(Path(exe).parent))
        except Exception as exc:
            append_log(f"重启失败：{exc}")
            return
        os._exit(0)

    threading.Thread(target=do_restart, daemon=True).start()


def cleanup_stale_mei(max_age_days: int = 7) -> None:
    """只清理系统临时目录中一周前的 PyInstaller 解包残留。"""
    try:
        tmp = Path(tempfile.gettempdir())
        cutoff = time.time() - max_age_days * 86400
        for p in tmp.iterdir():
            if not p.is_dir() or not p.name.startswith("_MEI"):
                continue
            try:
                if p.stat().st_mtime < cutoff:
                    shutil.rmtree(p, ignore_errors=True)
                    append_log(f"清理旧解包目录：{p.name}")
            except Exception:
                continue
    except Exception:
        pass
