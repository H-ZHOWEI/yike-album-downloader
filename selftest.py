# -*- coding: utf-8 -*-
"""无账号情况下的本地自测：验证清单分页、数据库、断点续传、失败重试。"""
from __future__ import annotations

import hashlib
import http.server
import json
import shutil
import tempfile
import threading
from pathlib import Path

import core
import httpx
from unittest.mock import patch


class RangeHandler(http.server.BaseHTTPRequestHandler):
    DATA = b""

    def do_GET(self):
        data = self.DATA
        rng = self.headers.get("Range")
        if rng and rng.startswith("bytes="):
            s = rng[6:].split("-")[0]
            start = int(s or 0)
            chunk = data[start:]
            self.send_response(206)
            self.send_header("Content-Range", f"bytes {start}-{len(data)-1}/{len(data)}")
            self.send_header("Content-Length", str(len(chunk)))
            self.end_headers()
            self.wfile.write(chunk)
        else:
            self.send_response(200)
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            self.wfile.write(data)

    def log_message(self, *args):
        pass


class FakeResponse:
    def __init__(self, data):
        self._data = data
        self.text = json.dumps(data, ensure_ascii=False)

    def json(self):
        return self._data


class FakeClient:
    def __init__(self, pages):
        self.pages = pages
        self.i = 0

    def get(self, url, params=None, timeout=None):
        if "gettemplatevariable" in url:
            return FakeResponse({"result": {"bdstoken": "test"}})
        if "getuinfo" in url:
            return FakeResponse({"errno": 0})
        page = self.pages[self.i]
        self.i += 1
        return FakeResponse(page)

    def close(self):
        pass


def test_cookie_and_meta():
    c = core.parse_manual_cookie("BAIDUID=abc; BDUSS_BFESS=xyz; other=1")
    assert c["BDUSS_BFESS"] == "xyz"
    item = core.normalize_item({
        "fsid": 123, "path": "/相机/IMG_0001.JPG", "size": 2048,
        "md5": "abc", "shoot_time": 1700000000,
        "extra_info": {"date_time": "2023:11:14 22:13:20"},
    }, "image")
    assert item["fsid"] == "123"
    assert item["media_type"] == "image"
    assert Path(core.rel_path_for(item, "年月")).as_posix().startswith("2023/2023-11/")
    item2 = core.normalize_item({"fsid": 9, "path": "/视频/a.mp4", "size": 10}, "video")
    assert core.media_type(item2) == "video"
    print("[OK] Cookie 解析与文件命名")


def test_manifest_and_db(tmp: Path):
    db = core.Database(tmp / "t.db")
    pages = [
        {"errno": 0, "has_more": 1, "cursor": "c1", "list": [
            {"fsid": 1, "path": "a.jpg", "size": 10, "extra_info": {"date_time": "2024:01:02 03:04:05"}},
            {"fsid": 2, "path": "b.mp4", "size": 20},
        ]},
        {"errno": 0, "has_more": 0, "cursor": "", "list": [
            {"fsid": 1, "path": "a.jpg", "size": 10},
            {"fsid": 3, "path": "c.png", "size": 30},
        ]},
    ]
    original = core.make_client
    core.make_client = lambda cookies, timeout=60: FakeClient(pages)
    try:
        result = core.fetch_manifest({"BDUSS": "x"}, db, "全部", delay=0)
    finally:
        core.make_client = original
    assert result.total == 3 and result.pages == 2
    assert db.stats()["total"] == 3
    assert db.claim_next()["fsid"] == "1"
    db.mark_done("1", "2024/2024-01/x.jpg", 10)
    db.mark_failed("2", "需要会员", 0, 1)
    assert db.stats()["done"] == 1 and db.stats()["failed"] == 1
    assert db.retry_failed() == 1
    db.close()
    print("[OK] 分页清单与任务库")


