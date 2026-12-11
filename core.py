# -*- coding: utf-8 -*-
"""一刻相册批量下载器核心模块。

只读取云端数据，不会删除、修改任何云端照片或视频。
"""
from __future__ import annotations

import bisect
import hashlib
import json
import os
import random
import re
import sqlite3
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import Callable, Iterable, Optional
from urllib.parse import unquote

import httpx

API_BASE = "https://photo.baidu.com"
LIST_ENDPOINT = "/youai/file/v1/list"
ALBUM_LIST_ENDPOINT = "/youai/album/v1/list"
ALBUM_FILES_ENDPOINT = "/youai/album/v1/listfile"
DOWNLOAD_ENDPOINT = "/youai/file/v2/download"
HOME_URL = "https://photo.baidu.com/photo/web/home"

APP_NAME = "YikeAlbumDownloader"
APP_DIR = Path(os.environ.get("APPDATA", str(Path.home() / "AppData" / "Roaming"))) / APP_NAME
APP_DIR.mkdir(parents=True, exist_ok=True)
try:
    os.getcwd()
except OSError:
    # 启动目录被删除或不可用时（例如从临时目录/已删除的压缩包目录运行），
    # Python 内部很多调用会抛出 [Errno 2] No such file or directory，切到数据目录兜底
    try:
        os.chdir(APP_DIR)
    except OSError:
        pass
COOKIE_FILE = APP_DIR / "cookies.json"
PAN_HOME_URL = "https://pan.baidu.com/disk/main"
PAN_REFERER = "https://pan.baidu.com/"
CONFIG_FILE = APP_DIR / "config.json"
DB_FILE = APP_DIR / "tasks.db"
LOG_FILE = APP_DIR / "run.log"

DEFAULT_CONFIG = {
    "download_dir": r"D:\一刻相册备份",
    "concurrency": 8,
    "organize": "年月",
    "scope": "全部",
    "verify_md5": False,
    "request_delay": 0.15,
    "timeout": 180,
    "retries": 3,
    "segment_size": 8 * 1024 * 1024,
    "batch_date_from": "",
    "batch_date_to": "",
    "batch_order": "最早优先",
    "batch_max_count": 0,
    "batch_max_gb": 0,
    "update_url": "https://raw.githubusercontent.com/H-ZHOWEI/yike-album-downloader/main/version.json",
    "mirrors": [
        "https://raw.githubusercontent.com/H-ZHOWEI/yike-album-downloader/main/",
        "https://ghproxy.net/https://raw.githubusercontent.com/H-ZHOWEI/yike-album-downloader/main/",
        "https://gh-proxy.com/https://raw.githubusercontent.com/H-ZHOWEI/yike-album-downloader/main/",
    ],
}

VIDEO_EXT = {".mp4", ".mov", ".m4v", ".avi", ".mkv", ".wmv", ".flv", ".webm", ".3gp", ".mpeg", ".mpg"}
IMAGE_EXT = {".jpg", ".jpeg", ".png", ".heic", ".heif", ".gif", ".bmp", ".webp", ".tif", ".tiff", ".raw", ".cr2", ".nef"}
INVALID_CHARS = re.compile(r'[\\/:*?"<>|\r\n\t]')


class YikeError(Exception):
    """通用业务异常，界面直接展示中文消息。"""


class LoginRequired(YikeError):
    pass


class VipRequired(YikeError):
    pass


class ApiError(YikeError):
    def __init__(self, errno: int, message: str = ""):
        self.errno = errno
        super().__init__(message or f"接口返回错误码 {errno}")


class StopRequested(YikeError):
    pass


class SizeMismatch(YikeError):
    pass


# ---------------------------------------------------------------------------
# 配置
# ---------------------------------------------------------------------------

def load_config() -> dict:
    cfg = dict(DEFAULT_CONFIG)
    if CONFIG_FILE.exists():
        try:
            cfg.update(json.loads(CONFIG_FILE.read_text(encoding="utf-8")))
        except Exception:
            pass
    return cfg


def save_config(cfg: dict) -> None:
    CONFIG_FILE.write_text(json.dumps(cfg, ensure_ascii=False, indent=2), encoding="utf-8")


# ---------------------------------------------------------------------------
# 系统电源 / 自动关机
# ---------------------------------------------------------------------------

def keep_system_awake(on: bool) -> None:
    """下载期间阻止 Windows 自动睡眠（锁屏、黑屏不影响下载，睡眠才会）。

    用系统 API SetThreadExecutionState，只阻止"睡眠"，不阻止锁屏，
    也不会在系统里留下任何需要清理的后台进程。
    """
    try:
        import ctypes
        ES_CONTINUOUS = 0x80000000
        ES_SYSTEM_REQUIRED = 0x00000001
        flags = ES_CONTINUOUS | (ES_SYSTEM_REQUIRED if on else 0)
        ctypes.windll.kernel32.SetThreadExecutionState(flags)
    except Exception:
        pass


def schedule_shutdown(seconds: int = 60) -> bool:
    """安排 Windows 关机（默认 60 秒倒计时），返回是否成功。可用 cancel_shutdown 取消。"""
    try:
        import subprocess
        r = subprocess.run(["shutdown", "/s", "/t", str(int(seconds))],
                           capture_output=True, timeout=10)
        return r.returncode == 0
    except Exception:
        return False


def cancel_shutdown() -> bool:
    """取消已安排的关机（shutdown /a）。"""
    try:
        import subprocess
        r = subprocess.run(["shutdown", "/a"], capture_output=True, timeout=10)
        return r.returncode == 0
    except Exception:
        return False


# ---------------------------------------------------------------------------
# Cookie
# ---------------------------------------------------------------------------

def _cookie_records() -> list[dict]:
    """读出已保存的 Cookie 记录（含域名）。兼容早期无域名的旧格式。"""
    if not COOKIE_FILE.exists():
        return []
    try:
        data = json.loads(COOKIE_FILE.read_text(encoding="utf-8"))
        cookies = data.get("cookies", [])
        if isinstance(cookies, dict):
            return [{"name": str(k), "value": str(v)} for k, v in cookies.items()]
        return [dict(c) for c in cookies if c.get("name")]
    except Exception:
        return []


def _select_cookies(records: list[dict], host: str) -> dict:
    """按目标站点挑出该发的 Cookie：父域通用，精确域覆盖。

    一刻相册和百度网盘各有自己的 STOKEN，混用会互相覆盖，所以必须按域名分开取。
    """
    host = host.lower()
    chosen: dict[str, str] = {}
    ordered = sorted(
        records,
        key=lambda r: 1 if (r.get("domain") or "").lstrip(".").lower() == host else 0,
    )
    for rec in ordered:
        dom = (rec.get("domain") or "").lstrip(".").lower()
        if dom and not (host == dom or host.endswith("." + dom)):
            continue
        chosen[str(rec["name"])] = str(rec.get("value", ""))
    return chosen


def save_cookies(cookies: list[dict], bdstoken: str = "") -> None:
    """按 (名称, 域名) 合并保存，登录相册不会覆盖网盘的 Cookie，反之亦然。"""
    merged: dict[tuple[str, str], dict] = {}
    for rec in _cookie_records():
        merged[(str(rec.get("name", "")), str(rec.get("domain") or ""))] = rec
    for c in cookies:
        if not c.get("name"):
            continue
        rec = {"name": str(c["name"]), "value": str(c.get("value", ""))}
        if c.get("domain"):
            rec["domain"] = str(c["domain"])
        merged[(rec["name"], rec.get("domain", ""))] = rec
    data = {
        "saved_at": datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
        "bdstoken": bdstoken,
        "cookies": list(merged.values()),
    }
    COOKIE_FILE.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")
    try:
        os.chmod(COOKIE_FILE, 0o600)
    except Exception:
        pass


def load_cookie_dict(host: str = "photo.baidu.com") -> dict:
    """取指定站点该用的 Cookie（默认一刻相册）。网盘用 "pan.baidu.com"。"""
    return _select_cookies(_cookie_records(), host)


def clear_cookies() -> None:
    COOKIE_FILE.unlink(missing_ok=True)


def cookie_is_logged_in(target: str = "yike") -> bool:
    """本地快速判断（不发网络请求）：网盘额外要求有 STOKEN。"""
    c = load_cookie_dict("pan.baidu.com" if target == "pan" else "photo.baidu.com")
    if not any("BDUSS" in k for k in c):
        return False
    if target == "pan" and not any("STOKEN" in k for k in c):
        return False
    return True


def parse_manual_cookie(text: str, target: str = "yike") -> dict:
    """支持浏览器复制的 Cookie 头，或 DevTools 导出的 JSON 数组。"""
    text = (text or "").strip()
    if not text:
        raise YikeError("Cookie 内容为空")
    if text.startswith("["):
        try:
            arr = json.loads(text)
            result = {c["name"]: c["value"] for c in arr if c.get("name")}
        except Exception as exc:
            raise YikeError("Cookie JSON 解析失败，请检查复制是否完整") from exc
    else:
        result: dict[str, str] = {}
        for part in text.split(";"):
            if "=" not in part:
                continue
            k, v = part.split("=", 1)
            result[k.strip()] = v.strip()
    if not any("BDUSS" in k for k in result):
        site = "百度网盘（pan.baidu.com）" if target == "pan" else "一刻相册（photo.baidu.com）"
        raise YikeError(f"没有在 Cookie 中找到 BDUSS，请确认复制的是已登录的{site}页面里的 Cookie")
    if target == "pan" and not any("STOKEN" in k for k in result):
        raise YikeError("百度网盘的 Cookie 必须包含 STOKEN（网盘专用令牌），"
                        "请确认是从 pan.baidu.com 登录后的请求里复制的完整 Cookie")
    return result


def _browser_request_json(context, url: str, params: dict, referer: str):
    """用浏览器自己的会话发请求（不经过 httpx），返回 (HTTP 状态, JSON, 文本片段)。"""
    resp = context.request.get(url, params=params, headers={"Referer": referer}, timeout=20000)
    text = resp.text()
    try:
        data = json.loads(text)
        if not isinstance(data, dict):
            data = {}
    except Exception:
        data = {}
    return int(resp.status), data, str(text[:120]).replace("\n", " ")


