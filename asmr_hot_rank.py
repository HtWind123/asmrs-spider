#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
抓取 asmr.one 站点的「热门推荐」列表（与站点前端调用的接口一致）。

流程（参考开源客户端实现）：
1. POST {api_base}/api/auth/me  — 使用账号密码换取 JWT
2. POST {api_base}/api/recommender/popular — 携带 Authorization 获取热门作品
3. （生成 SQL 时）GET {api_base}/api/work/{id} — 作品详情（封面、标签等）
4. （生成 SQL 时）GET {api_base}/api/tracks/{id}?v=2 — 音轨树，展开后取 mediaDownloadUrl

环境变量（可选）：
  ASMR_API_BASE   例如 https://api.asmr-300.com（末尾不要斜杠）
  ASMR_USER       默认 guest
  ASMR_PASSWORD   默认 guest
  ASMR_SNOWFLAKE_WORKER       雪花 workerId，0–31，默认 1
  ASMR_SNOWFLAKE_DATACENTER   雪花 datacenterId，0–31，默认 1
  ASMR_SNOWFLAKE_EPOCH_MS     雪花纪元（毫秒），需与 Java 侧一致时自行配置
  ASMR_INSECURE_SSL           设为 1 时跳过 TLS 校验（排障）

用法示例：
  python asmr_hot_rank.py
  python asmr_hot_rank.py -n 20 --json
  python asmr_hot_rank.py --api-base https://api.asmr-300.com
  python asmr_hot_rank.py -n 5 --sql-output import_hot.sql
  python asmr_hot_rank.py -n 5 --excel-output hot.xlsx
  python asmr_hot_rank.py -n 5 --sql-output import_hot.sql --excel-output hot.xlsx

  导出 Excel 需安装：pip install openpyxl

生成 SQL 时的表映射（与你的 Navicat 导出结构一致）：
  app_video_group   一条热榜作品；group_id 雪花（rj 存完整 RJ 号）
  app_video           每条音轨；video_id 雪花；group_id 与作品一致
  app_video_tag       tag_id 雪花（同一接口 tag id 在本批次内映射为同一雪花）
  app_video_group_tag   作品与标签
  app_author            author_id 雪花（同一 vas id 在本批次内映射为同一雪花）
  app_video_group_author  作品与声优

  主键与 Java IdType.ASSIGN_ID 同属长整型雪花风格（同一 SnowflakeIdGenerator：group / tag / author / video）。