def test_batch_and_archive(tmp: Path):
    db = core.Database(tmp / "batch.db")
    items = []
    for i, (day, size) in enumerate([("2024:01:05 10:00:00", 100),
                                     ("2024:01:20 10:00:00", 200),
                                     ("2024:03:01 10:00:00", 300)], start=1):
        items.append({
            "fsid": str(i), "path": f"{i}.jpg", "name": f"{i}.jpg", "size": size,
            "md5": "", "date_text": day, "shoot_time": 0,
            "media_type": "image", "ext": ".jpg",
        })
    # normalize_item 会把 date_text 转成 shoot_time
    items = [core.normalize_item({"fsid": it["fsid"], "path": it["path"], "size": it["size"],
                                  "extra_info": {"date_time": it["date_text"]}}, "image") for it in items]
    db.upsert_items(items)
    filters = {"date_from": "2024-01-01", "date_to": "2024-01-31",
               "max_count": 2, "max_gb": 0, "order": "最早优先"}
    preview = db.preview_batch(filters)
    assert preview["count"] == 2 and preview["size"] == 300
    info = db.prepare_batch(filters)
    assert info["count"] == 2 and info["batch_id"]
    claimed = db.claim_next(info["batch_id"])
    assert claimed["fsid"] == "1"
    db.mark_done("1", "1.jpg", 100)
    assert db.batch_stats(info["batch_id"])["done"] == 1
    assert db.archive_done(info["batch_id"]) == 1
    assert db.stats().get("archived") == 1
    assert db.preview_batch(filters)["count"] == 1
    # 刷新完整清单后，已备份走的文件不能被重置回待下载（否则会被重复下载）
    db.upsert_items(items)
    assert db.all_items()[0]["status"] == "archived"
    assert db.stats().get("archived") == 1
    assert db.preview_batch(filters)["count"] == 1
    db.close()
    print("[OK] 分批筛选与备份归档")