def browser_login(status_cb: Optional[Callable[[str], None]] = None, timeout: int = 300,
                  target: str = "yike") -> list[dict]:
    """打开本机 Chrome/Edge 扫码登录，等接口真正返回成功再保存。必须工作线程调用。

    target="yike" 打开一刻相册并校验相册接口；
    target="pan"  打开百度网盘（pan.baidu.com）并校验网盘目录接口。
    两个站点各有独立 STOKEN，必须分别登录，Cookie 按域名合并保存。

    校验直接用浏览器自身的会话（context.request），不再在 Python 侧反复重建
    httpx 会话：打包环境下任何一次会话创建失败都会让整个登录中断（表现为
    英文异常 [Errno 2]），所以这里把校验彻底交给浏览器。
    """
    try:
        from playwright.sync_api import sync_playwright
    except ImportError as exc:
        raise YikeError("缺少 playwright 依赖，请先安装：pip install playwright") from exc

    is_pan = target == "pan"
    site = "百度网盘" if is_pan else "一刻相册"
    home = PAN_HOME_URL if is_pan else HOME_URL
    host = "pan.baidu.com" if is_pan else "photo.baidu.com"

    def say(msg: str) -> None:
        if status_cb:
            status_cb(msg)

    candidates = [
        r"C://Program Files//Google//Chrome//Application//chrome.exe",
        r"C://Program Files (x86)//Google//Chrome//Application//chrome.exe",
        r"C://Program Files (x86)//Microsoft//Edge//Application//msedge.exe",
        r"C://Program Files//Microsoft//Edge//Application//msedge.exe",
    ]
    executable = next((p for p in candidates if os.path.isfile(p)), None)
    if executable is None:
        raise YikeError("未找到 Chrome 或 Edge 浏览器，请安装后重试，或使用手动粘贴 Cookie")

    say(f"正在打开浏览器，请在页面中扫码登录{site}……")
    try:
        pw_manager = sync_playwright()
        pw = pw_manager.start()
    except Exception as exc:
        raise YikeError(f"浏览器驱动启动失败（{exc}）。\n"
                        f"可以先关掉杀毒软件/安全卫士再试，或用“手动粘贴 Cookie”导入。") from exc

    browser = None
    try:
        try:
            browser = pw.chromium.launch(
                executable_path=executable,
                headless=False,
                args=["--disable-blink-features=AutomationControlled"],
            )
            context = browser.new_context(viewport={"width": 1280, "height": 800})
            page = context.new_page()
        except Exception as exc:
            raise YikeError(f"无法启动本机 Chrome/Edge（{exc}）。\n"
                            f"请确认浏览器能正常打开，或用“手动粘贴 Cookie”导入。") from exc

        try:
            page.goto(home, wait_until="domcontentloaded", timeout=60000)
        except Exception:
            say("首页加载有点慢，窗口已经打开了，请直接在窗口里完成登录……")

        def verify_in_browser() -> tuple[bool, str]:
            """返回 (是否已登录, 失败详情)。"""
            try:
                if is_pan:
                    code, data, snip = _browser_request_json(
                        context, NETDISK_LIST_API,
                        {"dir": "/", "web": "1", "order": "name",
                         "showempty": "0", "num": "1", "page": "1"},
                        PAN_REFERER)
                    errno = int(data.get("errno", -1)) if data else -1
                    if errno == 0:
                        return True, ""
                    return False, f"网盘接口 errno={errno}（HTTP {code}）"
                detail = ""
                for base in LIST_PARAM_SETS:
                    params = dict(base)
                    params["num"] = "1"
                    code, data, snip = _browser_request_json(
                        context, API_BASE + LIST_ENDPOINT, params, HOME_URL)
                    errno = int(data.get("errno", -1)) if data else -1
                    if errno == 0:
                        return True, ""
                    detail = f"相册接口 errno={errno}（HTTP {code}）"
                return False, detail or "相册接口未返回有效数据"
            except Exception as exc:
                return False, f"校验请求失败：{type(exc).__name__}: {exc}"

        deadline = time.time() + timeout
        login_seen_at = 0.0
        last_wait_log = 0.0
        last_detail = ""
        CONFIRM_LIMIT = 90  # 检测到登录后最多确认 90 秒

        while time.time() < deadline:
            try:
                cookies = context.cookies()
            except Exception as exc:
                raise YikeError(f"扫码窗口被关闭或会话已中断（{exc}）。\n"
                                f"请重新点“扫码登录”，并在窗口开着的时候完成扫码。") from exc

            # 按域名取 Cookie：相册和网盘的 STOKEN 互不通用，不能只看名字
            host_cookies = _select_cookies(cookies, host)
            ready = "BDUSS" in host_cookies and (not is_pan or "STOKEN" in host_cookies)
            if not ready:
                time.sleep(1)
                continue

            now = time.time()
            if not login_seen_at:
                login_seen_at = now
                last_wait_log = now
                say(f"已检测到{site}登录，正在确认登录状态（通常几秒，最多约 90 秒）……")

            ok, detail = verify_in_browser()
            if ok:
                records = [{"name": c.get("name", ""), "value": c.get("value", ""),
                            "domain": c.get("domain", "")} for c in cookies if c.get("name")]
                bdstoken = ""
                if not is_pan:
                    try:
                        _, data, _ = _browser_request_json(
                            context, "https://pan.baidu.com/api/gettemplatevariable",
                            {"fields": '["bdstoken","token","uk"]'}, PAN_REFERER)
                        bdstoken = str((data.get("result") or {}).get("bdstoken") or "")
                    except Exception:
                        bdstoken = ""
                save_cookies(records, bdstoken=bdstoken)
                final = _select_cookies(records, host)
                say(f"{site}登录已确认，Cookie 已保存")
                return [{"name": k, "value": v} for k, v in final.items()]

            if detail and detail != last_detail:
                last_detail = detail
                append_log(f"{site}登录校验：{detail}")

            now = time.time()
            if now - last_wait_log >= 30:
                if is_pan:
                    say("仍在确认网盘登录，请确认浏览器里已经进入百度网盘首页（网盘页），"
                        f"当前状态：{detail or '等待接口返回'}……")
                else:
                    say("仍在确认登录，请确认浏览器里已经进入一刻相册首页，"
                        f"当前状态：{detail or '等待接口返回'}……")
                last_wait_log = now
            if now - login_seen_at >= CONFIRM_LIMIT or now + 2 > deadline:
                break
            time.sleep(1)

        if is_pan:
            raise YikeError(
                "扫码后网盘接口一直返回未登录。\n\n"
                "1) 请确认浏览器窗口里已经进入百度网盘首页（pan.baidu.com/disk/main）；\n"
                "2) 如果页面提示需要验证/滑块，请先在窗口里完成；\n"
                "3) 还不行就用“手动粘贴 Cookie”：在 pan.baidu.com 登录后按 F12，\n"
                "   Network 里复制任意请求的完整 Cookie（必须含 BDUSS、STOKEN）。"
            )
        raise YikeError(
            "扫码后接口一直返回登录失效（errno=-6）。\n\n"
            "请确认浏览器里已真正进入一刻相册首页，然后重试；\n"
            "也可以先点“清除登录”再扫码，或用“手动粘贴 Cookie”导入。"
        )
    finally:
        if browser is not None:
            try:
                browser.close()
            except Exception:
                pass
        try:
            pw_manager.stop()
        except Exception:
            pass


# ---------------------------------------------------------------------------
# HTTP 客户端
# ---------------------------------------------------------------------------

def make_client(cookies: dict, timeout: int = 60, user_agent: Optional[str] = None,
                referer: Optional[str] = None) -> httpx.Client:
    headers = {
        "User-Agent": user_agent or ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
                                     "(KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36"),
        "Referer": referer or "https://photo.baidu.com/",
        "Accept": "application/json, text/plain, */*",
        "Accept-Language": "zh-CN,zh;q=0.9,en;q=0.8",
    }
    return httpx.Client(
        cookies=cookies,
        headers=headers,
        follow_redirects=True,
        timeout=httpx.Timeout(timeout, connect=20),
    )


# 网页端接口有过两种参数风格，自动尝试，避免 clienttype 差异导致 errno=-6
LIST_PARAM_SETS = (
    {"need_thumbnail": "0", "need_filter_hidden": "0"},
    {"clienttype": "70", "need_thumbnail": "0", "need_filter_hidden": "0"},
)


def list_request(client: httpx.Client, num: int = 100, cursor: Optional[str] = None) -> dict:
    """用两套参数依次尝试清单接口，返回 errno==0 的那套结果。"""
    last: dict = {"errno": -1}
    for base in LIST_PARAM_SETS:
        params = dict(base)
        params["num"] = str(num)
        if cursor:
            params["cursor"] = cursor
        try:
            resp = client.get(API_BASE + LIST_ENDPOINT, params=params, timeout=30)
            data = resp.json()
        except Exception as exc:
            last = {"errno": -1, "message": str(exc)}
            continue
        if int(data.get("errno", -1)) == 0:
            return data
        last = data
    return last


def warmup_session(client: httpx.Client) -> str:
    """调用一次 pan 的变量接口和用户信息接口，补齐会话 Cookie / bdstoken。"""
    token = ""
    try:
        resp = client.get(
            "https://pan.baidu.com/api/gettemplatevariable",
            params={"fields": '["bdstoken","token","uk"]'},
            timeout=20,
        )
        try:
            token = str((resp.json().get("result") or {}).get("bdstoken") or "")
        except Exception:
            pass
    except Exception:
        pass
    setattr(client, "_yike_bdstoken", token)
    try:
        client.get(API_BASE + "/youai/user/v1/getuinfo", timeout=20)
    except Exception:
        pass
    return token


def check_login(cookies: dict, target: str = "yike") -> bool:
    if not cookies or not any("BDUSS" in k for k in cookies):
        return False
    client: Optional[httpx.Client] = None
    try:
        if target == "pan":
            client = make_client(cookies, referer=PAN_REFERER)
            netdisk_list_page(client, "/", 1, num=1)
            return True
        client = make_client(cookies)
        warmup_session(client)
        return int(list_request(client, num=1).get("errno", -1)) == 0
    except Exception:
        return False
    finally:
        if client is not None:
            try:
                client.close()
            except Exception:
                pass


# ---------------------------------------------------------------------------
# 清单拉取
# ---------------------------------------------------------------------------

@dataclass
class ManifestResult:
    total: int
    pages: int
    photos: int
    videos: int
    total_size: int


def fetch_manifest(
    cookies: dict,
    db: "Database",
    scope: str = "全部",
    delay: float = 0.15,
    page_cb: Optional[Callable[[int, int, int], None]] = None,
    stop_event: Optional[threading.Event] = None,
) -> ManifestResult:
    """用 cursor 游标翻页拉取全部条目，不依赖网页滚动或全选。"""
    if not cookies:
        raise LoginRequired("请先扫码登录")
    client = make_client(cookies)
    cursor: Optional[str] = None
    page = 0
    seen: set[str] = set()
    photos = videos = 0
    total_size = 0
    try:
        warmup_session(client)
        while True:
            if stop_event is not None and stop_event.is_set():
                raise StopRequested("已停止获取清单")
            data = list_request(client, num=100, cursor=cursor)
            errno = int(data.get("errno", -1))
            if errno != 0:
                if errno in (-1, -6, 31034, 211, 220):
                    raise LoginRequired(f"登录状态已失效（errno={errno}），请点“清除登录”后重新扫码，或用手动粘贴 Cookie")
                raise ApiError(errno, f"清单接口错误 errno={errno}")
            items = data.get("list") or []
            batch = []
            for item in items:
                fsid = str(item.get("fsid", ""))
                if not fsid or fsid in seen:
                    continue
                seen.add(fsid)
                media = media_type(item)
                if scope == "仅照片" and media == "video":
                    continue
                if scope == "仅视频" and media != "video":
                    continue
                if media == "video":
                    videos += 1
                else:
                    photos += 1
                try:
                    total_size += int(item.get("size") or 0)
                except Exception:
                    pass
                batch.append(normalize_item(item, media))
            if batch:
                db.upsert_items(batch)
            page += 1
            if page_cb:
                page_cb(page, len(seen), len(batch))
            if not data.get("has_more"):
                break
            next_cursor = data.get("cursor")
            if not next_cursor or str(next_cursor) == str(cursor):
                break
            cursor = str(next_cursor)
            if delay:
                time.sleep(delay)
        db.skip_others(seen)
        return ManifestResult(total=len(seen), pages=page, photos=photos, videos=videos, total_size=total_size)
    finally:
        client.close()


def _raise_manifest_errno(errno: int) -> None:
    """清单/相册接口的统一错误翻译。"""
    if errno in (-1, -6, 31034, 211, 220):
        raise LoginRequired(f"登录状态已失效（errno={errno}），请点“清除登录”后重新扫码，"
                            "或用手动粘贴 Cookie")
    raise ApiError(errno, f"接口返回错误码 errno={errno}")


def _stored_bdstoken() -> str:
    try:
        data = json.loads(COOKIE_FILE.read_text(encoding="utf-8"))
        return str(data.get("bdstoken") or "")
    except Exception:
        return ""