"""

from __future__ import annotations

import argparse
import json
import os
import re
import ssl
import sys
import threading
import time
import urllib.error
import urllib.request
from typing import Any, Dict, List, Optional, Tuple

DEFAULT_API_CANDIDATES = (
    os.environ.get("ASMR_API_BASE", "").strip().rstrip("/"),
    "https://api.asmr-300.com",
    "https://api.asmr-200.com",
)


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


def login(api_base: str, name: str, password: str, insecure_ssl: bool) -> str:
    url = f"{api_base}/api/auth/me"
    code, data = _request_json(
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
    code, data = _request_json(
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
    return _request_json(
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


def flatten_tracks(nodes: Any, prefix: str = "") -> List[Dict[str, Any]]:
    """递归展开 tracks 树，提取带下载地址的叶子。"""
    out: List[Dict[str, Any]] = []
    if not isinstance(nodes, list):
        return out
    for node in nodes:
        if not isinstance(node, dict):
            continue
        t = (node.get("type") or "").strip()
        title = (node.get("title") or "").strip()
        label = f"{prefix}{title}" if prefix else title
        if t == "folder":
            children = node.get("children") or []
            sub = (label + " / ").strip() if label else ""
            out.extend(flatten_tracks(children, sub))
            continue
        url = node.get("mediaDownloadUrl") or node.get("mediaDownloadURL") or ""
        if not url:
            continue
        out.append(
            {
                "type": t,
                "title": label or title,
                "url": str(url).strip(),
                "size": node.get("size"),
            }
        )
    return out


def sql_escape_str(value: Optional[str]) -> str:
    if value is None:
        return "NULL"
    s = str(value)
    s = s.replace("\\", "\\\\").replace("'", "''").replace("\n", "\\n").replace("\r", "\\r")
    return f"'{s}'"


class SnowflakeIdGenerator:
    """
    64 位雪花 ID（常见 Twitter 布局：41 位毫秒时间差 + 5 datacenter + 5 worker + 12 序列）。
    与 MyBatis-Plus IdType.ASSIGN_ID 同属「长整型、时间有序」一类；本项目中 **group_id / tag_id / author_id / video_id**
    可共用同一实例顺序取号（与 Java 位级完全一致需 epoch/worker/datacenter 对齐）。
    """

    _tw_epoch_ms = 1288834974657  # Twitter 常用纪元，可作默认

    def __init__(
        self,
        worker_id: int = 1,
        datacenter_id: int = 1,
        epoch_ms: Optional[int] = None,
    ):
        self._lock = threading.Lock()
        self._epoch = int(epoch_ms) if epoch_ms is not None else self._tw_epoch_ms
        self._worker = int(worker_id) & 0x1F
        self._dc = int(datacenter_id) & 0x1F
        self._seq = 0
        self._last_ms = -1

    def next_id(self) -> int:
        with self._lock:
            ms = int(time.time() * 1000)
            if ms < self._last_ms:
                raise RuntimeError("系统时钟回拨，无法生成雪花 ID，请稍后重试")
            if ms == self._last_ms:
                self._seq = (self._seq + 1) & 0xFFF
                if self._seq == 0:
                    while ms <= self._last_ms:
                        ms = int(time.time() * 1000)
            else:
                self._seq = 0
            self._last_ms = ms
            delta = ms - self._epoch
            if delta < 0:
                raise RuntimeError(f"当前时间早于雪花纪元 epoch_ms={self._epoch}，请调大纪元或检查本机时间")
            part_ts = delta & ((1 << 41) - 1)
            return (part_ts << 22) | (self._dc << 17) | (self._worker << 12) | self._seq


def build_group_desc(work: Dict[str, Any], info: Dict[str, Any]) -> Optional[str]:
    parts: List[str] = []
    name = info.get("name") or work.get("name")
    if not name:
        circ = info.get("circle")
        if isinstance(circ, dict) and circ.get("name"):
            name = circ.get("name")
    if name:
        parts.append(f"社团: {name}")
    su = info.get("source_url") or info.get("sourceURL")
    if su:
        parts.append(f"来源: {su}")
    if info.get("work_attributes"):
        parts.append(str(info.get("work_attributes")))
    if info.get("age_category_string"):
        parts.append(str(info.get("age_category_string")))
    if not parts:
        return None
    return "\n".join(parts)


def try_all_bases(
    bases: List[str],
    name: str,
    password: str,
    page: int,
    page_size: int,
    insecure_ssl: bool,
    log=None,
) -> Tuple[str, str, Dict[str, Any]]:
    errors: List[str] = []
    for base in bases:
        try:
            if log:
                log(f"  尝试登录: {base}/api/auth/me …")
            token = login(base, name, password, insecure_ssl)
            if log:
                log(f"  登录成功，请求热榜: {base}/api/recommender/popular …")
            payload = fetch_popular(base, token, page=page, page_size=page_size, insecure_ssl=insecure_ssl)
            return base, token, payload
        except Exception as e:  # noqa: BLE001 — 聚合各域名错误
            errors.append(f"{base}: {e}")
            continue
    msg = "已尝试全部 API 基址均失败:\n" + "\n".join(errors)
    raise RuntimeError(msg)


def format_rows(works: List[Dict[str, Any]], limit: int) -> str:
    lines = []
    for i, w in enumerate(works[:limit], start=1):
        sid = w.get("source_id") or w.get("sourceId") or ""
        title = w.get("title") or ""
        circle = w.get("name") or ""
        dl = w.get("dl_count", w.get("dlCount", ""))
        lines.append(f"{i:>3}. {sid}  |  {title}  |  社团: {circle}  |  下载量: {dl}")
    return "\n".join(lines)


def extract_tags(work: Dict[str, Any], info: Dict[str, Any]) -> List[Tuple[int, str]]:
    out: List[Tuple[int, str]] = []
    raw = info.get("tags") if isinstance(info.get("tags"), list) else None
    if raw is None:
        raw = work.get("tags") or []
    for t in raw:
        if not isinstance(t, dict):
            continue
        tid = t.get("id")
        name = (t.get("name") or "").strip()
        if tid is None or not name:
            continue
        try:
            out.append((int(tid), name))
        except (TypeError, ValueError):
            continue
    return out


def _parse_author_id(raw: Any) -> Optional[int]:
    """将接口 vas[].id 转为 bigint，无法解析则跳过。"""
    if raw is None:
        return None
    if isinstance(raw, bool):
        return None
    if isinstance(raw, int):
        return raw if raw >= 0 else None
    s = str(raw).strip()
    if s.isdigit():
        return int(s)
    digits = re.sub(r"\D", "", s)
    if digits:
        try:
            return int(digits)
        except ValueError:
            return None
    return None


def extract_authors(work: Dict[str, Any], info: Dict[str, Any]) -> List[Tuple[int, str]]:
    """从作品详情 / 热榜条目的 vas 提取 (author_id, author_name)（同一作品内去重、保序）。"""
    raw = info.get("vas") if isinstance(info.get("vas"), list) else None
    if raw is None:
        raw = work.get("vas") or []
    seen: set[int] = set()
    out: List[Tuple[int, str]] = []
    for va in raw:
        if not isinstance(va, dict):
            continue
        aid = _parse_author_id(va.get("id"))
        if aid is None or aid in seen:
            continue
        seen.add(aid)
        name = (va.get("name") or "").strip()
        out.append((aid, name))
    return out


def pick_cover(info: Dict[str, Any]) -> Optional[str]:
    for k in ("mainCoverUrl", "samCoverUrl", "thumbnailCoverUrl"):
        v = info.get(k)
        if v:
            return str(v).strip()
    return None


def _subtitle_for_audio_index(
    texts: List[Dict[str, Any]],
    audio_index_zero: int,
    num_audios: int,
) -> Tuple[str, str]:
    """
    为第 audio_index_zero 条（从 0 计）音频匹配字幕/文本：
    - 无 text：空
    - text 条数与音频条数相同：按下标一一对应
    - 仅 1 条 text：全作共用（整轨字幕包常见）
    - 否则：按下标对齐到用尽为止，其余音频无字幕；多出的 text 在分集表中单独成行
    """
    if not texts:
        return "", ""
    n_t = len(texts)
    if num_audios <= 0:
        return "", ""
    if n_t == num_audios:
        t = texts[audio_index_zero]
    elif n_t == 1:
        t = texts[0]
    elif audio_index_zero < n_t:
        t = texts[audio_index_zero]
    else:
        return "", ""
    st = (t.get("title") or "").strip()
    su = (t.get("url") or "").strip()
    return st, su


def collect_excel_rows(
    api_base: str,
    bearer_token: str,
    works: List[Dict[str, Any]],
    *,
    insecure_ssl: bool,
    sleep_sec: float,
    include_non_audio: bool,
    max_urls_per_work: int,
    log,
) -> Tuple[List[Dict[str, str]], List[Dict[str, str]]]:
    """返回 (热榜汇总行, 分集明细行)。分集：每条有 URL 的音频一行，含分集标题与匹配到的字幕标题/URL。"""
    rows: List[Dict[str, str]] = []
    episode_rows: List[Dict[str, str]] = []
    ep_global = 0
    n = 0
    for work in works:
        source_id = (work.get("source_id") or work.get("sourceId") or "").strip()
        if not source_id:
            log("  [excel] 跳过无 source_id 的条目")
            continue
        try:
            nid = work_numeric_id(source_id)
        except ValueError as e:
            log(f"  [excel] 跳过 {source_id!r}: {e}")
            continue
        try:
            if log:
                log(f"  [excel] 拉取 {source_id} …")
            info = fetch_work_info(api_base, bearer_token, nid, insecure_ssl)
            tree = fetch_tracks_tree(api_base, bearer_token, nid, insecure_ssl)
        except Exception as e:  # noqa: BLE001
            log(f"  [excel] 作品 {source_id} 失败，已跳过: {e}")
            time.sleep(sleep_sec)
            continue
        time.sleep(sleep_sec)

        flat = flatten_tracks(tree)
        audios = [x for x in flat if x.get("type") == "audio"]
        texts = [x for x in flat if x.get("type") == "text" and x.get("url")]
        extras: List[Dict[str, Any]] = []
        if include_non_audio:
            for x in flat:
                t = x.get("type")
                if t not in ("audio", "text", "folder", ""):
                    extras.append(x)

        title = (info.get("title") or work.get("title") or source_id).strip()
        circle = (info.get("name") or work.get("name") or "").strip()
        if not circle:
            circ = info.get("circle")
            if isinstance(circ, dict) and circ.get("name"):
                circle = str(circ.get("name")).strip()
        try:
            dl = str(int(info.get("dl_count", work.get("dl_count", 0)) or 0))
        except (TypeError, ValueError):
            dl = ""
        nsfw = "是" if bool(info.get("nsfw", work.get("nsfw"))) else "否"
        tags = "、".join(tname for _, tname in extract_tags(work, info))
        authors = "、".join(an for _, an in extract_authors(work, info) if an)

        cover = pick_cover(info) or ""
        audio_with_url = [a for a in audios if (a.get("url") or "").strip()]
        n_aud = len(audio_with_url)

        sub_note = ""
        if texts:
            sub_note = f"共 {len(texts)} 条字幕/文本文件；与音频逐条对应见工作表「分集明细」"
        else:
            sub_note = ""

        url_list: List[str] = []
        for a in audio_with_url:
            u = (a.get("url") or "").strip()
            if u:
                url_list.append(u)
        if include_non_audio:
            for x in extras:
                u = (x.get("url") or "").strip()
                if u:
                    url_list.append(f"[{x.get('type')}] {u}")
        if not url_list and texts:
            for tx in texts:
                u = (tx.get("url") or "").strip()
                if u:
                    url_list.append(u)
        total_urls = len(url_list)
        cap = max(0, int(max_urls_per_work))
        shown = url_list[:cap] if cap else url_list
        url_cell = "\n".join(shown)
        if cap and total_urls > cap:
            url_cell += f"\n…（共 {total_urls} 条资源 URL）"

        if not audio_with_url and texts:
            for j, tx in enumerate(texts):
                ep_global += 1
                episode_rows.append(
                    {
                        "序号": str(ep_global),
                        "热榜#": str(n + 1),
                        "RJ": source_id,
                        "作品标题": title,
                        "分集序号": f"文本{j + 1}",
                        "分集标题": "",
                        "音频URL": "",
                        "字幕文件标题": (tx.get("title") or "").strip(),
                        "字幕/文本URL": (tx.get("url") or "").strip(),
                    }
                )

        # 分集明细：每条音频一行
        for local_i, au in enumerate(audio_with_url):
            ep_global += 1
            ep_title = (au.get("title") or "").strip() or f"音轨{local_i + 1}"
            au_url = (au.get("url") or "").strip()
            st_title, st_url = _subtitle_for_audio_index(texts, local_i, n_aud)
            episode_rows.append(
                {
                    "序号": str(ep_global),
                    "热榜#": str(n + 1),
                    "RJ": source_id,
                    "作品标题": title,
                    "分集序号": str(local_i + 1),
                    "分集标题": ep_title,
                    "音频URL": au_url,
                    "字幕文件标题": st_title,
                    "字幕/文本URL": st_url,
                }
            )
        # 多出的字幕文件（条数多于音频且不是「仅 1 条共用」）
        if len(texts) > 1 and len(texts) > n_aud:
            for j in range(n_aud, len(texts)):
                tx = texts[j]
                ep_global += 1
                episode_rows.append(
                    {
                        "序号": str(ep_global),
                        "热榜#": str(n + 1),
                        "RJ": source_id,
                        "作品标题": title,
                        "分集序号": f"文本{j - n_aud + 1}",
                        "分集标题": "",
                        "音频URL": "",
                        "字幕文件标题": (tx.get("title") or "").strip(),
                        "字幕/文本URL": (tx.get("url") or "").strip(),
                    }
                )

        n += 1
        rows.append(
            {
                "#": str(n),
                "RJ": source_id,
                "标题": title,
                "社团": circle,
                "下载量": dl,
                "NSFW": nsfw,
                "标签": tags,
                "CV": authors,
                "音轨数": str(n_aud),
                "封面URL": cover,
                "字幕说明": sub_note,
                "资源下载URL": url_cell,
            }
        )
    return rows, episode_rows


def write_excel_report(
    api_base: str,
    rows: List[Dict[str, str]],
    episode_rows: List[Dict[str, str]],
    path: str,
    log,
) -> None:
    """将热榜汇总 + 分集明细写入 .xlsx（需安装 openpyxl）。"""
    try:
        from openpyxl import Workbook
        from openpyxl.styles import Alignment, Font
        from openpyxl.utils import get_column_letter
    except ImportError as e:
        log("导出 Excel 需要安装 openpyxl，请执行: pip install openpyxl")
        raise SystemExit(2) from e

    headers = [
        "#",
        "RJ",
        "标题",
        "社团",
        "下载量",
        "NSFW",
        "标签",
        "CV",
        "音轨数",
        "封面URL",
        "字幕说明",
        "资源下载URL",
    ]
    wb = Workbook()
    ws = wb.active
    ws.title = "热榜"
    meta_font = Font(size=10, color="666666")
    ws.append([f"数据源 API: {api_base}  |  作品行数: {len(rows)}  |  分集明细行数: {len(episode_rows)}"])
    ws["A1"].font = meta_font
    ws.append([])
    ws.append(headers)
    for cell in ws[3]:
        cell.font = Font(bold=True)
        cell.alignment = Alignment(vertical="center", wrap_text=True)
    wrap = Alignment(wrap_text=True, vertical="top")
    for r in rows:
        ws.append([r.get(h, "") for h in headers])
        for cell in ws[ws.max_row]:
            cell.alignment = wrap

    widths = (4, 14, 32, 16, 10, 8, 24, 20, 8, 32, 40, 48)
    for i, w in enumerate(widths, start=1):
        ws.column_dimensions[get_column_letter(i)].width = w

    ws.freeze_panes = "A4"

    ep_headers = [
        "序号",
        "热榜#",
        "RJ",
        "作品标题",
        "分集序号",
        "分集标题",
        "音频URL",
        "字幕文件标题",
        "字幕/文本URL",
    ]
    ws2 = wb.create_sheet("分集明细", 1)
    ws2.append(
        [
            "说明：字幕与音频对齐规则 — "
            "① 字幕条数与音频条数相同 → 按下标一一对应；"
            "② 仅 1 条字幕 → 全部音频共用该字幕；"
            "③ 否则按下标对齐到用尽；多出的字幕单独成行（分集序号为「文本*」）；"
            "④ 无音频仅有文本时，仅列文本行。"
        ]
    )
    ws2.merge_cells(start_row=1, start_column=1, end_row=1, end_column=len(ep_headers))
    ws2["A1"].font = meta_font
    ws2["A1"].alignment = Alignment(wrap_text=True, vertical="top")
    ws2.append([])
    ws2.append(ep_headers)
    for cell in ws2[3]:
        cell.font = Font(bold=True)
        cell.alignment = Alignment(vertical="center", wrap_text=True)
    for er in episode_rows:
        ws2.append([er.get(h, "") for h in ep_headers])
        for cell in ws2[ws2.max_row]:
            cell.alignment = wrap
    ep_widths = (6, 8, 14, 28, 10, 36, 52, 24, 52)
    for i, w in enumerate(ep_widths, start=1):
        ws2.column_dimensions[get_column_letter(i)].width = w
    ws2.freeze_panes = "A4"

    wb.save(path)


def build_mysql_import(
    api_base: str,
    bearer_token: str,
    works: List[Dict[str, Any]],
    *,
    insecure_ssl: bool,
    sleep_sec: float,
    include_non_audio: bool,
    id_gen: SnowflakeIdGenerator,
    log,
) -> str:
    """生成写入各表的 SQL；group_id / tag_id / author_id / video_id 均为同一雪花生成器。"""
    lines: List[str] = [
        "-- 由 asmr_hot_rank.py 生成：热榜作品 + 音轨 mediaDownloadUrl",
        "-- 表关系：app_video_group；app_video；app_video_tag + app_video_group_tag；"
        "app_author + app_video_group_author（vas）。",
        "-- 主键：group_id / tag_id / author_id / video_id 均为雪花（同一 SnowflakeIdGenerator）；"
        "rj、接口 tag 名等仍为业务字段。",
        "SET NAMES utf8mb4;",
        "SET FOREIGN_KEY_CHECKS = 0;",
        "START TRANSACTION;",
        "",
    ]

    # 雪花模式：接口 id -> 本批次雪花 id
    api_tag_to_sk: Dict[int, int] = {}
    tag_by_sk: Dict[int, str] = {}
    api_author_to_sk: Dict[int, int] = {}
    author_by_sk: Dict[int, str] = {}

    group_tag_pairs: List[Tuple[int, int]] = []
    group_author_pairs: List[Tuple[int, int]] = []
    video_sql_chunks: List[str] = []

    n_group = 0
    n_vid = 0

    for work in works:
        source_id = (work.get("source_id") or work.get("sourceId") or "").strip()
        if not source_id:
            log("  跳过无 source_id 的条目")
            continue
        try:
            nid = work_numeric_id(source_id)
        except ValueError as e:
            log(f"  跳过 {source_id!r}: {e}")
            continue

        try:
            if log:
                log(f"  拉取作品 {source_id} (id={nid}) …")
            info = fetch_work_info(api_base, bearer_token, nid, insecure_ssl)
            tree = fetch_tracks_tree(api_base, bearer_token, nid, insecure_ssl)
        except Exception as e:  # noqa: BLE001
            log(f"  作品 {source_id} 拉取失败，已跳过: {e}")
            time.sleep(sleep_sec)
            continue

        time.sleep(sleep_sec)

        gid = id_gen.next_id()

        flat = flatten_tracks(tree)
        audios = [x for x in flat if x.get("type") == "audio"]
        texts = [x for x in flat if x.get("type") == "text" and x.get("url")]
        extras: List[Dict[str, Any]] = []
        if include_non_audio:
            for x in flat:
                t = x.get("type")
                if t not in ("audio", "text", "folder", ""):
                    extras.append(x)

        title = (info.get("title") or work.get("title") or source_id).strip()
        cover_raw = pick_cover(info)
        desc_raw = build_group_desc(work, info)
        nsfw = bool(info.get("nsfw", work.get("nsfw")))
        try:
            pv = int(info.get("dl_count", work.get("dl_count", 0)) or 0)
        except (TypeError, ValueError):
            pv = 0

        group_name = title
        group_cover = cover_raw.strip() if cover_raw else ""
        group_desc = desc_raw if desc_raw else ""

        lines.append(f"-- group: {source_id}")

        g_sql = (
            "INSERT INTO `app_video_group` ("
            "`group_id`,`group_name`,`group_cover`,`group_desc`,"
            "`create_time`,`update_time`,`age_rating`,`del_flag`,"
            "`cover_color`,`pv`,`rj`,`type`,`group_lang`"
            ") VALUES ("
            f"{gid},"
            f"{sql_escape_str(group_name)},"
            f"{sql_escape_str(group_cover) if group_cover else 'NULL'},"
            f"{sql_escape_str(group_desc) if group_desc else 'NULL'},"
            "NOW(),NOW(),"
            f"{1 if nsfw else 0},"
            "0,"
            "NULL,"
            f"{pv},"
            f"{sql_escape_str(source_id)},"
            "1,"
            "NULL"
            ") ON DUPLICATE KEY UPDATE "
            "`group_name`=VALUES(`group_name`),"
            "`group_cover`=VALUES(`group_cover`),"
            "`group_desc`=VALUES(`group_desc`),"
            "`update_time`=VALUES(`update_time`),"
            "`age_rating`=VALUES(`age_rating`),"
            "`pv`=VALUES(`pv`),"
            "`rj`=VALUES(`rj`);"
        )
        lines.append(g_sql)
        n_group += 1

        for api_tid, tname in extract_tags(work, info):
            if api_tid not in api_tag_to_sk:
                api_tag_to_sk[api_tid] = id_gen.next_id()
            sk_tid = api_tag_to_sk[api_tid]
            tag_by_sk[sk_tid] = tname
            group_tag_pairs.append((sk_tid, gid))

        for api_aid, aname in extract_authors(work, info):
            if api_aid not in api_author_to_sk:
                api_author_to_sk[api_aid] = id_gen.next_id()
            sk_aid = api_author_to_sk[api_aid]
            if aname:
                author_by_sk[sk_aid] = aname
            elif sk_aid not in author_by_sk:
                author_by_sk[sk_aid] = ""
            group_author_pairs.append((gid, sk_aid))

        sub_url: Optional[str] = None
        if texts:
            sub_url = str(texts[0].get("url") or "").strip() or None

        media_rows: List[Tuple[str, str, Optional[str]]] = []
        for i, a in enumerate(audios):
            name = str(a.get("title") or f"audio_{i}").strip() or f"audio_{i}"
            url = a.get("url") or ""
            sub_t = sub_url if (i == 0 and sub_url) else ""
            sub: Optional[str] = sub_t if sub_t else None
            media_rows.append((name, url, sub))
        if include_non_audio:
            for x in extras:
                t = x.get("type") or "file"
                raw_name = f"[{t}] {x.get('title') or t}"
                name = str(raw_name).strip() or str(t)
                url = x.get("url") or ""
                media_rows.append((name, url, None))

        if not media_rows and texts:
            for j, tx in enumerate(texts):
                raw_name = tx.get("title") or f"text_{j}"
                name = str(f"[text] {raw_name}").strip()
                url = tx.get("url") or ""
                media_rows.append((name, url, None))

        for name, url, sub in media_rows:
            if not url:
                continue
            vid = id_gen.next_id()
            chunk = (
                "INSERT INTO `app_video` ("
                "`video_id`,"
                "`video_name`,`video_url`,`group_id`,`subtitles_url`,"
                "`del_flag`,`update_time`,`create_time`,`duration`"
                ") VALUES ("
                f"{vid},"
                f"{sql_escape_str(name)},"
                f"{sql_escape_str(url)},"
                f"{gid},"
                f"{sql_escape_str(sub) if sub else 'NULL'},"
                "0,NOW(),NOW(),"
                "NULL"
                ");"
            )
            video_sql_chunks.append(chunk)
            n_vid += 1

    lines.append("")
    lines.append("-- 标签字典")
    tag_iter = sorted(tag_by_sk.items(), key=lambda x: x[0])
    for sk_tid, tname in tag_iter:
        lines.append(
            "INSERT INTO `app_video_tag` (`tag_id`,`tag_name`,`tag_order`,`del_flag`) VALUES ("
            f"{sk_tid},{sql_escape_str(tname)},NULL,0"
            ") ON DUPLICATE KEY UPDATE "
            "`tag_name`=VALUES(`tag_name`),`del_flag`=VALUES(`del_flag`);"
        )

    lines.append("")
    lines.append("-- 声优/CV 主表（先于 app_video_group_author）")
    auth_iter = sorted(author_by_sk.items(), key=lambda x: x[0])
    for sk_aid, aname in auth_iter:
        name_sql = sql_escape_str(aname) if aname else "NULL"
        lines.append(
            "INSERT INTO `app_author` ("
            "`author_id`,`author_name`,`author_avatar`,`create_time`,`update_time`,`del_flag`"
            ") VALUES ("
            f"{sk_aid},{name_sql},NULL,NOW(),NOW(),'0'"
            ") ON DUPLICATE KEY UPDATE "
            "`author_name`=VALUES(`author_name`),"
            "`update_time`=VALUES(`update_time`),"
            "`del_flag`=VALUES(`del_flag`);"
        )

    lines.append("")
    lines.append("-- 作品-标签关联")
    seen_gt = set()
    for tid, gid in group_tag_pairs:
        key = (tid, gid)
        if key in seen_gt:
            continue
        seen_gt.add(key)
        lines.append(
            f"INSERT IGNORE INTO `app_video_group_tag` (`tag_id`,`group_id`) VALUES ({tid},{gid});"
        )

    lines.append("")
    lines.append("-- 作品-声优/CV（vas，依赖上方 app_author）")
    seen_ga = set()
    for gid, aid in group_author_pairs:
        key = (gid, aid)
        if key in seen_ga:
            continue
        seen_ga.add(key)
        lines.append(
            f"INSERT IGNORE INTO `app_video_group_author` (`group_id`,`author_id`) VALUES ({gid},{aid});"
        )

    lines.append("")
    lines.append("-- 分集 / 音轨资源 URL")
    lines.extend(video_sql_chunks)

    lines.extend(
        [
            "",
            "COMMIT;",
            "SET FOREIGN_KEY_CHECKS = 1;",
            f"-- 统计: app_video_group 约 {n_group} 条, app_video 约 {n_vid} 条, "
            f"标签 {len(tag_by_sk)} 个, 作者 {len(author_by_sk)} 人, 作者关联 {len(seen_ga)} 条",
        ]
    )

    if log:
        log(
            f"  SQL 汇总: group≈{n_group}, video≈{n_vid}, tag≈{len(tag_by_sk)}, "
            f"author≈{len(author_by_sk)}, group_author≈{len(seen_ga)}"
        )

    return "\n".join(lines) + "\n"


def main() -> None:
    parser = argparse.ArgumentParser(description="抓取 asmr.one 热门推荐榜（官方 API）")
    parser.add_argument("-n", "--limit", type=int, default=50, help="最多展示多少条（默认 50）")
    parser.add_argument("--page-size", type=int, default=100, help="请求每页条数，最大一般 100（默认 100）")
    parser.add_argument("--page", type=int, default=1, help="页码，从 1 开始（默认 1）")
    parser.add_argument(
        "--api-base",
        default="",
        help="指定 API 根地址，如 https://api.asmr-300.com；不指定则依次尝试内置候选",
    )
    parser.add_argument("--user", default=os.environ.get("ASMR_USER", "guest"), help="用户名（默认 guest）")
    parser.add_argument("--password", default=os.environ.get("ASMR_PASSWORD", "guest"), help="密码（默认 guest）")
    parser.add_argument("--json", action="store_true", help="输出完整 JSON 到 stdout")
    parser.add_argument(
        "--sql-output",
        default="",
        metavar="FILE",
        help="生成可导入 MySQL 的 SQL（含 app_author、app_video_group_author 等表）",
    )
    parser.add_argument(
        "--excel-output",
        default="",
        metavar="FILE.xlsx",
        help="写入 Excel：工作表「热榜」汇总 +「分集明细」每音轨一行（分集标题、字幕标题与 URL）；需 openpyxl",
    )
    parser.add_argument(
        "--excel-max-urls",
        type=int,
        default=10,
        help="「资源下载URL」列每作品最多列出几条 URL，超出显示总数（默认 10）",
    )
    parser.add_argument(
        "--fetch-sleep",
        type=float,
        default=0.25,
        help="每个作品拉取详情与音轨后的间隔（秒），减轻限流",
    )
    parser.add_argument(
        "--include-non-audio",
        action="store_true",
        help="将带 URL 的图片等非音频也写入 app_video（名称前缀 [类型]）",
    )
    parser.add_argument(
        "--snowflake-worker",
        type=int,
        default=int(os.environ.get("ASMR_SNOWFLAKE_WORKER", "1")),
        help="雪花 workerId，0–31（与 Java 侧一致时便于 ID 风格对齐），默认 1",
    )
    parser.add_argument(
        "--snowflake-datacenter",
        type=int,
        default=int(os.environ.get("ASMR_SNOWFLAKE_DATACENTER", "1")),
        help="雪花 datacenterId，0–31，默认 1",
    )
    parser.add_argument(
        "--snowflake-epoch-ms",
        type=int,
        default=int(os.environ.get("ASMR_SNOWFLAKE_EPOCH_MS", "1288834974657")),
        help="雪花纪元毫秒（Twitter 常用 1288834974657；与 Java 自定义 Sequence 一致时请改成相同值）",
    )
    parser.add_argument(
        "--insecure-ssl",
        action="store_true",
        default=os.environ.get("ASMR_INSECURE_SSL", "").strip() in ("1", "true", "yes"),
        help="跳过 TLS 证书校验（排障用）",
    )
    args = parser.parse_args()

    def log(msg: str) -> None:
        print(msg, file=sys.stderr, flush=True)

    candidates: List[str] = []
    if args.api_base.strip():
        candidates.append(args.api_base.strip().rstrip("/"))
    for c in DEFAULT_API_CANDIDATES:
        if c and c not in candidates:
            candidates.append(c)

    log("asmr_hot_rank: 开始请求（若长时间无输出，多为网络或 API 不可达）…")
    try:
        used_base, token, data = try_all_bases(
            candidates,
            args.user,
            args.password,
            args.page,
            min(max(args.page_size, 1), 100),
            args.insecure_ssl,
            log=log,
        )
    except Exception as e:
        print(str(e), file=sys.stderr, flush=True)
        sys.exit(1)

    works = data.get("works") or []
    slice_works = works[: args.limit]

    if args.sql_output.strip() and args.excel_output.strip():
        log("提示：同时指定 --sql-output 与 --excel-output 时会各完整拉取一遍接口，耗时约为单导出的两倍。")

    if args.sql_output.strip():
        log("正在按热榜逐条拉取作品信息与音轨 URL，并生成 SQL …")
        w = max(0, min(31, int(args.snowflake_worker)))
        d = max(0, min(31, int(args.snowflake_datacenter)))
        id_gen = SnowflakeIdGenerator(worker_id=w, datacenter_id=d, epoch_ms=int(args.snowflake_epoch_ms))
        log(
            "  主键：雪花 group_id / tag_id / author_id / video_id（同一生成器；"
            f"worker={w}, datacenter={d}, epoch_ms={args.snowflake_epoch_ms}）"
        )
        sql_text = build_mysql_import(
            used_base,
            token,
            slice_works,
            insecure_ssl=args.insecure_ssl,
            sleep_sec=max(0.0, args.fetch_sleep),
            include_non_audio=args.include_non_audio,
            id_gen=id_gen,
            log=log,
        )
        out_path = args.sql_output.strip()
        try:
            with open(out_path, "w", encoding="utf-8") as fp:
                fp.write(sql_text)
        except OSError as e:
            log(f"写入 SQL 文件失败: {e}")
            sys.exit(1)
        log(f"已写入 SQL 文件: {out_path}")

    if args.excel_output.strip():
        log("正在拉取详情并生成 Excel …")
        x_rows, ep_rows = collect_excel_rows(
            used_base,
            token,
            slice_works,
            insecure_ssl=args.insecure_ssl,
            sleep_sec=max(0.0, args.fetch_sleep),
            include_non_audio=args.include_non_audio,
            max_urls_per_work=max(0, int(args.excel_max_urls)),
            log=log,
        )
        x_path = args.excel_output.strip()
        try:
            write_excel_report(used_base, x_rows, ep_rows, x_path, log=log)
        except SystemExit:
            raise
        except Exception as e:  # noqa: BLE001
            log(f"写入 Excel 失败: {e}")
            sys.exit(1)
        log(f"已写入 Excel: {x_path}")

    if args.json:
        out = {"api_base": used_base, "pagination": data.get("pagination"), "works": slice_works}
        print(json.dumps(out, ensure_ascii=False, indent=2))

    if args.json or args.sql_output.strip() or args.excel_output.strip():
        return

    print(f"API: {used_base}")
    pag = data.get("pagination") or {}
    print(
        f"分页: 第 {pag.get('currentPage', args.page)} 页 / "
        f"每页 {pag.get('pageSize', args.page_size)} / 总计 {pag.get('totalCount', '?')} 条\n"
    )
    print(format_rows(slice_works, args.limit))


if __name__ == "__main__":
    main()