def test_download_and_resume(tmp: Path):
    data = bytes(range(256)) * 4096  # 1 MB
    handler = type("H", (RangeHandler,), {"DATA": data})
    server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), handler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    url = f"http://127.0.0.1:{server.server_port}/file.bin"

    dl_dir = tmp / "download"
    dl_dir.mkdir()
    cfg = dict(core.DEFAULT_CONFIG)
    cfg["download_dir"] = str(dl_dir)
    cfg["concurrency"] = 1
    cfg["retries"] = 2
    cfg["organize"] = "不分类"

    db = core.Database(tmp / "dl.db")
    db.upsert_items([{
        "fsid": "77", "path": "x.bin", "name": "x.bin", "size": len(data),
        "md5": hashlib.md5(data).hexdigest(), "date_text": "", "shoot_time": 0,
        "media_type": "image", "ext": ".bin",
    }])
    original = core.get_download_link
    core.get_download_link = lambda client, fsid: url
    try:
        eng = core.DownloadEngine({"BDUSS": "x"}, db, cfg,
                                  log_cb=lambda m: None, stats_cb=lambda s: None)
        eng.start()
        eng.wait(timeout=20)
        p = dl_dir / core.rel_path_for(db.all_items()[0], "不分类")
        assert p.exists() and p.read_bytes() == data, "首次下载内容不一致"

        # 模拟中断：删掉一半文件，重新下载
        p.write_bytes(data[:len(data) // 2])
        db.reset_all()
        eng2 = core.DownloadEngine({"BDUSS": "x"}, db, cfg,
                                   log_cb=lambda m: None, stats_cb=lambda s: None)
        eng2.start()
        eng2.wait(timeout=20)
        assert p.read_bytes() == data, "断点续传内容不一致"
    finally:
        core.get_download_link = original
        db.close()
        server.shutdown()
    print("[OK] 下载与断点续传")


def test_vip_error(tmp: Path):
    db = core.Database(tmp / "vip.db")
    db.upsert_items([{
        "fsid": "88", "path": "v.mp4", "name": "v.mp4", "size": 100,
        "md5": "", "date_text": "", "shoot_time": 0,
        "media_type": "video", "ext": ".mp4",
    }])
    cfg = dict(core.DEFAULT_CONFIG)
    cfg["download_dir"] = str(tmp / "vip")
    cfg["concurrency"] = 1
    cfg["retries"] = 1
    original = core.get_download_link

    def raise_vip(client, fsid):
        raise core.VipRequired("需要会员才能下载该文件（errno=50007）")

    core.get_download_link = raise_vip
    try:
        eng = core.DownloadEngine({"BDUSS": "x"}, db, cfg, log_cb=lambda m: None)
        eng.start()
        eng.wait(timeout=10)
        assert db.stats()["failed"] == 1
        assert "50007" in db.failed_items()[0]["error"]
    finally:
        core.get_download_link = original
        db.close()
    print("[OK] 会员错误提示")


def test_transient_errors():
    assert core.DownloadEngine._is_transient_error(httpx.ConnectError("boom"))
    assert core.DownloadEngine._is_transient_error(httpx.ReadTimeout("timeout"))
    assert core.DownloadEngine._is_transient_error(Exception("disconnected"))
    assert not core.DownloadEngine._is_transient_error(core.VipRequired("vip"))
    assert not core.DownloadEngine._is_transient_error(core.LoginRequired("login"))
    assert not core.DownloadEngine._is_transient_error(core.ApiError(50007, "vip"))
    print("[OK] 临时网络错误分类")


def test_file_dates(tmp):
    """下载后把文件时间回写成拍摄时间（EXIF 优先，云端时间兜底）。"""
    p = tmp / "IMG_TEST.JPG"
    p.write_bytes(b"\xff\xd8\xff\xe1" + b"Exif\x00\x00" + b"x" * 32 +
                  b"2024:05:01 08:30:00" + b"\x00" * 64)
    item = {"shoot_time": 1700000000}
    ts = core.read_exif_datetime(p)
    assert ts > 0, "EXIF 时间解析失败"
    applied = core.apply_local_dates(p, item)
    assert applied == ts
    assert abs(p.stat().st_mtime - ts) < 2
    # 没有 EXIF 的文件回落到云端记录时间
    p2 = tmp / "IMG_NOEXIF.JPG"
    p2.write_bytes(b"\xff\xd8" + b"\x00" * 100)
    applied2 = core.apply_local_dates(p2, item)
    assert applied2 == 1700000000
    assert abs(p2.stat().st_mtime - 1700000000) < 2
    print("[OK] 文件拍摄时间回写")


def test_adaptive_limiter():
    """百度掐断并发连接时的自动降路数与恢复。"""
    lim = core.AdaptiveLimiter(8)
    assert lim.limit == 8
    lim.acquire(); lim.acquire()
    assert lim.reduce() == 7
    assert lim.reduce() == 6
    lim.release(); lim.release()
    for _ in range(30):
        lim.acquire(); lim.release(); lim.note_success(8)
    assert lim.limit == 7

    assert core.DownloadEngine._is_capacity_rejected(httpx.RemoteProtocolError(
        "peer closed connection without sending complete message body "
        "(received 0 bytes, expected 1024)"))
    assert not core.DownloadEngine._is_capacity_rejected(httpx.ReadTimeout("timeout"))
    assert not core.DownloadEngine._is_capacity_rejected(core.VipRequired("vip"))
    print("[OK] 并发闸门与掐断识别")


def test_album_manifest(tmp):
    """指定相册：相册列表分页、相册内文件分页、范围过滤、独立任务库。"""
    albums_page1 = {
        "errno": 0, "has_more": 1, "cursor": "ac2",
        "list": [{"album_id": "111", "tid": "t1", "title": "旅行", "amount": 3}],
    }
    albums_page2 = {
        "errno": 0, "has_more": 0, "cursor": "",
        "list": [{"album_id": "222", "tid": "t2", "title": "家人", "amount": 2}],
    }
    files_page1 = {
        "errno": 0, "has_more": 1, "cursor": "fc2",
        "list": [
            {"fsid": "a1", "path": "/a1.jpg", "size": 10, "shoot_time": 1700000000},
            {"fsid": "a2", "path": "/a2.mp4", "size": 20, "is_video": 1, "shoot_time": 1700000001},
        ],
    }
    files_page2 = {
        "errno": 0, "has_more": 0, "cursor": "",
        "list": [{"fsid": "a3", "path": "/a3.jpg", "size": 30, "shoot_time": 1700000002}],
    }

    class Resp:
        def __init__(self, data):
            self._data = data

        def json(self):
            return self._data

    class FakeClient:
        def __init__(self):
            self.album_calls = 0
            self.file_calls = 0

        def get(self, url, params=None, headers=None, timeout=None):
            assert url.endswith(core.ALBUM_LIST_ENDPOINT)
            assert params["clienttype"] == "70" and params["limit"] == "100"
            self.album_calls += 1
            return Resp(albums_page1 if self.album_calls == 1 else albums_page2)

        def post(self, url, params=None, data=None, headers=None, timeout=None):
            assert url.endswith(core.ALBUM_FILES_ENDPOINT)
            assert data["album_id"] == "111"
            self.file_calls += 1
            return Resp(files_page1 if self.file_calls == 1 else files_page2)

        def close(self):
            pass

    fake = FakeClient()
    with patch.object(core, "make_client", return_value=fake):
        albums = core.list_albums({"BDUSS": "x"})
        assert [a["album_id"] for a in albums] == ["111", "222"]
        assert fake.album_calls == 2
        db = core.Database(tmp / "album111.db")
        db.upsert_items([{"fsid": "old", "path": "/old.jpg", "name": "old.jpg", "size": 1,
                          "md5": "", "date_text": "", "shoot_time": 0,
                          "media_type": "image", "ext": ".jpg", "rel_path": "old.jpg"}])
        r = core.fetch_album_manifest({"BDUSS": "x"}, db, "111",
                                      scope="仅照片", delay=0)
        assert r.total == 3 and r.photos == 2 and r.videos == 0
        assert fake.file_calls == 2
        statuses = {i["fsid"]: i["status"] for i in db.all_items()}
        assert statuses["a1"] == "pending" and statuses["old"] == "skipped"
        db.close()
    print("[OK] 指定相册清单与独立任务库")


def test_smart_dates(tmp):
    """智能日期推断：文件名/文件夹/同组/冲突检测/清单导出。"""
    import datetime as _dt
    # 文件名各格式
    cases = {
        "IMG20231220093822.jpg": "2023-12-20 09:38:22",
        "IMG_20241127_205244.jpg": "2024-11-27 20:52:44",
        "mmexport1730782346002.jpg": "2024-11-05 12:52:26",
        "Screenshot_2023-10-24-23-46-00-137.jpg": "2023-10-24 23:46:00",
        "101128_141224_38.jpg": "2010-11-28 14:12:24",
        "PIC_20230116_232326835.jpg": "2023-01-16 23:23:26",
    }
    for name, expected in cases.items():
        ts, prec, _ = core.guess_date_from_name(name)
        assert prec == "second" and _dt.datetime.fromtimestamp(ts).strftime("%Y-%m-%d %H:%M:%S") == expected, name
    # 纯相机序号不应被误判
    for name in ("DSC_0000318.jpg", "IMG_4003.JPG", "6f6806d94c9a86821ac56c081b65e68c.jpg"):
        ts, prec, _ = core.guess_date_from_name(name)
        assert prec == "none", (name, prec)
    # 文件夹补年（月日 + 年月目录）
    md, p, _ = core.guess_date_from_name("图像0805_20.jpg")
    assert p == "md"
    fts, fp, _ = core.guess_date_from_folder("/照片/2026-08/图像0805_20.jpg")
    assert fp == "month"
    combined = core._combine_md(md, fts)
    assert combined and _dt.datetime.fromtimestamp(combined[0]).strftime("%Y-%m-%d") == "2026-08-05"
    # 同组推断
    db = core.Database(tmp / "smart_dates.db")
    db.upsert_items([
        {"fsid": "s1", "path": "/照片/2011/DSC_0000316.JPG", "name": "DSC_0000316.JPG", "shoot_time": 1309478400},
        {"fsid": "s2", "path": "/照片/2011/DSC_0000318.JPG", "name": "DSC_0000318.JPG", "shoot_time": 0},
    ])
    item = {"fsid": "s2", "path": "/照片/2011/DSC_0000318.JPG", "name": "DSC_0000318.JPG", "shoot_time": 0}
    dest = tmp / "DSC_0000318.JPG"
    dest.write_bytes(b"x")
    info = core.resolve_date_sources(item, dest, db=db)
    assert info["inferred"] and info["source"].startswith("同组"), info
    db.close()

    # 关键规则：文件本身有拍摄日期 -> 直接采用，不推断、不改动
    exif_dest = tmp / "IMG20231220093822.jpg"
    exif_dest.write_bytes(b"Exif\x00\x00 2020:01:02 03:04:05 JPEG")
    exif_item = {"fsid": "e1", "path": "/照片/2023/IMG20231220093822.jpg",
                 "name": "IMG20231220093822.jpg", "shoot_time": 1700000000}
    ei = core.resolve_date_sources(exif_item, exif_dest)
    assert ei["exif"] == int(_dt.datetime(2020, 1, 2, 3, 4, 5).timestamp()), ei
    assert ei["final"] == ei["exif"] and ei["inferred"] == 0 and ei["conflict"] is False, ei

    # 批量补全：有拍摄日期的跳过（has_exif），没拍摄日期的才补（fixed）
    dl = tmp / "rebuild_dl"
    dl.mkdir(exist_ok=True)
    a_bytes = b"Exif\x00\x00 2020:01:02 03:04:05 JPEG"
    b_bytes = b"no-exif-here"
    (dl / "a.jpg").write_bytes(a_bytes)
    (dl / "b.jpg").write_bytes(b_bytes)
    db2 = core.Database(tmp / "rebuild.db")
    db2.upsert_items([
        {"fsid": "r1", "path": "/p/IMG20231220093822.jpg", "name": "IMG20231220093822.jpg",
         "size": len(a_bytes), "md5": "", "date_text": "", "shoot_time": 0,
         "media_type": "photo", "ext": "jpg", "rel_path": "a.jpg"},
        {"fsid": "r2", "path": "/p/IMG_20241127_205244.jpg", "name": "IMG_20241127_205244.jpg",
         "size": len(b_bytes), "md5": "", "date_text": "", "shoot_time": 0,
         "media_type": "photo", "ext": "jpg", "rel_path": "b.jpg"},
    ])
    db2.conn.execute("UPDATE items SET status='done'")
    db2.conn.commit()
    rb = core.rebuild_all_dates(db2, {"download_dir": str(dl), "organize": "年月"})
    assert rb["has_exif"] == 1 and rb["fixed"] >= 1, rb
    db2.close()
    print("[OK] 智能日期推断")


def test_scan_dir_dates(tmp):
    """扫描任意目录补全日期：有EXIF不改、无EXIF按文件名/文件夹/同组补、无关文件不硬套。"""
    import datetime as _dt
    root = tmp / "scan_dir"
    (root / "2026-08").mkdir(parents=True, exist_ok=True)
    (root / "grp").mkdir(parents=True, exist_ok=True)

    def w(p, data):
        p.write_bytes(data)

    w(root / "a_has_exif.jpg", b"Exif\x00\x00 2020:01:02 03:04:05 JPEG")
    w(root / "IMG20231220093822.jpg", b"\xff\xd8 no exif")
    w(root / "2026-08" / "图像0805_20.jpg", b"\xff\xd8 no exif")
    w(root / "grp" / "DSC_0000316.JPG", b"Exif\x00\x00 2011:07:01 12:00:00 JPEG")
    w(root / "grp" / "DSC_0000318.JPG", b"\xff\xd8 no exif")
    w(root / "abc.jpg", b"\xff\xd8 nothing")
    before = {p.name: int(p.stat().st_mtime) for p in root.rglob("*") if p.is_file()}

    res = core.scan_dir_dates(root)
    assert res["scanned"] == 6 and res["has_exif"] == 2 and res["fixed"] == 3 and res["no_date"] == 1, res

    def mts(name):
        p = next(x for x in root.rglob(name))
        return _dt.datetime.fromtimestamp(p.stat().st_mtime).strftime("%Y-%m-%d %H:%M:%S")

    assert mts("IMG20231220093822.jpg") == "2023-12-20 09:38:22"
    assert mts("图像0805_20.jpg").startswith("2026-08-05")
    assert mts("DSC_0000318.JPG") == "2011-07-01 12:00:00"
    # 有 EXIF 的、以及无关的无日期文件都不应被改动
    for name in ("a_has_exif.jpg", "DSC_0000316.JPG", "abc.jpg"):
        p = next(x for x in root.rglob(name))
        assert int(p.stat().st_mtime) == before[name], name
    print("[OK] 目录扫描补全日期")


def main():
    tmp = Path(tempfile.mkdtemp(prefix="yike-selftest-"))
    try:
        test_cookie_and_meta()
        test_manifest_and_db(tmp)
        test_batch_and_archive(tmp)
        test_download_and_resume(tmp)
        test_vip_error(tmp)
        test_transient_errors()
        test_file_dates(tmp)
        test_adaptive_limiter()
        test_album_manifest(tmp)
        test_smart_dates(tmp)
        test_scan_dir_dates(tmp)
        print("全部自测通过")
    finally:
        shutil.rmtree(tmp, ignore_errors=True)


if __name__ == "__main__":
    main()