def list_albums(cookies: dict, page_cb: Optional[Callable[[int, int], None]] = None,
                stop_event: Optional[threading.Event] = None) -> list[dict]:
    """读取一刻相册的相册列表（只读）。返回 album_id / tid / title / amount。"""
    if not cookies:
        raise LoginRequired("请先扫码登录一刻相册")
    client = make_client(cookies)
    albums: list[dict] = []
    seen: set[str] = set()
    cursor = ""
    page = 0
    headers = {"X-Requested-With": "XMLHttpRequest", "Referer": HOME_URL}
    try:
        while True:
            if stop_event is not None and stop_event.is_set():
                raise StopRequested("已停止读取相册列表")
            # 实测：相册列表接口 limit 上限为 100，超过直接返回 errno=2
            params = {"clienttype": "70", "limit": "100",
                      "need_amount": "1", "need_member": "1"}
            token = _stored_bdstoken()
            if token:
                params["bdstoken"] = token
            if cursor:
                params["cursor"] = cursor
            resp = client.get(API_BASE + ALBUM_LIST_ENDPOINT, params=params,
                              headers=headers, timeout=30)
            try:
                data = resp.json()
            except Exception as exc:
                raise ApiError(-1, f"相册列表接口返回了非 JSON 内容：{exc}") from exc
            errno = int(data.get("errno", -1))
            if errno != 0:
                _raise_manifest_errno(errno)
            for item in (data.get("list") or []):
                aid = str(item.get("album_id") or "")
                if not aid or aid in seen:
                    continue
                seen.add(aid)
                # 相册条目里数量字段实测叫 file_cnt（feed_cnt 为动态数）
                try:
                    amount = int(item.get("file_cnt") or item.get("feed_cnt")
                                 or item.get("amount") or 0)
                except Exception:
                    amount = 0
                albums.append({
                    "album_id": aid,
                    "tid": str(item.get("tid") or ""),
                    "title": str(item.get("title") or f"相册 {aid}"),
                    "amount": amount,
                })
            page += 1
            if page_cb:
                page_cb(page, len(albums))
            if int(data.get("has_more") or 0) != 1:
                break
            next_cursor = str(data.get("cursor") or "")
            if not next_cursor or next_cursor == cursor:
                break
            cursor = next_cursor
            time.sleep(0.15)
        return albums
    finally:
        client.close()


def fetch_album_manifest(cookies: dict, db: "Database", album_id: str,
                         scope: str = "全部", delay: float = 0.15,
                         page_cb: Optional[Callable[[int, int, int], None]] = None,
                         stop_event: Optional[threading.Event] = None) -> ManifestResult:
    """只拉取指定相册里的文件（cursor 分页），字段与全部照片清单一致。"""
    if not cookies:
        raise LoginRequired("请先扫码登录一刻相册")
    if not album_id:
        raise YikeError("请先选择要下载的相册")
    client = make_client(cookies)
    cursor = ""
    page = 0
    seen: set[str] = set()
    photos = videos = 0
    total_size = 0
    headers = {"X-Requested-With": "XMLHttpRequest", "Referer": HOME_URL}
    try:
        while True:
            if stop_event is not None and stop_event.is_set():
                raise StopRequested("已停止获取相册清单")
            params = {"clienttype": "70", "limit": "100"}
            token = _stored_bdstoken()
            if token:
                params["bdstoken"] = token
            resp = client.post(API_BASE + ALBUM_FILES_ENDPOINT,
                               params=params,
                               data={"cursor": cursor, "album_id": str(album_id)},
                               headers=headers, timeout=30)
            try:
                data = resp.json()
            except Exception as exc:
                raise ApiError(-1, f"相册文件接口返回了非 JSON 内容：{exc}") from exc
            errno = int(data.get("errno", -1))
            if errno != 0:
                _raise_manifest_errno(errno)
            batch = []
            for item in (data.get("list") or []):
                fsid = str(item.get("fsid", ""))
                if not fsid or fsid in seen:
                    continue
                seen.add(fsid)
                media = media_type(item)
                if scope == "仅照片" and media == "video":
                    continue
                if scope == "仅视频" and media != "video":
                    continue
                if media == "video":
                    videos += 1
                else:
                    photos += 1
                try:
                    total_size += int(item.get("size") or 0)
                except Exception:
                    pass
                batch.append(normalize_item(item, media))
            if batch:
                db.upsert_items(batch)
            page += 1
            if page_cb:
                page_cb(page, len(seen), len(batch))
            if int(data.get("has_more") or 0) != 1:
                break
            next_cursor = str(data.get("cursor") or "")
            if not next_cursor or next_cursor == cursor:
                break
            cursor = next_cursor
            if delay:
                time.sleep(delay)
        db.skip_others(seen)
        return ManifestResult(total=len(seen), pages=page, photos=photos,
                              videos=videos, total_size=total_size)
    finally:
        client.close()


def media_type(item: dict) -> str:
    if item.get("is_video") or item.get("video_info") or item.get("media_type") == "video":
        return "video"
    ext = Path(str(item.get("path", ""))).suffix.lower()
    if ext in VIDEO_EXT:
        return "video"
    return "image"


# ---------------------------------------------------------------------------
# 百度网盘文件夹下载
# ---------------------------------------------------------------------------

NETDISK_LIST_API = "https://pan.baidu.com/api/list"
NETDISK_PCS_API = "https://d.pcs.baidu.com/rest/2.0/pcs/file"
# 百度网盘官方开放平台的 app_id，PCS 下载通道使用的公开接口（BaiduPCS-Go 等开源工具同款）
NETDISK_APP_ID = "250528"


def netdisk_list_page(client: httpx.Client, dir_path: str, page: int, num: int = 1000) -> dict:
    """列目录单页。errno: 0 成功；-6/111 登录无效；-7 目录不存在；-9 文件不存在。"""
    resp = client.get(NETDISK_LIST_API, params={
        "dir": dir_path, "web": "1", "order": "name", "showempty": "0",
        "num": str(num), "page": str(page),
    }, timeout=30)
    try:
        data = resp.json()
    except Exception as exc:
        raise ApiError(-1, f"网盘目录接口返回的不是 JSON：{resp.text[:120]}") from exc
    errno = int(data.get("errno", -1))
    if errno == 0:
        return data
    if errno in (-6, 111, 31034, -1):
        raise LoginRequired(f"网盘登录状态无效（errno={errno}），请点“清除登录”后重新扫码，"
                            "或手动粘贴完整 Cookie（必须含 BDUSS、STOKEN）")
    if errno == -7:
        raise ApiError(errno, f"目录不存在或路径有误：{dir_path}（路径需以 / 开头，注意大小写）")
    if errno == -9:
        raise ApiError(errno, f"目录不存在或不可访问：{dir_path}\n"
                              f"请点“浏览…”直接从网盘里选文件夹，或按 F12 从网页地址栏复制路径"
                              f"（地址栏里的 %2F 等编码会自动解码）")
    if errno == -8:
        raise ApiError(errno, f"目录 {dir_path} 下存在同名文件冲突，请换一个目录再试")
    raise ApiError(errno, f"网盘目录接口错误 errno={errno}")


def normalize_netdisk_path(text: str) -> str:
    """整理网盘路径：去空格、解码 %2F 这类网址编码、统一以 / 开头、去掉末尾斜杠。"""
    path = (text or "").strip().replace("\\", "/")
    if "%" in path:
        try:
            path = unquote(path)
        except Exception:
            pass
    if not path.startswith("/"):
        path = "/" + path
    while len(path) > 1 and path.endswith("/"):
        path = path[:-1]
    return path


def netdisk_list_dirs(cookies: dict, dir_path: str, max_pages: int = 20) -> list[dict]:
    """列出某个目录下的子文件夹，供界面“浏览…”使用（只读，不修改网盘）。"""
    if not cookies:
        raise LoginRequired("请先扫码登录百度网盘")
    client = make_client(cookies, referer=PAN_REFERER)
    dirs: list[dict] = []
    seen: set[str] = set()
    for page in range(1, max_pages + 1):
        data = netdisk_list_page(client, dir_path, page, num=1000)
        entries = data.get("list") or []
        if not entries:
            break
        for e in entries:
            if not e.get("isdir"):
                continue
            path = str(e.get("path") or "")
            name = str(e.get("filename") or path.rsplit("/", 1)[-1])
            if path and path not in seen:
                seen.add(path)
                dirs.append({"name": name, "path": path})
    dirs.sort(key=lambda d: d["name"])
    return dirs


def netdisk_list_recursive(
    cookies: dict,
    root_dir: str,
    page_cb: Optional[Callable[[int, int, int], None]] = None,
    stop_event: Optional[threading.Event] = None,
    delay: float = 0.1,
) -> list[dict]:
    """递归列出网盘文件夹下所有文件（含子目录），返回原始条目列表。

    只读取目录结构，不会修改云端任何内容。
    """
    if not cookies:
        raise LoginRequired("请先扫码登录")
    client = make_client(cookies, referer=PAN_REFERER)
    files: list[dict] = []
    seen: set[str] = set()
    visited_dirs: set[str] = set()
    page_counter = [0]

    def walk(d: str) -> None:
        # 防御：目录自身或异常数据造成的循环引用，避免无限递归
        if not d or d in visited_dirs:
            return
        visited_dirs.add(d)
        page = 1
        while True:
            if stop_event is not None and stop_event.is_set():
                raise StopRequested("已停止获取清单")
            data = netdisk_list_page(client, d, page)
            entries = data.get("list") or []
            if not entries:
                break
            for e in entries:
                if e.get("isdir"):
                    walk(str(e.get("path") or ""))
                else:
                    fsid = str(e.get("fs_id") or "")
                    if fsid and fsid not in seen:
                        seen.add(fsid)
                        files.append(e)
            page_counter[0] += 1
            if page_cb:
                page_cb(page_counter[0], len(seen), len(files))
            if len(entries) < num_limit[0]:
                break
            page += 1
            if delay:
                time.sleep(delay)

    num_limit = [1000]
    try:
        walk(root_dir)
    finally:
        client.close()
    return files


def netdisk_normalize_items(entries: list[dict], root_dir: str) -> list[dict]:
    """把网盘目录条目转成任务库条目，保留网盘内的相对目录结构。"""
    root = root_dir.rstrip("/") or "/"
    items = []
    for e in entries:
        path = str(e.get("path") or "")
        name = str(e.get("server_filename") or Path(path).name)
        # 相对路径：root=/a/b 时 /a/b/c/x.jpg -> c/x.jpg
        rel = path[len(root):].lstrip("/") if path.startswith(root) else name
        ext = Path(path).suffix.lower()
        try:
            mtime = int(e.get("server_mtime") or 0)
        except Exception:
            mtime = 0
        items.append({
            "fsid": "nd_" + str(e.get("fs_id") or ""),
            "path": path,
            "name": name,
            "size": int(e.get("size") or 0),
            "md5": str(e.get("md5") or ""),
            "date_text": "",
            "shoot_time": mtime,
            "media_type": "file",
            "ext": ext,
            "rel_path": rel or name,
        })
    return items


def netdisk_download_url(path: str) -> str:
    """构造 PCS 直链下载地址（GET 后自动 302 到文件流）。"""
    from urllib.parse import quote
    return f"{NETDISK_PCS_API}?method=download&path={quote(path)}&app_id={NETDISK_APP_ID}"


