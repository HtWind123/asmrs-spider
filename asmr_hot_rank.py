#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
从 asmr.one 热榜拉取作品，并将音频、字幕、图片等资源下载到本地。

目录结构：{输出目录}/{RJ号}/… ，子路径优先与 CDN/站点音轨树一致（URL 中 RJ 后的路径），
否则按接口 tracks 树的文件夹层级（标题中的「 / 」分隔）。
每个 RJ 目录下会生成 作品信息.txt（标题、社团/声优、标签）。

流程：
1. POST /api/auth/me — 登录
2. 作品列表（二选一，自动翻页）：
   - 热榜：POST /api/recommender/popular
   - 全部作品（网站 All works）：GET /api/works
3. GET /api/work/{id}、GET /api/tracks/{id}?v=2 — 每部作品资源列表
4. 按 URL 下载到本地

环境变量：ASMR_API_BASE、ASMR_USER、ASMR_PASSWORD、ASMR_INSECURE_SSL

用法：
  python asmr_hot_rank.py -n 10
  python asmr_hot_rank.py -n 20 --source all              # 全部作品（同网站 All works）
  python asmr_hot_rank.py -n 50 --source all --order release --sort desc
  python asmr_hot_rank.py -n 5 -o D:\\asmr_downloads
  python asmr_hot_rank.py -n 3 --list-only
  python asmr_hot_rank.py -n 10 --no-include-non-audio   # 仅音频+字幕，不下载图片
"""

from __future__ import annotations

import argparse
import json
import os
import re
import ssl
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from typing import Any, Dict, List, Optional, Set, Tuple

DEFAULT_API_CANDIDATES = (
    os.environ.get("ASMR_API_BASE", "").strip().rstrip("/"),
    "https://api.asmr-300.com",
    "https://api.asmr-200.com",
)

_REQUEST_MAX_RETRIES = 3


def set_request_retries(n: int) -> None:
    global _REQUEST_MAX_RETRIES
    _REQUEST_MAX_RETRIES = max(1, int(n))


def _build_ssl_context(insecure: bool) -> ssl.SSLContext:
    if insecure:
        ctx = ssl.create_default_context()
        ctx.check_hostname = False
        ctx.verify_mode = ssl.CERT_NONE
        return ctx
    return ssl.create_default_context()


def _request_json(
    method: str,
    url: str,
    *,
    headers: Optional[Dict[str, str]] = None,
    body: Any = None,
    timeout: float = 30.0,
    insecure_ssl: bool = False,
) -> Tuple[int, Any]:
    data = None
    h = {
        "Accept": "application/json, text/plain, */*",
        "Content-Type": "application/json",
        "Origin": "https://asmr.one",
        "Referer": "https://asmr.one/",
        "User-Agent": (
            "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
            "AppleWebKit/537.36 (KHTML, like Gecko) "
            "Chrome/142.0.0.0 Safari/537.36"
        ),
    }
    if headers:
        h.update(headers)
    if body is not None:
        data = json.dumps(body).encode("utf-8")
    req = urllib.request.Request(url, data=data, headers=h, method=method)
    ctx = _build_ssl_context(insecure_ssl)
    try:
        with urllib.request.urlopen(req, timeout=timeout, context=ctx) as resp:
            raw = resp.read().decode("utf-8", errors="replace")
            code = resp.getcode() or 200
    except urllib.error.HTTPError as e:
        raw = e.read().decode("utf-8", errors="replace")
        code = e.code
    try:
        parsed = json.loads(raw) if raw else None
    except json.JSONDecodeError:
        parsed = raw
    return code, parsed


def _request_json_retry(
    method: str,
    url: str,
    *,
    headers: Optional[Dict[str, str]] = None,
    body: Any = None,
    timeout: float = 30.0,
    insecure_ssl: bool = False,
    max_retries: Optional[int] = None,
    retry_backoff: float = 1.0,
) -> Tuple[int, Any]:
    """带重试的 JSON 请求（网络错误与 429/5xx 会退避重试）。"""
    retries = max(1, int(max_retries if max_retries is not None else _REQUEST_MAX_RETRIES))
    last: Any = None
    for attempt in range(retries):
        try:
            code, data = _request_json(
                method,
                url,
                headers=headers,
                body=body,
                timeout=timeout,
                insecure_ssl=insecure_ssl,
            )
            if code in (429, 502, 503, 504) and attempt + 1 < retries:
                time.sleep(retry_backoff * (attempt + 1))
                continue
            return code, data
        except (urllib.error.URLError, TimeoutError, OSError) as e:
            last = e
            if attempt + 1 >= retries:
                raise
            time.sleep(retry_backoff * (attempt + 1))
    if last:
        raise last
    return 0, None


def login(api_base: str, name: str, password: str, insecure_ssl: bool) -> str:
    url = f"{api_base}/api/auth/me"
    code, data = _request_json_retry(
        "POST",
        url,
        body={"name": name, "password": password},
        insecure_ssl=insecure_ssl,
    )
    if code != 200:
        raise RuntimeError(f"登录 HTTP {code}: {data!r}")
    if not isinstance(data, dict):
        raise RuntimeError(f"登录返回非 JSON 对象: {data!r}")
    token = data.get("token")
    if not token:
        err = data.get("error") or data
        raise RuntimeError(f"登录失败（响应中无 token）: {err}")
    return str(token)


def fetch_popular(
    api_base: str,
    bearer_token: str,
    *,
    page: int,
    page_size: int,
    insecure_ssl: bool,
) -> Dict[str, Any]:
    url = f"{api_base}/api/recommender/popular"
    body = {
        "keyword": "",
        "page": page,
        "pageSize": page_size,
        "subtitle": 0,
        "localSubtitledWorks": [],
        "withPlaylistStatus": [],
    }
    code, data = _request_json_retry(
        "POST",
        url,
        headers={"Authorization": f"Bearer {bearer_token}"},
        body=body,
        insecure_ssl=insecure_ssl,
    )
    if code != 200:
        raise RuntimeError(f"获取热榜 HTTP {code}: {data!r}")
    if not isinstance(data, dict):
        raise RuntimeError(f"热榜返回非 JSON 对象: {data!r}")
    if "error" in data and data["error"]:
        raise RuntimeError(f"接口错误: {data['error']}")
    return data


WORK_LIST_ORDERS = (
    "create_date",
    "rating",
    "release",
    "dl_count",
    "price",
    "rate_average_2dp",
    "review_count",
    "id",
    "nsfw",
    "random",
)


def fetch_works_catalog(
    api_base: str,
    bearer_token: str,
    *,
    page: int,
    page_size: int,
    order: str,
    sort: str,
    subtitle: int = 0,
    insecure_ssl: bool = False,
) -> Dict[str, Any]:
    """网站「All works」列表：GET /api/works（与 ASMRManager 一致）。"""
    query = urllib.parse.urlencode(
        {
            "page": str(page),
            "pageSize": str(page_size),
            "subtitle": str(subtitle),
            "order": order,
            "sort": sort,
        }
    )
    url = f"{api_base.rstrip('/')}/api/works?{query}"
    code, data = _request_json_retry(
        "GET",
        url,
        headers={"Authorization": f"Bearer {bearer_token}"},
        insecure_ssl=insecure_ssl,
    )
    if code != 200:
        raise RuntimeError(f"获取全部作品 HTTP {code}: {data!r}")
    if not isinstance(data, dict):
        raise RuntimeError(f"全部作品返回非 JSON 对象: {data!r}")
    if data.get("error"):
        raise RuntimeError(f"接口错误: {data['error']}")
    return data


def fetch_work_list_pages(
    api_base: str,
    bearer_token: str,
    *,
    source: str,
    start_page: int,
    page_size: int,
    max_count: int,
    order: str,
    sort: str,
    insecure_ssl: bool,
    log=None,
) -> Tuple[List[Dict[str, Any]], Dict[str, Any]]:
    """按 source 自动翻页拉取作品列表。source: popular | all"""
    mode = (source or "popular").strip().lower()
    if mode not in ("popular", "all"):
        raise ValueError(f"未知列表来源 {source!r}，请用 popular 或 all")

    works: List[Dict[str, Any]] = []
    last_payload: Dict[str, Any] = {}
    page = max(1, int(start_page))
    need = max(1, int(max_count))
    size = min(max(int(page_size), 1), 100)
    list_label = "热榜" if mode == "popular" else "全部作品"

    while len(works) < need:
        if log:
            log(f"  {list_label} 第 {page} 页 (已收集 {len(works)}/{need}) …")
        if mode == "popular":
            payload = fetch_popular(
                api_base,
                bearer_token,
                page=page,
                page_size=size,
                insecure_ssl=insecure_ssl,
            )
        else:
            payload = fetch_works_catalog(
                api_base,
                bearer_token,
                page=page,
                page_size=size,
                order=order,
                sort=sort,
                insecure_ssl=insecure_ssl,
            )
        last_payload = payload
        batch = payload.get("works") or []
        if not batch:
            break
        works.extend(batch)
        pag = payload.get("pagination") or {}
        total = pag.get("totalCount")
        if len(batch) < size:
            break
        if total is not None and len(works) >= int(total):
            break
        page += 1

    return works[:need], last_payload


def fetch_popular_works(
    api_base: str,
    bearer_token: str,
    *,
    start_page: int,
    page_size: int,
    max_count: int,
    insecure_ssl: bool,
    log=None,
) -> Tuple[List[Dict[str, Any]], Dict[str, Any]]:
    """兼容旧名：等同 fetch_work_list_pages(source='popular')。"""
    return fetch_work_list_pages(
        api_base,
        bearer_token,
        source="popular",
        start_page=start_page,
        page_size=page_size,
        max_count=max_count,
        order="release",
        sort="desc",
        insecure_ssl=insecure_ssl,
        log=log,
    )


def work_numeric_id(source_id: str) -> str:
    """作品 ID 在 API 路径中为数字串，如 RJ01037721 -> 1037721。"""
    digits = re.sub(r"\D", "", source_id or "")
    if not digits:
        raise ValueError(f"无法从 source_id 解析数字 ID: {source_id!r}")
    return str(int(digits))


def fetch_work_get(
    api_base: str,
    bearer_token: str,
    path: str,
    insecure_ssl: bool,
) -> Tuple[int, Any]:
    url = f"{api_base.rstrip('/')}{path}"
    return _request_json_retry(
        "GET",
        url,
        headers={"Authorization": f"Bearer {bearer_token}"},
        insecure_ssl=insecure_ssl,
    )


def fetch_work_info(
    api_base: str,
    bearer_token: str,
    numeric_id: str,
    insecure_ssl: bool,
) -> Dict[str, Any]:
    code, data = fetch_work_get(api_base, bearer_token, f"/api/work/{numeric_id}", insecure_ssl)
    if code == 200 and isinstance(data, dict) and not data.get("error"):
        return data
    code2, data2 = fetch_work_get(api_base, bearer_token, f"/api/workInfo/{numeric_id}", insecure_ssl)
    if code2 == 200 and isinstance(data2, dict) and not data2.get("error"):
        return data2
    raise RuntimeError(f"作品信息 HTTP {code}/{code2}: {data!r} / {data2!r}")


def fetch_tracks_tree(
    api_base: str,
    bearer_token: str,
    numeric_id: str,
    insecure_ssl: bool,
) -> List[Dict[str, Any]]:
    for suffix in ("?v=2", ""):
        code, data = fetch_work_get(
            api_base,
            bearer_token,
            f"/api/tracks/{numeric_id}{suffix}",
            insecure_ssl,
        )
        if code == 200 and isinstance(data, list):
            return data
        if code == 200 and isinstance(data, dict) and data.get("error"):
            continue
    raise RuntimeError(f"音轨列表获取失败 id={numeric_id}: HTTP {code} {data!r}")


_SUBTITLE_EXTS = (".vtt", ".srt", ".lrc", ".ass", ".ssa", ".txt")
_IMAGE_EXTS = (".jpg", ".jpeg", ".png", ".gif", ".webp", ".bmp", ".svg")
_AUDIO_EXTS = (".mp3", ".wav", ".flac", ".m4a", ".ogg", ".opus", ".aac", ".wma")


def _url_basename(url: str) -> str:
    path = urllib.parse.urlparse(url or "").path
    return urllib.parse.unquote(path.rsplit("/", 1)[-1]).lower()


def extract_download_url(node: Dict[str, Any]) -> str:
    """从音轨节点提取下载地址（兼容多种 API 字段名）。"""
    for key in (
        "mediaDownloadUrl",
        "mediaDownloadURL",
        "downloadUrl",
        "downloadURL",
        "url",
        "mediaUrl",
        "mediaURL",
    ):
        v = node.get(key)
        if not v:
            continue
        s = str(v).strip()
        if s.startswith("http://") or s.startswith("https://"):
            return s
    return ""


def infer_media_kind(node_type: str, url: str, title: str) -> str:
    """根据 API type 与文件扩展名推断媒体类别。"""
    t = (node_type or "").strip().lower()
    if t in ("audio", "text", "image", "picture", "img", "folder"):
        if t == "picture":
            return "image"
        if t == "img":
            return "image"
        return t
    name = (_url_basename(url) or (title or "").rsplit("/", 1)[-1]).lower()
    for ext in _AUDIO_EXTS:
        if name.endswith(ext):
            return "audio"
    for ext in _SUBTITLE_EXTS:
        if name.endswith(ext):
            return "text"
    for ext in _IMAGE_EXTS:
        if name.endswith(ext):
            return "image"
    return t or "file"


def flatten_tracks(nodes: Any, prefix: str = "") -> List[Dict[str, Any]]:
    """递归展开 tracks 树，提取带下载地址的叶子。"""
    out: List[Dict[str, Any]] = []
    if not isinstance(nodes, list):
        return out
    for node in nodes:
        if not isinstance(node, dict):
            continue
        raw_type = (node.get("type") or "").strip()
        title = (node.get("title") or "").strip()
        label = f"{prefix}{title}" if prefix else title
        if raw_type == "folder":
            children = node.get("children") or []
            sub = (label + " / ").strip() if label else ""
            out.extend(flatten_tracks(children, sub))
            continue
        url = extract_download_url(node)
        if not url:
            continue
        kind = infer_media_kind(raw_type, url, label or title)
        out.append(
            {
                "type": kind,
                "title": label or title,
                "url": url,
                "size": node.get("size"),
            }
        )
    return out


def categorize_flat_tracks(
    flat: List[Dict[str, Any]],
) -> Tuple[List[Dict[str, Any]], List[Dict[str, Any]], List[Dict[str, Any]], List[Dict[str, Any]]]:
    """将 flatten 结果分为 audio / text / image / other。"""
    audios: List[Dict[str, Any]] = []
    texts: List[Dict[str, Any]] = []
    images: List[Dict[str, Any]] = []
    others: List[Dict[str, Any]] = []
    for x in flat:
        t = (x.get("type") or "").lower()
        if not (x.get("url") or "").strip():
            continue
        if t == "audio":
            audios.append(x)
        elif t == "text":
            texts.append(x)
        elif t == "image":
            images.append(x)
        elif t in ("folder", ""):
            continue
        else:
            others.append(x)
    return audios, texts, images, others


_WIN_INVALID = re.compile(r'[<>:"/\\|?*\x00-\x1f]')
_WIN_RESERVED = {
    "CON", "PRN", "AUX", "NUL",
    *(f"COM{i}" for i in range(1, 10)),
    *(f"LPT{i}" for i in range(1, 10)),
}


def pick_cover(info: Dict[str, Any]) -> Optional[str]:
    for k in ("mainCoverUrl", "samCoverUrl", "thumbnailCoverUrl"):
        v = info.get(k)
        if v:
            return str(v).strip()
    return None


def extract_tag_names(info: Dict[str, Any], work: Dict[str, Any]) -> List[str]:
    raw = info.get("tags") if isinstance(info.get("tags"), list) else None
    if raw is None:
        raw = work.get("tags") or []
    names: List[str] = []
    seen: Set[str] = set()
    for t in raw:
        if isinstance(t, dict):
            n = (t.get("name") or "").strip()
        else:
            n = str(t).strip()
        if n and n not in seen:
            seen.add(n)
            names.append(n)
    return names


def extract_author_lines(info: Dict[str, Any], work: Dict[str, Any]) -> List[str]:
    """社团（circle）与声优（vas）作为作者信息。"""
    lines: List[str] = []
    circle = info.get("circle")
    if isinstance(circle, dict) and circle.get("name"):
        lines.append(f"社团: {str(circle['name']).strip()}")
    else:
        circle_name = (info.get("name") or work.get("name") or "").strip()
        if circle_name:
            lines.append(f"社团: {circle_name}")

    raw_vas = info.get("vas") if isinstance(info.get("vas"), list) else None
    if raw_vas is None:
        raw_vas = work.get("vas") or []
    va_names: List[str] = []
    seen: Set[str] = set()
    for va in raw_vas:
        if not isinstance(va, dict):
            continue
        n = (va.get("name") or "").strip()
        if n and n not in seen:
            seen.add(n)
            va_names.append(n)
    if va_names:
        lines.append("声优: " + "、".join(va_names))
    return lines


def build_work_info_text(
    source_id: str,
    title: str,
    author_lines: List[str],
    tag_names: List[str],
) -> str:
    parts = [
        f"RJ号: {source_id}",
        "",
        "【标题】",
        title,
        "",
        "【作者】",
    ]
    if author_lines:
        parts.extend(author_lines)
    else:
        parts.append("（未获取到社团/声优信息）")
    parts.extend(["", "【标签/分类】"])
    if tag_names:
        parts.extend(f"- {t}" for t in tag_names)
    else:
        parts.append("（无）")
    parts.append("")
    return "\n".join(parts)


def write_work_info_file(
    work_dir: str,
    source_id: str,
    info: Dict[str, Any],
    work: Dict[str, Any],
    *,
    log=None,
) -> None:
    title = (info.get("title") or work.get("title") or source_id).strip()
    text = build_work_info_text(
        source_id,
        title,
        extract_author_lines(info, work),
        extract_tag_names(info, work),
    )
    path = os.path.join(work_dir, WORK_INFO_FILENAME)
    try:
        with open(path, "w", encoding="utf-8") as fp:
            fp.write(text)
        if log:
            log(f"    已写入 {WORK_INFO_FILENAME}")
    except OSError as e:
        if log:
            log(f"    写入 {WORK_INFO_FILENAME} 失败: {e}")


def sanitize_path_component(name: str) -> str:
    s = (name or "").strip().rstrip(". ")
    s = _WIN_INVALID.sub("_", s)
    if s.upper() in _WIN_RESERVED:
        s = f"_{s}"
    return s or "_"


def relative_path_from_url(url: str, source_id: str) -> Optional[str]:
    """从 CDN URL 提取 RJ 号之后的相对路径（与站点打包结构一致）。"""
    sid = (source_id or "").strip()
    if not sid:
        return None
    path = urllib.parse.unquote(urllib.parse.urlparse(url).path)
    upper = path.upper()
    idx = upper.find(sid.upper())
    if idx < 0:
        return None
    rest = path[idx + len(sid) :].lstrip("/\\")
    return rest.replace("\\", "/") if rest else None


def relative_path_for_item(item: Dict[str, Any], source_id: str) -> str:
    url = (item.get("url") or "").strip()
    from_url = relative_path_from_url(url, source_id)
    if from_url:
        parts = [sanitize_path_component(p) for p in from_url.split("/") if p]
        if parts:
            return os.path.join(*parts)
    title = (item.get("title") or "").strip()
    parts = [sanitize_path_component(p) for p in re.split(r"\s*/\s*", title) if p.strip()]
    if parts:
        return os.path.join(*parts)
    return sanitize_path_component(_url_basename(url) or "file")


MANIFEST_NAME = "_download_manifest.json"
WORK_INFO_FILENAME = "作品信息.txt"


def normalize_download_url(url: str) -> str:
    u = (url or "").strip()
    if not u:
        return ""
    p = urllib.parse.urlsplit(u)
    return urllib.parse.urlunsplit((p.scheme, p.netloc, p.path, "", ""))


def parse_expected_size(item: Dict[str, Any]) -> Optional[int]:
    raw = item.get("size")
    if raw is None:
        return None
    try:
        n = int(raw)
        return n if n > 0 else None
    except (TypeError, ValueError):
        return None


def is_local_file_complete(path: str, expected_size: Optional[int]) -> bool:
    if not os.path.isfile(path):
        return False
    try:
        local = os.path.getsize(path)
    except OSError:
        return False
    if local <= 0:
        return False
    if expected_size is not None and expected_size > 0:
        return local == expected_size
    return True


def fetch_remote_size(
    url: str,
    *,
    bearer_token: Optional[str] = None,
    insecure_ssl: bool = False,
    timeout: float = 30.0,
) -> Optional[int]:
    try:
        req = urllib.request.Request(url, headers=_download_headers(bearer_token), method="HEAD")
        ctx = _build_ssl_context(insecure_ssl)
        with urllib.request.urlopen(req, timeout=timeout, context=ctx) as resp:
            cl = resp.headers.get("Content-Length")
            if cl:
                return int(cl)
    except Exception:  # noqa: BLE001 — HEAD 不支持时忽略
        pass
    return None


def dedupe_items_by_url(items: List[Dict[str, Any]]) -> Tuple[List[Dict[str, Any]], int]:
    """同一 URL 只保留一条，避免重复下载相同文件。"""
    out: List[Dict[str, Any]] = []
    seen: Set[str] = set()
    dup = 0
    for item in items:
        url = normalize_download_url(str(item.get("url") or ""))
        if not url:
            continue
        if url in seen:
            dup += 1
            continue
        seen.add(url)
        out.append(item)
    return out, dup


def load_manifest(work_dir: str) -> Dict[str, Any]:
    path = os.path.join(work_dir, MANIFEST_NAME)
    if not os.path.isfile(path):
        return {"version": 1, "files": {}}
    try:
        with open(path, encoding="utf-8") as fp:
            data = json.load(fp)
        if isinstance(data, dict) and isinstance(data.get("files"), dict):
            return data
    except (OSError, json.JSONDecodeError):
        pass
    return {"version": 1, "files": {}}


def save_manifest(work_dir: str, manifest: Dict[str, Any]) -> None:
    path = os.path.join(work_dir, MANIFEST_NAME)
    try:
        with open(path, "w", encoding="utf-8") as fp:
            json.dump(manifest, fp, ensure_ascii=False, indent=2)
    except OSError:
        pass


def cleanup_stale_part_files(work_dir: str) -> int:
    n = 0
    for root, _dirs, files in os.walk(work_dir):
        for name in files:
            if name.endswith(".part"):
                try:
                    os.remove(os.path.join(root, name))
                    n += 1
                except OSError:
                    pass
    return n


def _download_timeout_sec(expected_size: Optional[int]) -> float:
    if expected_size and expected_size > 50 * 1024 * 1024:
        return 600.0
    if expected_size and expected_size > 10 * 1024 * 1024:
        return 300.0
    return 180.0


_PROGRESS_MIN_BYTES = 1024 * 1024
_PROGRESS_INTERVAL_SEC = 2.0


def _format_bytes(n: int) -> str:
    if n >= 1024**3:
        return f"{n / 1024**3:.1f} GB"
    if n >= 1024**2:
        return f"{n / 1024**2:.1f} MB"
    if n >= 1024:
        return f"{n / 1024:.1f} KB"
    return f"{n} B"


def _should_show_download_progress(expected_size: Optional[int]) -> bool:
    return expected_size is None or expected_size >= _PROGRESS_MIN_BYTES


def _emit_download_progress(
    dest_path: str,
    downloaded: int,
    total: Optional[int],
    *,
    final: bool = False,
) -> None:
    name = os.path.basename(dest_path)
    if total and total > 0:
        pct = min(100, downloaded * 100 // total)
        msg = f"    ↓ {name}  {_format_bytes(downloaded)} / {_format_bytes(total)} ({pct}%)"
    else:
        msg = f"    ↓ {name}  {_format_bytes(downloaded)}"
    pad = max(0, 100 - len(msg))
    print(f"\r{msg}{' ' * pad}", end="\n" if final else "", file=sys.stderr, flush=True)


def _download_headers(bearer_token: Optional[str] = None) -> Dict[str, str]:
    h = {
        "User-Agent": (
            "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
            "AppleWebKit/537.36 (KHTML, like Gecko) "
            "Chrome/142.0.0.0 Safari/537.36"
        ),
        "Referer": "https://asmr.one/",
        "Origin": "https://asmr.one",
    }
    if bearer_token:
        h["Authorization"] = f"Bearer {bearer_token}"
    return h


def download_file(
    url: str,
    dest_path: str,
    *,
    bearer_token: Optional[str] = None,
    insecure_ssl: bool = False,
    skip_existing: bool = True,
    expected_size: Optional[int] = None,
    timeout: Optional[float] = None,
    log=None,
) -> str:
    """
    下载单个文件。返回状态：ok / skipped / failed
    已完整下载（大小与预期一致）则跳过，不会重复下载。
    """
    url = normalize_download_url(url)
    if not url:
        return "failed"
    dest_path = os.path.normpath(dest_path)
    exp = expected_size
    if exp is None or exp <= 0:
        exp = fetch_remote_size(url, bearer_token=bearer_token, insecure_ssl=insecure_ssl)
    if skip_existing and is_local_file_complete(dest_path, exp):
        return "skipped"
    parent = os.path.dirname(dest_path)
    if parent:
        os.makedirs(parent, exist_ok=True)
    tmp_path = dest_path + ".part"
    dl_timeout = timeout if timeout is not None else _download_timeout_sec(exp)
    retries = max(1, _REQUEST_MAX_RETRIES)
    last_err: Optional[Exception] = None
    for attempt in range(retries):
        try:
            req = urllib.request.Request(url, headers=_download_headers(bearer_token), method="GET")
            ctx = _build_ssl_context(insecure_ssl)
            with urllib.request.urlopen(req, timeout=dl_timeout, context=ctx) as resp:
                code = resp.getcode() or 200
                if code >= 400:
                    raise urllib.error.HTTPError(url, code, None, resp.headers, None)
                hdr_len = resp.headers.get("Content-Length")
                if hdr_len and (exp is None or exp <= 0):
                    try:
                        exp = int(hdr_len)
                    except ValueError:
                        pass
                show_progress = log is not None and _should_show_download_progress(exp)
                downloaded = 0
                last_progress_at = 0.0
                if show_progress:
                    _emit_download_progress(dest_path, 0, exp)
                    last_progress_at = time.monotonic()
                with open(tmp_path, "wb") as fp:
                    while True:
                        chunk = resp.read(256 * 1024)
                        if not chunk:
                            break
                        fp.write(chunk)
                        downloaded += len(chunk)
                        if show_progress:
                            now = time.monotonic()
                            if (
                                now - last_progress_at >= _PROGRESS_INTERVAL_SEC
                                or (exp and exp > 0 and downloaded >= exp)
                            ):
                                _emit_download_progress(dest_path, downloaded, exp)
                                last_progress_at = now
                if show_progress:
                    _emit_download_progress(dest_path, downloaded, exp, final=True)
            got = os.path.getsize(tmp_path)
            if exp is not None and exp > 0 and got != exp:
                raise OSError(f"大小不符：本地 {got}，预期 {exp}")
            if os.path.isfile(dest_path):
                os.remove(dest_path)
            os.replace(tmp_path, dest_path)
            return "ok"
        except Exception as e:  # noqa: BLE001
            last_err = e
            if os.path.isfile(tmp_path):
                try:
                    os.remove(tmp_path)
                except OSError:
                    pass
            if attempt + 1 < retries:
                time.sleep(1.5 * (attempt + 1))
                continue
            break
    if os.path.isfile(dest_path) and not is_local_file_complete(dest_path, exp):
        try:
            os.remove(dest_path)
        except OSError:
            pass
    if log and last_err:
        if _should_show_download_progress(exp):
            print(file=sys.stderr, flush=True)
        log(f"    下载失败: {os.path.basename(dest_path)} — {last_err}")
    return "failed"


def collect_download_items(
    flat: List[Dict[str, Any]],
    *,
    include_non_audio: bool,
) -> List[Dict[str, Any]]:
    audios, texts, images, others = categorize_flat_tracks(flat)
    items: List[Dict[str, Any]] = []
    items.extend(audios)
    items.extend(texts)
    if include_non_audio:
        items.extend(images)
        items.extend(others)
    return items


def _download_item_once(
    item: Dict[str, Any],
    dest: str,
    rel: str,
    url: str,
    *,
    bearer_token: str,
    insecure_ssl: bool,
    skip_existing: bool,
    manifest: Dict[str, Any],
    work_dir: str,
    download_sleep: float,
    log,
) -> str:
    exp = parse_expected_size(item)
    st = download_file(
        url,
        dest,
        bearer_token=bearer_token,
        insecure_ssl=insecure_ssl,
        skip_existing=skip_existing,
        expected_size=exp,
        log=log,
    )
    if st in ("ok", "skipped"):
        try:
            size = os.path.getsize(dest)
        except OSError:
            size = exp
        manifest["files"][url] = {
            "rel": rel.replace("\\", "/"),
            "size": size,
            "status": st,
        }
        save_manifest(work_dir, manifest)
    if st == "ok" and log:
        log(f"    + {rel}")
    if download_sleep > 0 and st == "ok":
        time.sleep(download_sleep)
    return st


def download_one_work(
    api_base: str,
    bearer_token: str,
    work: Dict[str, Any],
    output_dir: str,
    *,
    insecure_ssl: bool,
    include_non_audio: bool,
    skip_existing: bool,
    fetch_sleep: float,
    download_sleep: float,
    download_cover: bool,
    log,
) -> Dict[str, int]:
    """下载单部作品，返回 {ok, skipped, failed, dup} 计数。"""
    stats = {"ok": 0, "skipped": 0, "failed": 0, "dup": 0}
    source_id = (work.get("source_id") or work.get("sourceId") or "").strip()
    if not source_id:
        log("  跳过：无 RJ 号")
        return stats
    try:
        nid = work_numeric_id(source_id)
    except ValueError as e:
        log(f"  跳过 {source_id!r}: {e}")
        return stats

    work_dir = os.path.join(output_dir, sanitize_path_component(source_id))
    os.makedirs(work_dir, exist_ok=True)
    stale = cleanup_stale_part_files(work_dir)
    if stale and log:
        log(f"  已清理 {stale} 个未完成的 .part 临时文件")

    manifest = load_manifest(work_dir)

    try:
        info = fetch_work_info(api_base, bearer_token, nid, insecure_ssl)
        tree = fetch_tracks_tree(api_base, bearer_token, nid, insecure_ssl)
    except Exception as e:  # noqa: BLE001
        log(f"  作品 {source_id} 元数据拉取失败: {e}")
        return stats

    title = (info.get("title") or work.get("title") or source_id).strip()
    write_work_info_file(work_dir, source_id, info, work, log=log)
    meta_path = os.path.join(work_dir, "_work.json")
    try:
        with open(meta_path, "w", encoding="utf-8") as fp:
            json.dump(
                {
                    "source_id": source_id,
                    "title": title,
                    "api_base": api_base,
                    "numeric_id": nid,
                    "authors": extract_author_lines(info, work),
                    "tags": extract_tag_names(info, work),
                },
                fp,
                ensure_ascii=False,
                indent=2,
            )
    except OSError:
        pass

    if download_cover:
        cover_url = pick_cover(info)
        if cover_url:
            ext = os.path.splitext(urllib.parse.urlparse(cover_url).path)[1] or ".jpg"
            cover_dest = os.path.join(work_dir, f"_cover{ext}")
            st = download_file(
                cover_url,
                cover_dest,
                bearer_token=bearer_token,
                insecure_ssl=insecure_ssl,
                skip_existing=skip_existing,
                log=log,
            )
            stats[st] = stats.get(st, 0) + 1

    flat = flatten_tracks(tree)
    items = collect_download_items(flat, include_non_audio=include_non_audio)
    items, dup_n = dedupe_items_by_url(items)
    stats["dup"] = dup_n
    log(f"  {source_id} — {title[:40]}… 待下载 {len(items)} 个（去重 {dup_n}）")

    used_paths: Set[str] = set()
    pending: List[Tuple[Dict[str, Any], str, str, str]] = []

    def _plan_item(item: Dict[str, Any]) -> Optional[Tuple[str, str, str]]:
        url = normalize_download_url(str(item.get("url") or ""))
        if not url:
            return None
        prev = manifest["files"].get(url)
        if prev and skip_existing:
            prev_rel = str(prev.get("rel") or "").replace("/", os.sep)
            prev_dest = os.path.join(work_dir, prev_rel)
            prev_size = prev.get("size")
            try:
                prev_size = int(prev_size) if prev_size is not None else None
            except (TypeError, ValueError):
                prev_size = None
            if is_local_file_complete(prev_dest, prev_size):
                return None
            rel = prev_rel
            dest = prev_dest
        else:
            rel = relative_path_for_item(item, source_id)
            dest = os.path.normpath(os.path.join(work_dir, rel))
            if dest in used_paths:
                if log:
                    log(f"    跳过路径冲突: {rel}")
                return None
            used_paths.add(dest)
        return rel, dest, url

    for item in items:
        planned = _plan_item(item)
        if not planned:
            url = normalize_download_url(str(item.get("url") or ""))
            if url and skip_existing:
                entry = manifest["files"].get(url)
                prev_rel = str((entry or {}).get("rel") or "").replace("/", os.sep)
                prev_dest = os.path.join(work_dir, prev_rel) if prev_rel else ""
                if entry and is_local_file_complete(prev_dest, entry.get("size")):
                    stats["skipped"] = stats.get("skipped", 0) + 1
            continue
        rel, dest, url = planned
        st = _download_item_once(
            item,
            dest,
            rel,
            url,
            bearer_token=bearer_token,
            insecure_ssl=insecure_ssl,
            skip_existing=skip_existing,
            manifest=manifest,
            work_dir=work_dir,
            download_sleep=download_sleep,
            log=log,
        )
        if st == "failed":
            pending.append((item, rel, dest, url))
        else:
            stats[st] = stats.get(st, 0) + 1

    for retry_round in range(1, 3):
        if not pending:
            break
        if log:
            log(f"  重试第 {retry_round} 轮：{len(pending)} 个未完成文件 …")
        still: List[Tuple[Dict[str, Any], str, str, str]] = []
        for item, rel, dest, url in pending:
            time.sleep(1.0 * retry_round)
            st = _download_item_once(
                item,
                dest,
                rel,
                url,
                bearer_token=bearer_token,
                insecure_ssl=insecure_ssl,
                skip_existing=False,
                manifest=manifest,
                work_dir=work_dir,
                download_sleep=download_sleep,
                log=log,
            )
            if st == "failed":
                still.append((item, rel, dest, url))
            else:
                stats[st] = stats.get(st, 0) + 1
        pending = still

    stats["failed"] = len(pending)
    if pending and log:
        log(f"  仍有 {len(pending)} 个文件下载失败")

    if fetch_sleep > 0:
        time.sleep(fetch_sleep)
    return stats


def download_works(
    api_base: str,
    bearer_token: str,
    works: List[Dict[str, Any]],
    output_dir: str,
    *,
    insecure_ssl: bool,
    include_non_audio: bool,
    skip_existing: bool,
    fetch_sleep: float,
    download_sleep: float,
    download_cover: bool,
    log,
) -> Dict[str, int]:
    total = {"ok": 0, "skipped": 0, "failed": 0, "dup": 0}
    out = os.path.abspath(output_dir)
    os.makedirs(out, exist_ok=True)
    log(f"保存目录: {out}")
    for i, work in enumerate(works, start=1):
        sid = (work.get("source_id") or work.get("sourceId") or "?").strip()
        log(f"[{i}/{len(works)}] {sid}")
        st = download_one_work(
            api_base,
            bearer_token,
            work,
            out,
            insecure_ssl=insecure_ssl,
            include_non_audio=include_non_audio,
            skip_existing=skip_existing,
            fetch_sleep=fetch_sleep,
            download_sleep=download_sleep,
            download_cover=download_cover,
            log=log,
        )
        for k in total:
            total[k] += st.get(k, 0)
    return total


def try_login_bases(
    bases: List[str],
    name: str,
    password: str,
    insecure_ssl: bool,
    log=None,
) -> Tuple[str, str]:
    errors: List[str] = []
    for base in bases:
        try:
            if log:
                log(f"  尝试登录: {base}/api/auth/me …")
            token = login(base, name, password, insecure_ssl)
            if log:
                log(f"  登录成功: {base}")
            return base, token
        except Exception as e:  # noqa: BLE001 — 聚合各域名错误
            errors.append(f"{base}: {e}")
            continue
    msg = "已尝试全部 API 基址均失败:\n" + "\n".join(errors)
    raise RuntimeError(msg)


def try_all_bases(
    bases: List[str],
    name: str,
    password: str,
    page: int,
    page_size: int,
    insecure_ssl: bool,
    log=None,
) -> Tuple[str, str, Dict[str, Any]]:
    """兼容：登录并拉取一页热榜（供旧逻辑调用）。"""
    base, token = try_login_bases(bases, name, password, insecure_ssl, log=log)
    payload = fetch_popular(base, token, page=page, page_size=page_size, insecure_ssl=insecure_ssl)
    return base, token, payload


def format_rows(works: List[Dict[str, Any]], limit: int) -> str:
    lines = []
    for i, w in enumerate(works[:limit], start=1):
        sid = w.get("source_id") or w.get("sourceId") or ""
        title = w.get("title") or ""
        circle = w.get("name") or ""
        dl = w.get("dl_count", w.get("dlCount", ""))
        lines.append(f"{i:>3}. {sid}  |  {title}  |  社团: {circle}  |  下载量: {dl}")
    return "\n".join(lines)


def main() -> None:
    parser = argparse.ArgumentParser(description="从 asmr.one 拉取作品列表并下载到本地")
    parser.add_argument("-n", "--limit", type=int, default=50, help="下载多少部作品（默认 50）")
    parser.add_argument(
        "--source",
        choices=("popular", "all"),
        default="popular",
        help="作品列表来源：popular=热榜（默认），all=网站 All works 全部作品",
    )
    parser.add_argument("--page-size", type=int, default=100, help="列表每页条数（默认 100）")
    parser.add_argument("--page", type=int, default=1, help="列表起始页（默认 1）")
    parser.add_argument(
        "--order",
        default="release",
        choices=WORK_LIST_ORDERS,
        help="仅 --source all 时有效：排序字段（默认 release，与网站一致）",
    )
    parser.add_argument(
        "--sort",
        choices=("asc", "desc"),
        default="desc",
        help="仅 --source all 时有效：升序 asc / 降序 desc（默认 desc）",
    )
    parser.add_argument(
        "-o",
        "--output-dir",
        default="downloads",
        help="本地保存根目录，其下按 RJ 号分子文件夹（默认 downloads）",
    )
    parser.add_argument(
        "--api-base",
        default="",
        help="API 根地址，如 https://api.asmr-300.com",
    )
    parser.add_argument("--user", default=os.environ.get("ASMR_USER", "guest"))
    parser.add_argument("--password", default=os.environ.get("ASMR_PASSWORD", "guest"))
    parser.add_argument("--json", action="store_true", help="输出作品列表 JSON 到 stdout")
    parser.add_argument("--list-only", action="store_true", help="只列出作品，不下载")
    parser.add_argument(
        "--fetch-sleep",
        type=float,
        default=0.25,
        help="每部作品拉取元数据后的间隔（秒）",
    )
    parser.add_argument(
        "--download-sleep",
        type=float,
        default=0.0,
        help="每个文件下载成功后的间隔（秒），防限流",
    )
    parser.add_argument(
        "--include-non-audio",
        action=argparse.BooleanOptionalAction,
        default=True,
        help="同时下载图片、PDF 等（默认开启）",
    )
    parser.add_argument(
        "--no-skip-existing",
        action="store_true",
        help="不跳过已存在的本地文件，强制重新下载",
    )
    parser.add_argument(
        "--no-cover",
        action="store_true",
        help="不下载封面图",
    )
    parser.add_argument("--max-retries", type=int, default=3)
    parser.add_argument(
        "--insecure-ssl",
        action="store_true",
        default=os.environ.get("ASMR_INSECURE_SSL", "").strip() in ("1", "true", "yes"),
    )
    args = parser.parse_args()
    set_request_retries(args.max_retries)
    for stream in (sys.stdout, sys.stderr):
        try:
            stream.reconfigure(encoding="utf-8")
        except (AttributeError, OSError, ValueError):
            pass

    def log(msg: str) -> None:
        print(msg, file=sys.stderr, flush=True)

    candidates: List[str] = []
    if args.api_base.strip():
        candidates.append(args.api_base.strip().rstrip("/"))
    for c in DEFAULT_API_CANDIDATES:
        if c and c not in candidates:
            candidates.append(c)

    log("asmr_hot_rank: 开始…")
    try:
        used_base, token = try_login_bases(
            candidates,
            args.user,
            args.password,
            args.insecure_ssl,
            log=log,
        )
    except Exception as e:
        print(str(e), file=sys.stderr, flush=True)
        sys.exit(1)

    src_label = "热榜" if args.source == "popular" else "全部作品"
    log(f"{src_label}翻页拉取，目标 {args.limit} 条…")
    if args.source == "all" and log:
        log(f"  排序: order={args.order}, sort={args.sort}")
    slice_works, data = fetch_work_list_pages(
        used_base,
        token,
        source=args.source,
        start_page=args.page,
        page_size=min(max(args.page_size, 1), 100),
        max_count=args.limit,
        order=args.order,
        sort=args.sort,
        insecure_ssl=args.insecure_ssl,
        log=log,
    )
    log(f"已收集 {len(slice_works)} 条作品")

    if args.json:
        out = {"api_base": used_base, "pagination": data.get("pagination"), "works": slice_works}
        print(json.dumps(out, ensure_ascii=False, indent=2))

    if args.list_only:
        print(f"API: {used_base}")
        pag = data.get("pagination") or {}
        print(
            f"分页: 第 {pag.get('currentPage', args.page)} 页 / "
            f"每页 {pag.get('pageSize', args.page_size)} / 总计 {pag.get('totalCount', '?')} 条\n"
        )
        print(format_rows(slice_works, args.limit))
        return

    stats = download_works(
        used_base,
        token,
        slice_works,
        args.output_dir,
        insecure_ssl=args.insecure_ssl,
        include_non_audio=args.include_non_audio,
        skip_existing=not args.no_skip_existing,
        fetch_sleep=max(0.0, args.fetch_sleep),
        download_sleep=max(0.0, args.download_sleep),
        download_cover=not args.no_cover,
        log=log,
    )
    log(
        f"全部完成: 新下载 {stats['ok']}，跳过 {stats['skipped']}，"
        f"去重 {stats.get('dup', 0)}，失败 {stats['failed']}"
    )
    if stats["failed"]:
        sys.exit(1)


if __name__ == "__main__":
    main()