def netdisk_raise_stream_error(body: bytes) -> None:
    """PCS 下载返回 JSON 时解析错误码并抛出对应异常。"""
    try:
        err = json.loads(body.decode("utf-8", "ignore"))
    except Exception:
        err = {}
    code = int(err.get("error_code") or err.get("errno") or -1)
    msg = str(err.get("error_msg") or err.get("errmsg") or "")
    if code in (111, -6):
        raise LoginRequired(f"网盘登录状态无效（{code}），请重新扫码登录或手动粘贴完整 Cookie")
    if code in (2, 31066, -9):
        raise ApiError(code, "文件在网盘中不存在（可能已被移动或删除），重新获取清单即可")
    if code in (4, 9, 12):
        raise VipRequired(f"该文件需要百度网盘会员权限才能下载（错误码 {code} {msg}）".rstrip())
    raise ApiError(code, f"下载失败（{code} {msg}）".rstrip())


def normalize_item(item: dict, media: str) -> dict:
    extra = item.get("extra_info") or {}
    date_text = str(extra.get("date_time") or "")
    shoot_time = item.get("shoot_time") or item.get("create_time") or 0
    try:
        shoot_time = int(shoot_time)
    except Exception:
        shoot_time = 0
    if not shoot_time and date_text:
        try:
            shoot_time = int(datetime.strptime(date_text[:19], "%Y:%m:%d %H:%M:%S").timestamp())
        except Exception:
            shoot_time = 0
    path = str(item.get("path") or "")
    ext = Path(path).suffix.lower()
    if not ext:
        ext = ".mp4" if media == "video" else ".jpg"
    return {
        "fsid": str(item.get("fsid")),
        "path": path,
        "name": Path(path).name or f"{item.get('fsid')}{ext}",
        "size": int(item.get("size") or 0),
        "md5": str(item.get("md5") or ""),
        "date_text": date_text,
        "shoot_time": shoot_time,
        "media_type": media,
        "ext": ext,
    }


def item_datetime(item: dict) -> Optional[datetime]:
    text = item.get("date_text") or ""
    if text:
        try:
            return datetime.strptime(text[:19], "%Y:%m:%d %H:%M:%S")
        except ValueError:
            pass
    ts = item.get("shoot_time") or 0
    if ts:
        try:
            if ts > 10_000_000_000:
                ts = ts / 1000
            return datetime.fromtimestamp(ts)
        except Exception:
            return None
    return None


# ---------------------------------------------------------------------------
# 数据库
# ---------------------------------------------------------------------------

class Database:
    """SQLite 任务库：单连接 + 锁，供多线程共享。"""

    def __init__(self, path: Path = DB_FILE):
        self.path = path
        self.lock = threading.RLock()
        self.conn = sqlite3.connect(str(path), check_same_thread=False)
        self.conn.row_factory = sqlite3.Row
        with self.lock:
            self.conn.execute("PRAGMA journal_mode=WAL")
            self.conn.execute("""
                CREATE TABLE IF NOT EXISTS items (
                    fsid TEXT PRIMARY KEY,
                    path TEXT,
                    name TEXT,
                    size INTEGER DEFAULT 0,
                    md5 TEXT,
                    date_text TEXT,
                    shoot_time INTEGER DEFAULT 0,
                    media_type TEXT,
                    ext TEXT,
                    rel_path TEXT,
                    status TEXT DEFAULT 'pending',
                    bytes_done INTEGER DEFAULT 0,
                    retries INTEGER DEFAULT 0,
                    error TEXT,
                    updated_at INTEGER DEFAULT 0,
                    batch_id TEXT DEFAULT ''
                )
            """)
            cols = {r[1] for r in self.conn.execute("PRAGMA table_info(items)").fetchall()}
            if "batch_id" not in cols:
                self.conn.execute("ALTER TABLE items ADD COLUMN batch_id TEXT DEFAULT ''")
            self.conn.execute("CREATE INDEX IF NOT EXISTS idx_status ON items(status)")
            self.conn.execute("CREATE INDEX IF NOT EXISTS idx_batch ON items(batch_id)")
            self.conn.commit()

    def close(self) -> None:
        with self.lock:
            self.conn.close()

    def upsert_items(self, items: Iterable[dict]) -> None:
        now = int(time.time())
        rows = []
        for it in items:
            rows.append((
                it["fsid"], it.get("path", ""), it.get("name", ""), it.get("size", 0),
                it.get("md5", ""), it.get("date_text", ""), it.get("shoot_time", 0),
                it.get("media_type", "image"), it.get("ext", ""), it.get("rel_path", ""),
                "pending", 0, 0, "", now, "",
            ))
        with self.lock:
            self.conn.executemany("""
                INSERT INTO items (fsid,path,name,size,md5,date_text,shoot_time,media_type,ext,
                                   rel_path,status,bytes_done,retries,error,updated_at,batch_id)
                VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)
                ON CONFLICT(fsid) DO UPDATE SET
                    path=excluded.path, name=excluded.name, size=excluded.size, md5=excluded.md5,
                    date_text=excluded.date_text, shoot_time=excluded.shoot_time,
                    media_type=excluded.media_type, ext=excluded.ext,
                    status=CASE WHEN items.status='archived' THEN 'archived'
                                WHEN items.status IN ('done','downloading') AND items.bytes_done>0
                                THEN items.status ELSE 'pending' END,
                    updated_at=excluded.updated_at
            """, rows)
            self.conn.commit()

    def claim_next(self, batch_id: Optional[str] = None) -> Optional[dict]:
        with self.lock:
            if batch_id:
                row = self.conn.execute("""
                    SELECT * FROM items WHERE status='pending' AND batch_id=?
                    ORDER BY shoot_time ASC, rowid ASC LIMIT 1
                """, (batch_id,)).fetchone()
            else:
                row = self.conn.execute("""
                    SELECT * FROM items WHERE status='pending'
                    ORDER BY rowid ASC LIMIT 1
                """).fetchone()
            if row is None:
                return None
            self.conn.execute("UPDATE items SET status='downloading', updated_at=? WHERE fsid=?",
                              (int(time.time()), row["fsid"]))
            self.conn.commit()
            return dict(row)

    def mark_done(self, fsid: str, rel_path: str, size: int) -> None:
        with self.lock:
            self.conn.execute("""
                UPDATE items SET status='done', bytes_done=?, rel_path=?, error='', updated_at=?
                WHERE fsid=?
            """, (size, rel_path, int(time.time()), fsid))
            self.conn.commit()

    def mark_failed(self, fsid: str, error: str, bytes_done: int = 0, retries: int = 0) -> None:
        with self.lock:
            self.conn.execute("""
                UPDATE items SET status='failed', bytes_done=?, retries=?, error=?, updated_at=?
                WHERE fsid=?
            """, (bytes_done, retries, error[:500], int(time.time()), fsid))
            self.conn.commit()

    def update_progress(self, fsid: str, bytes_done: int) -> None:
        with self.lock:
            self.conn.execute("UPDATE items SET bytes_done=?, updated_at=? WHERE fsid=?",
                              (bytes_done, int(time.time()), fsid))
            self.conn.commit()

    def release_claimed(self) -> None:
        with self.lock:
            self.conn.execute("UPDATE items SET status='pending' WHERE status='downloading'")
            self.conn.commit()

    def reset_downloading(self) -> int:
        """把卡在 downloading 的任务放回待下载队列（软件被强关/断电后的恢复入口）。

        bytes_done 与半截文件都保留，继续下载时会从断点续传，不会重头下载。
        """
        with self.lock:
            cur = self.conn.execute(
                "UPDATE items SET status='pending' WHERE status='downloading'")
            self.conn.commit()
            return cur.rowcount

    def retry_failed(self) -> int:
        with self.lock:
            cur = self.conn.execute("UPDATE items SET status='pending', error='', retries=0 WHERE status='failed'")
            self.conn.commit()
            return cur.rowcount

    @staticmethod
    def _date_ts(text: str) -> Optional[int]:
        text = (text or "").strip()
        if not text:
            return None
        for fmt in ("%Y-%m-%d", "%Y/%m/%d", "%Y.%m.%d"):
            try:
                return int(datetime.strptime(text, fmt).timestamp())
            except ValueError:
                continue
        return None

    def select_batch(self, filters: dict) -> dict:
        """按筛选条件从待下载项里挑出一批，不修改数据库。"""
        date_from = self._date_ts(filters.get("date_from", ""))
        date_to = self._date_ts(filters.get("date_to", ""))
        if date_to is not None:
            date_to += 86399  # 包含结束当天全天
        media = filters.get("media", "全部")
        max_count = max(0, int(filters.get("max_count", 0) or 0))
        max_bytes = int(float(filters.get("max_gb", 0) or 0) * 1024 ** 3)
        descending = filters.get("order", "最早优先") == "最新优先"

        with self.lock:
            rows = self.conn.execute("""
                SELECT * FROM items WHERE status='pending'
                ORDER BY shoot_time ASC, rowid ASC
            """).fetchall()
        rows = [dict(r) for r in rows]
        if descending:
            rows.reverse()

        selected: list[dict] = []
        total_size = 0
        oversized = 0
        for r in rows:
            if media == "仅照片" and r.get("media_type") == "video":
                continue
            if media == "仅视频" and r.get("media_type") != "video":
                continue
            ts = int(r.get("shoot_time") or 0)
            if (date_from is not None or date_to is not None) and not ts:
                continue
            if date_from is not None and ts < date_from:
                continue
            if date_to is not None and ts > date_to:
                continue
            size = int(r.get("size") or 0)
            if max_bytes and total_size + size > max_bytes and selected:
                continue
            if max_bytes and size > max_bytes:
                oversized += 1
                continue
            selected.append(r)
            total_size += size
            if max_count and len(selected) >= max_count:
                break
        return {"items": selected, "count": len(selected), "size": total_size, "oversized": oversized}

    def preview_batch(self, filters: dict) -> dict:
        result = self.select_batch(filters)
        return {"count": result["count"], "size": result["size"], "oversized": result["oversized"]}

    def prepare_batch(self, filters: dict) -> dict:
        """锁定一批待下载项，返回批次编号、数量和大小。"""
        result = self.select_batch(filters)
        if not result["items"]:
            return {"batch_id": "", "count": 0, "size": 0, "oversized": result["oversized"]}
        batch_id = str(int(time.time() * 1000))
        fsids = [r["fsid"] for r in result["items"]]
        with self.lock:
            self.conn.execute("UPDATE items SET batch_id='' WHERE status='pending' AND batch_id<>''")
            self.conn.executemany(
                "UPDATE items SET batch_id=? WHERE fsid=? AND status='pending'",
                [(batch_id, f) for f in fsids],
            )
            self.conn.commit()
        return {"batch_id": batch_id, "count": result["count"],
                "size": result["size"], "oversized": result["oversized"]}

    def clear_batch(self) -> None:
        with self.lock:
            self.conn.execute("UPDATE items SET batch_id='' WHERE status='pending'")
            self.conn.commit()

    def archive_done(self, batch_id: Optional[str] = None) -> int:
        """标记已备份并移走的文件，之后不再校验、不再计入待下载。"""
        with self.lock:
            if batch_id:
                cur = self.conn.execute(
                    "UPDATE items SET status='archived' WHERE status='done' AND batch_id=?", (batch_id,))
            else:
                cur = self.conn.execute("UPDATE items SET status='archived' WHERE status='done'")
            self.conn.commit()
            return cur.rowcount

    def batch_stats(self, batch_id: str) -> dict:
        with self.lock:
            rows = self.conn.execute("""
                SELECT status, COUNT(*) AS c, COALESCE(SUM(size),0) AS s
                FROM items WHERE batch_id=? GROUP BY status
            """, (batch_id,)).fetchall()
        out = {"done": 0, "failed": 0, "pending": 0, "archived": 0, "size": 0}
        for r in rows:
            out[r["status"]] = r["c"]
            out["size"] += r["s"]
        return out

    def skip_others(self, keep_fsids: set[str]) -> None:
        """把不在当前下载范围内的旧记录标记为 skipped，避免误下载。"""
        with self.lock:
            rows = self.conn.execute("SELECT fsid FROM items").fetchall()
            to_skip = [r["fsid"] for r in rows if r["fsid"] not in keep_fsids]
            if to_skip:
                self.conn.executemany(
                    "UPDATE items SET status='skipped' WHERE fsid=? AND status NOT IN ('done','downloading')",
                    [(f,) for f in to_skip],
                )
                self.conn.commit()

    def reset_all(self) -> None:
        with self.lock:
            self.conn.execute("UPDATE items SET status='pending', bytes_done=0, rel_path='', error='', retries=0")
            self.conn.commit()

    def stats(self) -> dict:
        with self.lock:
            rows = self.conn.execute("""
                SELECT status, COUNT(*) AS c, COALESCE(SUM(size),0) AS total_size,
                       COALESCE(SUM(bytes_done),0) AS done_size
                FROM items GROUP BY status
            """).fetchall()
        result = {
            "total": 0, "total_size": 0, "done": 0, "done_size": 0,
            "failed": 0, "pending": 0, "downloading": 0,
        }
        for r in rows:
            if r["status"] == "skipped":
                continue
            result["total"] += r["c"]
            result["total_size"] += r["total_size"]
            result[r["status"]] = r["c"]
            if r["status"] in ("done", "archived"):
                result["done_size"] += r["done_size"]
        return result

    def failed_items(self, limit: int = 200) -> list[dict]:
        with self.lock:
            rows = self.conn.execute("SELECT fsid,name,error,size FROM items WHERE status='failed' LIMIT ?",
                                     (limit,)).fetchall()
        return [dict(r) for r in rows]

    def all_items(self) -> list[dict]:
        with self.lock:
            rows = self.conn.execute("SELECT * FROM items ORDER BY rowid").fetchall()
        return [dict(r) for r in rows]


# ---------------------------------------------------------------------------
# 下载
# ---------------------------------------------------------------------------

def rel_path_for(item: dict, organize: str) -> str:
    dt = item_datetime(item)
    folder = ""
    if organize == "年月" and dt:
        folder = dt.strftime("%Y/%Y-%m")
    elif organize == "日期" and dt:
        folder = dt.strftime("%Y/%Y-%m/%Y-%m-%d")
    stem = dt.strftime("%Y%m%d_%H%M%S") if dt else "未知时间"
    name = f"{stem}_{item['fsid']}{item.get('ext') or '.jpg'}"
    name = INVALID_CHARS.sub("_", name)
    return str(Path(folder) / name) if folder else name


def get_download_link(client: httpx.Client, fsid: str) -> str:
    last_errno = -1
    for params in ({"fsid": fsid}, {"clienttype": "70", "fsid": fsid}):
        try:
            resp = client.get(API_BASE + DOWNLOAD_ENDPOINT, params=params, timeout=30)
            data = resp.json()
        except Exception as exc:
            raise ApiError(-1, f"下载链接接口异常：{exc}") from exc
        errno = int(data.get("errno", -1))
        last_errno = errno
        if errno == 0:
            dlink = data.get("dlink") or ""
            if not dlink:
                raise ApiError(-1, "下载链接为空，请稍后重试")
            return dlink
        if errno == 50007:
            raise VipRequired("该文件需要百度网盘/一刻相册会员才能下载原画质")
        if errno in (-1, -6, 31034, 211, 220):
            continue
        raise ApiError(errno, f"获取下载链接失败 errno={errno}")
    raise LoginRequired(f"登录状态已失效（errno={last_errno}），请点“清除登录”后重新扫码，或用手动粘贴 Cookie")


def md5_of_file(path: Path, chunk: int = 4 * 1024 * 1024) -> str:
    h = hashlib.md5()
    with path.open("rb") as f:
        while True:
            b = f.read(chunk)
            if not b:
                break
            h.update(b)
    return h.hexdigest()


# -----------------------------------------------------------------------
# 文件拍摄时间回写：下载是二进制复制，EXIF 本身在文件里，但文件的
# 创建/修改时间是下载时刻。资源管理器和不少软件按文件时间排序展示，
# 所以下载完成后把文件时间改成真实拍摄时间。
# 优先级：文件内部 EXIF 拍摄时间 > 云端记录时间（相册拍摄时间/网盘修改时间）
# -----------------------------------------------------------------------

_EXIF_DATE_RE = re.compile(
    rb"(20\d{2})[:.\-](\d{2})[:.\-](\d{2})[ T](\d{2}):(\d{2}):(\d{2})")


def read_exif_datetime(path: Path, scan_bytes: int = 4 * 1024 * 1024) -> int:
    """从文件头部（JPEG EXIF / CR3 等把拍摄时间存成 ASCII 的格式）解析拍摄时间。

    返回 Unix 时间戳；解析不到返回 0。
    """
    try:
        with open(path, "rb") as f:
            head = f.read(scan_bytes)
    except Exception:
        return 0
    m = _EXIF_DATE_RE.search(head)
    if not m:
        return 0
    try:
        dt = datetime.strptime(
            f"{m.group(1).decode()}:{m.group(2).decode()}:{m.group(3).decode()} "
            f"{m.group(4).decode()}:{m.group(5).decode()}:{m.group(6).decode()}",
            "%Y:%m:%d %H:%M:%S")
        ts = int(dt.timestamp())
        # 明显不合理的时间（早于 2000 年或晚于明天）不采用
        if 946684800 <= ts <= time.time() + 86400:
            return ts
    except Exception:
        pass
    return 0


# -----------------------------------------------------------------------
# 拍摄日期智能推断：EXIF 缺失/被改写时，从文件名、文件夹名、同组照片补全。
# 文件名覆盖各种真实命名：IMG20231220093822 / IMG_20241127_205244 /
# mmexport1730782346002(毫秒时间戳) / Screenshot_2023-10-24-23-46-00 /
# 101128_141224(短日期) / PIC_20230116_232326835 等。
# 结果带"来源"和"精度"，供冲突检测与人工核对使用。
# -----------------------------------------------------------------------

_DATE_MIN_TS = 946684800          # 2000-01-01，早于此视为无效


def _date_valid(y: int, mo: int, d: int, h: int = 0, mi: int = 0, s: int = 0) -> Optional[tuple]:
    """校验日期合法性并返回 (时间戳, 精度)；超出合理范围返回 None。"""
    try:
        dt = datetime(y, mo, d, h, mi, s)
        ts = int(dt.timestamp())
        if _DATE_MIN_TS <= ts <= time.time() + 86400:
            return (ts, "second" if (h or mi or s) else "day")
    except Exception:
        pass
    return None


def _date_from_ms_token(token: str) -> Optional[tuple]:
    """13 位毫秒 / 10 位秒时间戳 -> (时间戳, second)。"""
    try:
        n = int(token)
        ts = n / 1000 if len(token) > 11 else n
        if _DATE_MIN_TS <= ts <= time.time() + 86400:
            return (int(ts), "second")
    except Exception:
        pass
    return None


def guess_date_from_name(name: str) -> tuple:
    """从原始文件名推断日期。返回 (时间戳, 精度, 匹配串)。

    精度：second=精确到秒 / day=年月日 / month=年月 / md=仅月日(需补年份) / none=无法推断。
    """
    text = str(name or "")
    text2 = re.sub(r"^\d{3}_", "", text)  # 兼容测试样本加的 NNN_ 前缀

    # 13 位毫秒时间戳（微信 mmexport、截图 ticket、promphoto）
    for value in (text, text2):
        m = re.search(r"(?<!\d)(1\d{12})(?!\d)", value)
        if m:
            r = _date_from_ms_token(m.group(1))
            if r:
                return (r[0], r[1], m.group(1))

    # 14 位连续 YYYYMMDDHHMMSS
    m = re.search(r"(?<!\d)(20\d{2})(\d{2})(\d{2})(\d{2})(\d{2})(\d{2})(?!\d)", text)
    if m:
        r = _date_valid(*(int(x) for x in m.groups()))
        if r:
            return (r[0], r[1], m.group(0))

    # 带分隔符 YYYY-MM-DD-HH-MM-SS
    m = re.search(r"(20\d{2})[-._](\d{1,2})[-._](\d{1,2})[-_ ](\d{1,2})[-._:](\d{2})[-._:](\d{2})", text)
    if m:
        r = _date_valid(*(int(x) for x in m.groups()))
        if r:
            return (r[0], r[1], m.group(0))

    # YYYYMMDD_HHMMSS（含毫秒尾巴）
    m = re.search(r"(?<!\d)(20\d{2})(\d{2})(\d{2})[_-](\d{2})(\d{2})(\d{2})(?:\d{1,3})?(?!\d)", text)
    if m:
        r = _date_valid(*(int(x) for x in m.groups()))
        if r:
            return (r[0], r[1], m.group(0))

    # YYMMDD_HHMMSS
    m = re.search(r"(?<!\d)(\d{2})(\d{2})(\d{2})_(\d{2})(\d{2})(\d{2})(?!\d)", text)
    if m:
        yy, mo, d, h, mi, s = (int(x) for x in m.groups())
        r = _date_valid(2000 + yy, mo, d, h, mi, s)
        if r:
            return (r[0], r[1], m.group(0))

    # 中文年月日
    m = re.search(r"(20\d{2})年(\d{1,2})月(\d{1,2})日", text)
    if m:
        r = _date_valid(*(int(x) for x in m.groups()))
        if r:
            return (r[0], r[1], m.group(0))

    # 完整年月日（无时间）
    for pat in (r"(?<!\d)(20\d{2})[-._](\d{1,2})[-._](\d{1,2})(?!\d)",
                r"(?<!\d)(20\d{2})(\d{2})(\d{2})(?!\d)"):
        m = re.search(pat, text)
        if m:
            r = _date_valid(*(int(x) for x in m.groups()))
            if r:
                return (r[0], r[1], m.group(0))

    # 年月（保守：20YYMM 连续 6 位且后跟非数字，或 YYYY-MM）
    m = re.search(r"(?<!\d)(20\d{2})[-._年]?(\d{1,2})(?!\d)", text)
    if m:
        y, mo = int(m.group(1)), int(m.group(2))
        if 1 <= mo <= 12:
            r = _date_valid(y, mo, 1)
            if r:
                return (r[0], "month", m.group(0))

    # 仅月日：中文后紧跟 4 位数字（图像0805）或 MM-DD，供文件夹补年份
    m = re.search(r"[\u4e00-\u9fff](0?[1-9]|1[0-2])(\d{2})(?!\d)", text)
    if m:
        mo, d = int(m.group(1)), int(m.group(2))
        if 1 <= d <= 31:
            return (mo * 100 + d, "md", m.group(0))
    m = re.search(r"(?<!\d)(0?[1-9]|1[0-2])[-.](\d{2})(?!\d)", text)
    if m:
        mo, d = int(m.group(1)), int(m.group(2))
        if 1 <= d <= 31:
            return (mo * 100 + d, "md", m.group(0))
    return (0, "none", "")


def guess_date_from_folder(path: str) -> tuple:
    """从各级文件夹名推断日期（越靠近文件的目录优先）。返回 (时间戳, 精度, 文件夹名)。"""
    parts = list(Path(str(path)).parts)
    for folder in reversed(parts[:-1]):
        ts, prec, _ = guess_date_from_name(folder)
        if prec in ("second", "day", "month"):
            return (ts, prec, folder)
    return (0, "none", "")


def _combine_md(md_value: int, year_ts: int) -> Optional[tuple]:
    """把"仅月日"与文件夹推断出的年份合成完整日期。"""
    mo, d = md_value // 100, md_value % 100
    y = datetime.fromtimestamp(year_ts).year
    return _date_valid(y, mo, d)


def _camera_serial(name: str) -> Optional[int]:
    """提取相机序号（DSC_0000318 -> 318、IMG_4213 -> 4213），用于同组配对。"""
    m = re.search(r"(?:DSC|IMG|PIC|CIMG|DSC_)[_ ]?0*(\d{2,6})", str(name), re.I)
    return int(m.group(1)) if m else None


def guess_date_from_group(name: str, siblings: list, own_serial: Optional[int] = None) -> tuple:
    """同组推断：siblings 为 [(文件名, 已知时间戳), ...]，按序号最接近取值。

    返回 (时间戳, 来源描述)；无可用同组返回 (0, '')。
    """
    known = []
    for sib_name, sib_ts in siblings:
        if not sib_ts:
            continue
        serial = _camera_serial(sib_name)
        if serial is not None:
            known.append((serial, int(sib_ts)))
    if not known:
        known = [(None, int(ts)) for n, ts in siblings if ts]
    if not known:
        return (0, "")
    if own_serial is None:
        ordered = sorted(ts for _, ts in known)
        return (ordered[len(ordered) // 2], "同组中位日期")
    known.sort(key=lambda pair: abs(pair[0] - own_serial))
    return (known[0][1], f"同组序号{known[0][0]}")


def resolve_date_sources(item: dict, dest: Path, db: Optional["Database"] = None) -> dict:
    """汇总某文件的所有可用日期来源，返回结构化结果。

    规则（v1.5.1）：文件本身有 EXIF 拍摄日期时，直接采用、立即返回——
    不推断、不检测冲突、不改变原日期。只有「没有拍摄日期」的文件，
    才用 文件名/文件夹/同组/云端 推断补全。

    返回字段：
      exif   - 文件内 EXIF 拍摄时间戳（0=无）
      inferred - 文件名/文件夹/同组推断出的时间戳（0=无）
      source - 推断来源描述（文件名/文件夹/同组…）
      precision - 推断精度
      final  - 最终采用的时间戳
      conflict - 恒为 False（新规则下不会产生冲突）
      candidates - [(时间戳, 来源)] 全部候选
    """
    result = {"exif": 0, "inferred": 0, "source": "", "precision": "none",
              "final": 0, "conflict": False, "candidates": []}
    exif = read_exif_datetime(dest) if dest.exists() else 0
    result["exif"] = exif
    if exif:
        # 文件本身已有拍摄日期：直接采用，不做任何推断或改动
        result["candidates"].append((exif, "EXIF"))
        result["final"] = exif
        return result

    name = item.get("name") or ""
    path = item.get("path") or ""
    nts, nprec, nmatched = guess_date_from_name(name)
    fts, fprec, fmatched = guess_date_from_folder(path)

    guessed = 0
    source = ""
    precision = "none"
    if nts and nprec in ("second", "day", "month"):
        guessed, source, precision = nts, f"文件名[{nmatched}]", nprec
    elif nts and nprec == "md" and fts:
        combined = _combine_md(nts, fts)
        if combined:
            guessed, source, precision = combined[0], f"月日+文件夹[{fmatched}]", combined[1]
    elif fts:
        guessed, source, precision = fts, f"文件夹[{fmatched}]", fprec

    # 文件名、文件夹都推不出时，用同组相邻照片
    if not guessed and db is not None:
        parent = str(Path(path).parent)
        siblings = []
        try:
            for other in db.all_items():
                if str(Path(other.get("path") or "").parent) != parent:
                    continue
                if other.get("fsid") == item.get("fsid"):
                    continue
                ots, oprec, _ = guess_date_from_name(other.get("name") or "")
                if not ots or oprec == "md":
                    ots = int(other.get("shoot_time") or 0)
                siblings.append((other.get("name") or "", ots))
        except Exception:
            siblings = []
        gts, gsrc = guess_date_from_group(name, siblings, _camera_serial(name))
        if gts:
            guessed, source, precision = gts, gsrc, "group"

    if guessed:
        result["inferred"] = guessed
        result["source"] = source
        result["precision"] = precision
        result["candidates"].append((guessed, source))

    # 最终采用：到这一步说明文件本身没有拍摄日期，用推断结果或云端时间兜底
    cloud = 0
    try:
        cloud = int(item.get("shoot_time") or 0)
    except Exception:
        pass
    if cloud:
        result["candidates"].append((cloud, "云端"))
    result["final"] = guessed or cloud
    return result


def _win_set_create_time(path: Path, ts: int) -> None:
    """Windows 下把文件创建时间也改成拍摄时间（用 ctypes，不引入第三方依赖）。"""
    if os.name != "nt":
        return
    try:
        import ctypes
        from ctypes import wintypes
        k32 = ctypes.WinDLL("kernel32", use_last_error=True)
        k32.CreateFileW.restype = wintypes.HANDLE
        k32.CreateFileW.argtypes = [
            wintypes.LPCWSTR, wintypes.DWORD, wintypes.DWORD, wintypes.LPVOID,
            wintypes.DWORD, wintypes.DWORD, wintypes.HANDLE]
        k32.SetFileTime.argtypes = [
            wintypes.HANDLE, ctypes.POINTER(wintypes.FILETIME),
            ctypes.POINTER(wintypes.FILETIME), ctypes.POINTER(wintypes.FILETIME)]
        k32.CloseHandle.argtypes = [wintypes.HANDLE]
        handle = k32.CreateFileW(str(path), 0x40000000, 1, None, 3, 0x80, None)
        if not handle or handle == wintypes.HANDLE(-1).value:
            return
        total = (int(ts) + 11644473600) * 10_000_000
        ft = wintypes.FILETIME(total & 0xFFFFFFFF, (total >> 32) & 0xFFFFFFFF)
        k32.SetFileTime(handle, ctypes.byref(ft), None, None)
        k32.CloseHandle(handle)
    except Exception:
        pass


# 日期冲突记录线程锁 + 收集器（下载/批量补全时共用）
_conflict_lock = threading.Lock()


def record_date_conflict(item: dict, info: dict, store: Optional[list] = None) -> None:
    """记录一条 EXIF 与推断日期冲突的记录（去重），可选写入外部列表。"""
    if not info.get("conflict"):
        return
    row = {
        "name": item.get("name") or "",
        "path": item.get("path") or "",
        "fsid": item.get("fsid") or "",
        "exif": info["exif"], "inferred": info["inferred"], "source": info["source"],
    }
    with _conflict_lock:
        if store is not None and not any(r["fsid"] == row["fsid"] for r in store):
            store.append(row)


def _fmt_ts(ts: int) -> str:
    try:
        ts = int(ts)
        if ts <= 0:
            return "无"
        return datetime.fromtimestamp(ts).strftime("%Y-%m-%d %H:%M:%S")
    except Exception:
        return "-"


def apply_local_dates(dest: Path, item: dict, log_cb=None, rel: str = "",
                      db: Optional["Database"] = None,
                      conflict_store: Optional[list] = None,
                      info: Optional[dict] = None) -> int:
    """把本地文件的时间改成拍摄时间。

    返回生效的时间戳，0 表示没有可用时间。规则：文件本身有拍摄日期就直接用；
    没有拍摄日期才用文件名/文件夹/同组推断补全。info 若已算好可直接传入，
    避免重复读取 EXIF。
    """
    if info is None:
        info = resolve_date_sources(item, dest, db=db)
    ts = info["final"]
    if info["conflict"]:
        record_date_conflict(item, info, conflict_store)
        if log_cb:
            log_cb(f"[日期冲突] {rel or item.get('name') or dest.name}："
                   f"EXIF={_fmt_ts(info['exif'])}，{info['source']}={_fmt_ts(info['inferred'])}"
                   f"（已按 EXIF 写入，请人工核对）")
    if ts <= 0:
        return 0
    try:
        os.utime(dest, (ts, ts))
        _win_set_create_time(dest, ts)
        if log_cb:
            src = "EXIF" if info["exif"] else (info["source"] or "云端")
            log_cb(f"[时间] {rel or dest.name} → {_fmt_ts(ts)}（来源：{src}）")
        return ts
    except Exception:
        return 0


@dataclass
class EngineStats:
    done: int = 0
    failed: int = 0
    bytes_done: int = 0
    active: int = 0
    written: int = 0  # 本次运行实时写入的字节数（用于界面速度显示）


class AdaptiveLimiter:
    """动态并发闸门：百度掐断连接时自动收窄，连续成功后再慢慢放宽。"""
    def __init__(self, limit: int):
        self._cond = threading.Condition()
        self._limit = max(1, int(limit))
        self._active = 0
        self._successes = 0

    def acquire(self) -> None:
        with self._cond:
            while self._active >= self._limit:
                self._cond.wait(timeout=0.5)
            self._active += 1

    def release(self) -> None:
        with self._cond:
            self._active = max(0, self._active - 1)
            self._cond.notify_all()

    def reduce(self) -> int:
        with self._cond:
            self._limit = max(1, self._limit - 1)
            self._successes = 0
            self._cond.notify_all()
            return self._limit

    def note_success(self, ceiling: int) -> int:
        with self._cond:
            self._successes += 1
            if self._successes >= 30 and self._limit < ceiling:
                self._limit += 1
                self._successes = 0
                self._cond.notify_all()
            return self._limit

    @property
    def limit(self) -> int:
        with self._cond:
            return self._limit


class DownloadEngine:
    def __init__(
        self,
        cookies: dict,
        db: Database,
        cfg: dict,
        log_cb: Optional[Callable[[str], None]] = None,
        stats_cb: Optional[Callable[[EngineStats], None]] = None,
        batch_id: Optional[str] = None,
        source: str = "yike",
    ):
        self.cookies = cookies
        self.db = db
        self.cfg = cfg
        self.log_cb = log_cb
        self.stats_cb = stats_cb
        self.batch_id = batch_id or ""
        self.source = source
        self.stop_event = threading.Event()
        self.pause_event = threading.Event()
        self.stats = EngineStats()
        self.lock = threading.Lock()
        self._threads: list[threading.Thread] = []
        self._running = False
        self._last_persist = 0.0
        # 网络不稳定时全局降速：所有线程在开始下一个文件前一起等一小会儿
        self.network_cooldown_until = 0.0
        self._net_warned = False
        # 百度非会员对同时下载的连接数有硬限制：实测 8 并发约 75% 连接被直接掐断
        # （received 0 bytes），2 并发全部成功。网盘走动态闸门，保守起步、逐步提速。
        self._limiter_ceiling = max(1, int(cfg.get("concurrency", 8)))
        self._limiter = (AdaptiveLimiter(min(2, self._limiter_ceiling))
                         if source == "netdisk" else None)
        # 日期冲突收集（EXIF 与文件名/同组推断不一致），供下载后导出核对清单
        self.date_conflicts: list = []

    @staticmethod
    def _is_transient_error(exc: Exception) -> bool:
        """判断是不是可以等一会儿再试的网络类错误（百度限速/断连很常见）。"""
        name = type(exc).__name__.lower()
        text = str(exc).lower()
        if "loginrequired" in name or "viprequired" in name or "stoprequested" in name:
            return False
        if "sizemismatch" in name or "apierror" in name:
            return False
        return any(k in name or k in text for k in (
            "connect", "timeout", "disconnect", "protocol", "readerror",
            "writeerror", "decoding", "network", "remote", "eof",
        ))

    @staticmethod
    def _is_capacity_rejected(exc: Exception) -> bool:
        """服务器接受连接后一个字节都不返回就关闭：百度限制并发连接数的典型表现。"""
        name = type(exc).__name__.lower()
        text = str(exc).lower()
        if "remote" not in name and "protocol" not in name:
            return False
        return "received 0 bytes" in text or (
            "peer closed" in text and "complete message" in text)

    def log(self, msg: str) -> None:
        if self.log_cb:
            self.log_cb(msg)

    def pause(self) -> None:
        self.pause_event.set()
        self.log("已发出暂停指令，正在等待当前分块写完……")

    def resume(self) -> None:
        self.pause_event.clear()
        self.log("已继续下载")

    def stop(self) -> None:
        self.stop_event.set()
        self.log("已发出停止指令……")

    def is_paused(self) -> bool:
        return self.pause_event.is_set()

    def start(self) -> None:
        if self._running:
            return
        self.stop_event.clear()
        self.pause_event.clear()
        self._running = True
        # 上次软件被强关/断电时可能留下卡在 downloading 的任务，放回队列（断点保留）
        rescued = self.db.reset_downloading()
        if rescued:
            self.log(f"[恢复] 有 {rescued} 个上次未完成的任务重新进入队列（断点续传，不会重头下载）")
        n = max(1, min(32, int(self.cfg.get("concurrency", 8))))
        self.log(f"启动 {n} 个下载线程"
                 + (f"，同时最多 {self._limiter.limit} 路（百度并发限制，稳定后自动提速）"
                    if self._limiter else ""))
        if self.source == "netdisk":
            self.log("提示：百度网盘非会员单连接通常只有 40～60 KB/s，几十 GB 可能要下几天；"
                     "已启用并发保护，从 2 路起步，连接被掐断时自动降路数，稳定后逐步提速。")
        if self.batch_id:
            self.log(f"分批模式：只下载批次 {self.batch_id} 中的文件")
        for i in range(n):
            t = threading.Thread(target=self._worker, args=(i + 1,), daemon=True, name=f"yike-dl-{i+1}")
            t.start()
            self._threads.append(t)

    def wait(self, timeout: Optional[float] = None) -> None:
        # 用统一的截止时间，避免 N 个卡住的线程各自等 timeout 导致总时长翻倍
        deadline = (time.time() + timeout) if timeout else None
        for t in self._threads:
            remaining = max(0.0, deadline - time.time()) if deadline else None
            t.join(remaining)
        self._running = False
        with self.lock:
            self.stats.active = 0
        if self.stats_cb:
            self.stats_cb(self.stats)

    def _worker(self, idx: int) -> None:
        if self.source == "netdisk":
            # PCS 下载通道要求 netdisk UA，否则会被限制甚至返回错误页
            client = make_client(self.cookies, timeout=int(self.cfg.get("timeout", 180)),
                                 user_agent="netdisk;", referer="https://pan.baidu.com/")
        else:
            client = make_client(self.cookies, timeout=int(self.cfg.get("timeout", 180)))
        try:
            while not self.stop_event.is_set():
                while self.pause_event.is_set() and not self.stop_event.is_set():
                    time.sleep(0.2)
                while time.time() < self.network_cooldown_until and not self.stop_event.is_set():
                    time.sleep(0.3)
                if self.stop_event.is_set():
                    break
                item = self.db.claim_next(self.batch_id or None)
                if item is None:
                    break
                with self.lock:
                    self.stats.active += 1
                try:
                    ok = self._download_one(client, item, idx)
                    with self.lock:
                        if ok:
                            self.stats.done += 1
                        else:
                            self.stats.failed += 1
                except StopRequested:
                    self.db.update_progress(item["fsid"], 0)
                    self.db.release_claimed()
                    break
                finally:
                    with self.lock:
                        self.stats.active = max(0, self.stats.active - 1)
                    if self.stats_cb:
                        self.stats_cb(self.stats)
        finally:
            client.close()

    def _download_one(self, client: httpx.Client, item: dict, idx: int) -> bool:
        fsid = item["fsid"]
        target_dir = Path(self.cfg["download_dir"])
        rel = item.get("rel_path") or rel_path_for(item, self.cfg.get("organize", "年月"))
        dest = target_dir / rel
        dest.parent.mkdir(parents=True, exist_ok=True)
        expected = int(item.get("size") or 0)

        if dest.exists() and expected and dest.stat().st_size == expected:
            self.db.mark_done(fsid, rel, expected)
            apply_local_dates(dest, item, db=self.db, conflict_store=self.date_conflicts)
            self.log(f"[跳过] {rel}（本地已存在且大小一致）")
            return True
        if dest.exists() and dest.stat().st_size >= expected and expected > 0:
            dest.unlink(missing_ok=True)

        retries = int(self.cfg.get("retries", 3))
        # 断连/限流属于临时错误，额外多试几次；登录失效、需要会员等业务错误不重试
        max_attempts = retries + 2
        last_error = "未知错误"
        rejected_seen = False
        for attempt in range(1, max_attempts + 7):
            if rejected_seen and attempt >= max_attempts + 5:
                break
            if self.stop_event.is_set():
                raise StopRequested("用户停止")
            while self.pause_event.is_set() and not self.stop_event.is_set():
                time.sleep(0.2)
            try:
                if self.source == "netdisk":
                    dlink = netdisk_download_url(item.get("path") or "")
                else:
                    dlink = get_download_link(client, fsid)
                existing = dest.stat().st_size if dest.exists() else 0
                headers = {}
                mode = "wb"
                start = 0
                if existing and expected and 0 < existing < expected:
                    headers["Range"] = f"bytes={existing}-"
                    mode = "ab"
                    start = existing
                    self.log(f"[续传] {rel} 从第 {existing} 字节继续")
                elif existing and expected and existing >= expected:
                    dest.unlink(missing_ok=True)
                    existing = 0

                limiter = self._limiter
                if limiter:
                    limiter.acquire()
                try:
                    self.log(f"[下载] {rel}"
                             + (f"（并发 {limiter.limit}）" if limiter else ""))
                    with client.stream("GET", dlink, headers=headers,
                                       timeout=httpx.Timeout(int(self.cfg.get("timeout", 180)), connect=30)) as resp:
                        # PCS 通道出错时返回 200 + JSON（而不是文件流），提前识别给出中文提示
                        if self.source == "netdisk" and resp.status_code == 200 \
                                and "json" in (resp.headers.get("content-type") or "").lower():
                            netdisk_raise_stream_error(resp.read())
                        if resp.status_code == 416:
                            # 服务端不支持该 Range，从头下载
                            dest.unlink(missing_ok=True)
                            existing = 0
                            start = 0
                            mode = "wb"
                            headers = {}
                            with client.stream("GET", dlink, timeout=int(self.cfg.get("timeout", 180))) as resp2:
                                resp2.raise_for_status()
                                start = self._write_stream(resp2, dest, mode, start, fsid, expected, rel)
                        else:
                            if existing and resp.status_code == 206:
                                mode = "ab"
                            elif existing and resp.status_code == 200:
                                dest.unlink(missing_ok=True)
                                mode = "wb"
                                start = 0
                            resp.raise_for_status()
                            start = self._write_stream(resp, dest, mode, start, fsid, expected, rel)
                finally:
                    if limiter:
                        limiter.release()

                actual = dest.stat().st_size if dest.exists() else 0
                if expected and actual != expected:
                    raise SizeMismatch(f"文件大小不符：本地 {actual} 字节，云端 {expected} 字节")
                if self.cfg.get("verify_md5") and item.get("md5"):
                    actual_md5 = md5_of_file(dest)
                    if actual_md5.lower() != str(item["md5"]).lower():
                        raise SizeMismatch("MD5 校验失败")
                self.db.mark_done(fsid, rel, actual)
                apply_local_dates(dest, item, db=self.db, conflict_store=self.date_conflicts)
                with self.lock:
                    self.stats.bytes_done += actual
                if self._limiter:
                    self._limiter.note_success(self._limiter_ceiling)
                self.log(f"[完成] {rel}")
                return True
            except StopRequested:
                raise
            except (LoginRequired, VipRequired) as exc:
                last_error = str(exc)
                self.db.mark_failed(fsid, last_error, self._current_size(dest), attempt)
                self.log(f"[失败] {rel}：{last_error}")
                return False
            except Exception as exc:
                raw = f"{type(exc).__name__}: {exc}"
                append_log(f"[下载原始错误] {rel} 第 {attempt} 次：{raw[:500]}")
                transient = self._is_transient_error(exc)
                rejected = self._is_capacity_rejected(exc)
                if rejected and self._limiter:
                    rejected_seen = True
                    new_limit = self._limiter.reduce()
                    last_error = f"百度限制了同时下载的连接数，已自动降到 {new_limit} 路"
                    delay = 15 + random.uniform(0, 10)
                    with self.lock:
                        self.network_cooldown_until = max(
                            self.network_cooldown_until, time.time() + 12)
                        first_warning = not self._net_warned
                        self._net_warned = True
                    if first_warning:
                        self.log("检测到百度掐断并发连接，已自动减少同时下载数量。"
                                 "速度会慢一些，但能正常下载完成。")
                elif transient:
                    last_error = "连接不稳定，已自动降速重试（百度非会员下载常被限流）"
                    delay = min(3 * (2 ** (attempt - 1)), 30) + random.uniform(0, 2)
                    with self.lock:
                        self.network_cooldown_until = max(
                            self.network_cooldown_until, time.time() + min(delay, 10))
                        first_warning = not self._net_warned
                        self._net_warned = True
                    if first_warning:
                        self.log("检测到连接不稳定，已自动降低请求频率、延长重试间隔。"
                                 "百度非会员单连接通常只有几十 KB/s，属正常限速。")
                else:
                    last_error = self._friendly_error(exc)
                    delay = min(2 * attempt, 8)
                if attempt >= (max_attempts + 5 if rejected_seen else max_attempts):
                    self.db.mark_failed(fsid, last_error, self._current_size(dest), attempt)
                    self.log(f"[放弃] {rel}：{last_error}")
                    return False
                self.log(f"[重试] {rel}：{last_error}，{delay:.0f} 秒后第 {attempt + 1} 次")
                time.sleep(delay)
                if self.stop_event.is_set():
                    raise StopRequested("用户停止")
        return False

    def _write_stream(self, resp, dest: Path, mode: str, start: int, fsid: str,
                      expected: int, rel: str) -> int:
        written = start
        last_persist = 0.0
        with dest.open(mode) as f:
            for chunk in resp.iter_bytes(65536):
                if self.stop_event.is_set():
                    raise StopRequested("用户停止")
                while self.pause_event.is_set() and not self.stop_event.is_set():
                    time.sleep(0.2)
                if self.stop_event.is_set():
                    raise StopRequested("用户停止")
                f.write(chunk)
                written += len(chunk)
                with self.lock:
                    self.stats.written += len(chunk)
                now = time.time()
                if now - last_persist > 3:
                    self.db.update_progress(fsid, written)
                    last_persist = now
        self.db.update_progress(fsid, written)
        return written

    @staticmethod
    def _current_size(dest: Path) -> int:
        try:
            return dest.stat().st_size if dest.exists() else 0
        except Exception:
            return 0

    @staticmethod
    def _friendly_error(exc: Exception) -> str:
        text = str(exc)
        if "50007" in text:
            return "需要会员才能下载该文件（errno=50007）"
        if "timed out" in text.lower() or "timeout" in text.lower():
            return "网络超时，请稍后重试"
        if "decoding" in text.lower() or "protocol" in text.lower():
            return "下载数据异常（可能被百度限流），已自动重试"
        if "connect" in text.lower():
            return "连接中断（可能被百度限流），已自动降速重试"
        if "403" in text:
            return "下载链接已过期或没有权限"
        return text[:200] or exc.__class__.__name__


def verify_local_files(db: Database, cfg: dict, log_cb: Optional[Callable[[str], None]] = None) -> dict:
    """检查本地已下载文件，结果写回任务库；同时把文件时间修正为拍摄时间。"""
    target = Path(cfg["download_dir"])
    result = {"ok": 0, "missing": 0, "size_bad": 0, "md5_bad": 0, "time_fixed": 0,
              "conflicts": []}
    for item in db.all_items():
        if item["status"] != "done":
            continue
        rel = item.get("rel_path") or rel_path_for(item, cfg.get("organize", "年月"))
        p = target / rel
        if not p.exists():
            result["missing"] += 1
            db.mark_failed(item["fsid"], "本地文件不存在", 0, 0)
            if log_cb:
                log_cb(f"[缺失] {rel}")
            continue
        size = p.stat().st_size
        if item.get("size") and size != item["size"]:
            result["size_bad"] += 1
            db.mark_failed(item["fsid"], f"大小不符 {size}/{item['size']}", size, 0)
            if log_cb:
                log_cb(f"[大小不符] {rel}")
            continue
        if cfg.get("verify_md5") and item.get("md5") and md5_of_file(p).lower() != item["md5"].lower():
            result["md5_bad"] += 1
            db.mark_failed(item["fsid"], "MD5 校验失败", size, 0)
            if log_cb:
                log_cb(f"[MD5不符] {rel}")
            continue
        result["ok"] += 1
        # 文件时间与拍摄时间差超过 10 分钟才修正，避免反复无意义写盘
        try:
            mtime = int(p.stat().st_mtime)
        except Exception:
            mtime = 0
        fixed = apply_local_dates(p, item, log_cb=log_cb, rel=rel,
                                  db=db, conflict_store=result["conflicts"])
        if fixed and abs(mtime - fixed) > 600:
            result["time_fixed"] += 1
    if log_cb:
        log_cb(f"校验完成：正常 {result['ok']}，缺失 {result['missing']}，"
               f"大小不符 {result['size_bad']}，MD5 不符 {result['md5_bad']}，"
               f"修正文件时间 {result['time_fixed']}"
               + (f"，日期冲突 {len(result['conflicts'])}（详见冲突清单）" if result["conflicts"] else ""))
    return result


def rebuild_all_dates(db: Database, cfg: dict, log_cb: Optional[Callable[[str], None]] = None,
                      progress_cb: Optional[Callable[[int, int], None]] = None) -> dict:
    """批量补全拍摄日期：只处理「没有拍摄日期」的文件。

    文件本身有 EXIF 拍摄日期的，一律跳过、不改动（用户要求）。
    只对没有拍摄日期的文件，用 文件名 > 文件夹 > 同组 推断补全。
    返回 {scanned, has_exif, fixed, no_date, conflicts:[...]}。
    """
    target = Path(cfg["download_dir"])
    result = {"scanned": 0, "has_exif": 0, "fixed": 0, "no_date": 0, "conflicts": []}
    items = [it for it in db.all_items() if it["status"] == "done"]
    total = len(items)
    for idx, item in enumerate(items, 1):
        rel = item.get("rel_path") or rel_path_for(item, cfg.get("organize", "年月"))
        p = target / rel
        if progress_cb and idx % 50 == 0:
            progress_cb(idx, total)
        if not p.exists():
            continue
        result["scanned"] += 1
        info = resolve_date_sources(item, p, db=db)
        if info["exif"]:
            # 本身已有拍摄日期：跳过，完全不改动
            result["has_exif"] += 1
            continue
        try:
            before = int(p.stat().st_mtime)
        except Exception:
            before = 0
        fixed = apply_local_dates(p, item, log_cb=log_cb, rel=rel,
                                  db=db, conflict_store=result["conflicts"], info=info)
        if fixed > 0:
            if abs(before - fixed) > 60:
                result["fixed"] += 1
        else:
            result["no_date"] += 1
    if progress_cb:
        progress_cb(total, total)
    if log_cb:
        msg = (f"日期补全完成：扫描 {result['scanned']}，其中已有拍摄日期 {result['has_exif']}（未改动），"
               f"本次补全 {result['fixed']}，无法推断 {result['no_date']}")
        if result["conflicts"]:
            msg += f"，日期冲突 {len(result['conflicts'])}"
        log_cb(msg)
    return result


MEDIA_EXT = IMAGE_EXT | VIDEO_EXT


def _infer_local_date(p: Path, group: Optional[tuple]) -> tuple:
    """对没有 EXIF 的本地文件，按 文件名 > 文件夹名 > 同目录相邻文件 推断日期。

    group = (sorted_dates, [(serial, ts) 按 serial 升序], [serial 升序列表])，可为 None。
    返回 (时间戳, 来源描述)；推断不出返回 (0, '')。
    """
    ts, prec, matched = guess_date_from_name(p.name)
    if ts and prec in ("second", "day", "month"):
        return ts, f"文件名[{matched}]"
    if ts and prec == "md":
        fts, _fprec, fmatched = guess_date_from_folder(str(p))
        if fts:
            combined = _combine_md(ts, fts)
            if combined:
                return combined[0], f"月日+文件夹[{fmatched}]"
    fts, _fprec, fmatched = guess_date_from_folder(str(p))
    if fts:
        return fts, f"文件夹[{fmatched}]"
    # 同目录相邻文件：只对带相机序号的文件（DSC_0000318 / IMG_4003 这类）按序号就近取值；
    # 没有序号的无关文件不硬套同组日期，避免乱写时间。
    if group:
        _sorted_dates, serial_pairs, serial_keys = group
        own = _camera_serial(p.name)
        if own is not None and serial_keys:
            i = bisect.bisect_left(serial_keys, own)
            cand = [j for j in (i - 1, i) if 0 <= j < len(serial_keys)]
            if cand:
                best = min(cand, key=lambda j: abs(serial_keys[j] - own))
                return serial_pairs[best][1], f"同组序号{serial_pairs[best][0]}"
    return 0, ""


def scan_dir_dates(root, log_cb=None, progress_cb=None, recursive: bool = True) -> dict:
    """扫描任意目录下所有图片/视频，回写拍摄日期（不依赖任务库）。

    任何来源的文件都能处理，规则与下载流程一致：文件本身有拍摄日期（EXIF）
    就跳过、不改动；没有的，用 本地文件名 > 所在文件夹名 > 同目录相邻文件 推断补全。
    返回 {scanned, has_exif, fixed, no_date}。
    """
    root = Path(root)
    if not root.exists() or not root.is_dir():
        raise FileNotFoundError(str(root))
    files = []
    iterator = root.rglob("*") if recursive else root.iterdir()
    for p in iterator:
        try:
            if p.is_file() and p.suffix.lower() in MEDIA_EXT:
                files.append(p)
        except OSError:
            continue
    total = len(files)
    result = {"scanned": 0, "has_exif": 0, "fixed": 0, "no_date": 0}

    # 第一遍：读取每个文件的 EXIF（只读头部 256KB，避免大文件整段读入拖慢）
    exif_map = {}
    for idx, p in enumerate(files, 1):
        if progress_cb and idx % 100 == 0:
            progress_cb(idx, total)
        try:
            exif_map[str(p)] = read_exif_datetime(p, scan_bytes=262144)
        except Exception:
            exif_map[str(p)] = 0

    # 构建每个目录的「已知日期」缓存（EXIF 优先，其次文件名推断），供同组推断使用
    group_known = {}
    for p in files:
        ts = exif_map.get(str(p)) or 0
        if not ts:
            nts, nprec, _ = guess_date_from_name(p.name)
            if nts and nprec in ("second", "day", "month"):
                ts = nts
        if ts:
            group_known.setdefault(str(p.parent), []).append((p.name, ts))
    group_cache = {}
    for d, known in group_known.items():
        sorted_dates = sorted(t for _n, t in known)
        serial_pairs = sorted(
            ((_camera_serial(n), t) for n, t in known if _camera_serial(n) is not None),
            key=lambda kv: kv[0])
        group_cache[d] = (sorted_dates, serial_pairs, [k for k, _t in serial_pairs])

    # 第二遍：有 EXIF 的跳过不改；没有的按 文件名/文件夹/同组 推断补全
    for p in files:
        result["scanned"] += 1
        if exif_map.get(str(p)):
            result["has_exif"] += 1
            continue
        ts, src = _infer_local_date(p, group_cache.get(str(p.parent)))
        if ts <= 0:
            result["no_date"] += 1
            continue
        try:
            before = int(p.stat().st_mtime)
        except Exception:
            before = 0
        if abs(before - ts) <= 60:
            continue
        try:
            os.utime(p, (ts, ts))
            _win_set_create_time(p, ts)
            result["fixed"] += 1
            if log_cb:
                log_cb(f"[补全] {p.name} → {_fmt_ts(ts)}（{src}）")
        except Exception:
            pass
    if progress_cb:
        progress_cb(total, total)
    if log_cb:
        log_cb(f"目录扫描完成：{total} 个图片/视频，已有拍摄日期 {result['has_exif']}（未改动），"
               f"本次补全 {result['fixed']}，无法推断 {result['no_date']}")
    return result


def write_date_conflict_report(conflicts: list, out_dir: Path) -> Optional[Path]:
    """把日期冲突清单导出为 UTF-8 BOM 的 CSV（Excel 可直接打开）。"""
    if not conflicts:
        return None
    try:
        out_dir = Path(out_dir)
        out_dir.mkdir(parents=True, exist_ok=True)
        out = out_dir / "拍摄日期冲突清单.csv"
        with open(out, "w", encoding="utf-8-sig", newline="") as f:
            f.write("文件名,网盘路径,EXIF日期,推断日期,推断来源\n")
            for r in conflicts:
                def cell(v):
                    return '"' + str(v or "").replace('"', '""') + '"'
                f.write(",".join([
                    cell(r.get("name")), cell(r.get("path")),
                    cell(_fmt_ts(r.get("exif", 0))), cell(_fmt_ts(r.get("inferred", 0))),
                    cell(r.get("source")),
                ]) + "\n")
        return out
    except Exception:
        return None


def human_size(n: int) -> str:
    n = float(n or 0)
    for unit in ("B", "KB", "MB", "GB", "TB"):
        if n < 1024 or unit == "TB":
            return f"{n:.1f} {unit}" if unit != "B" else f"{int(n)} B"
        n /= 1024
    return f"{n:.1f} TB"


_LOG_BUFFER: list[str] = []
_LOG_LOCK = threading.RLock()
_LOG_LAST_FLUSH = 0.0


def append_log(msg: str) -> None:
    """缓冲写盘：下载时日志量很大，逐条开关文件会拖慢主线程，改为攒够一批再写。"""
    global _LOG_LAST_FLUSH
    line = f"[{datetime.now():%Y-%m-%d %H:%M:%S}] {msg}\n"
    with _LOG_LOCK:
        _LOG_BUFFER.append(line)
        now = time.time()
        if len(_LOG_BUFFER) >= 20 or (now - _LOG_LAST_FLUSH) >= 3:
            flush_log_buffer()


def flush_log_buffer() -> None:
    """把缓冲的日志一次性写入磁盘。退出前调用，确保不丢。"""
    global _LOG_LAST_FLUSH
    with _LOG_LOCK:
        if not _LOG_BUFFER:
            return
        chunk = "".join(_LOG_BUFFER)
        _LOG_BUFFER.clear()
        _LOG_LAST_FLUSH = time.time()
    try:
        with LOG_FILE.open("a", encoding="utf-8") as f:
            f.write(chunk)
    except Exception:
        pass
