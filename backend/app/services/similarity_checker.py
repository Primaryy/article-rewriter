import json
import re
from datetime import datetime
from typing import Any, Dict, List, Optional
from urllib.parse import quote

import httpx
from bs4 import BeautifulSoup

from ..config import STORAGE_DIR
from .image_generator import _has_version_conflict
from .official_watch import _key_terms, _normalize_title, _title_similarity
from .scraper import OFFICIAL_PUBLISHERS

WATCH_ITEMS_PATH = STORAGE_DIR / "official_watch_items.json"

TOUTIAO_HEADERS = {
    "User-Agent": (
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
        "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/128.0.0.0 Safari/537.36"
    ),
    "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
    "Accept-Language": "zh-CN,zh;q=0.9,en;q=0.8",
}


def _build_search_queries(title: str, content: str = "") -> List[str]:
    """Derive 1-2 concise platform search queries from article title and lead facts."""
    clean = re.sub(r"[#【】\[\]《》“”\"'（）()]+", " ", (title or "").strip())
    clean = re.sub(r"\s+", " ", clean).strip()
    queries: List[str] = []
    if clean:
        queries.append(clean[:36].strip())
    # Shorter core phrase if title is long or multi-clause
    clauses = [c.strip() for c in re.split(r"[，。；！？：:\-|—]+", clean) if len(c.strip()) >= 4]
    if clauses and clauses[0] not in queries:
        queries.append(clauses[0][:24])
    elif not queries and content:
        first_line = re.sub(r"\s+", " ", content.strip())[:30].strip()
        if len(first_line) >= 4:
            queries.append(first_line)
    return queries[:2]


def _parse_toutiao_dt(raw_dt: str, raw_ts: Any) -> Optional[datetime]:
    if raw_dt:
        m = re.search(r"(20\d{2})-(\d{1,2})-(\d{1,2})(?:\s+(\d{1,2}):(\d{1,2})(?::(\d{1,2}))?)?", str(raw_dt))
        if m:
            try:
                return datetime(
                    int(m.group(1)), int(m.group(2)), int(m.group(3)),
                    int(m.group(4) or 0), int(m.group(5) or 0), int(m.group(6) or 0),
                )
            except ValueError:
                pass
    try:
        ts_val = float(raw_ts)
        if ts_val > 1e12:
            ts_val /= 1000.0
        if 1_400_000_000 <= ts_val <= 2_500_000_000:
            return datetime.fromtimestamp(ts_val)
    except (TypeError, ValueError, OSError):
        pass
    return None


def _is_official_publisher(source_name: str) -> bool:
    src = (source_name or "").strip()
    if not src:
        return False
    return any(pub in src for pub in OFFICIAL_PUBLISHERS) or any(
        kw in src for kw in ("新闻网", "日报", "广播", "电视", "政府", "发布", "观察")
    )


def _check_local_watch_duplicates(title: str, source_url: str = "") -> List[Dict[str, Any]]:
    """Check whether local official watch storage already processed the same URL or highly similar title."""
    if not WATCH_ITEMS_PATH.exists():
        return []
    try:
        data = json.loads(WATCH_ITEMS_PATH.read_text(encoding="utf-8"))
        items = data.get("items", []) if isinstance(data, dict) else (data if isinstance(data, list) else [])
    except Exception:
        return []

    matches: List[Dict[str, Any]] = []
    norm_url = (source_url or "").strip()
    for it in items:
        if not isinstance(it, dict):
            continue
        if it.get("status") == "error":
            continue
        it_title = str(it.get("title") or it.get("source_title") or "").strip()
        it_url = str(it.get("source_url") or "").strip()
        sim = _title_similarity(title, it_title) if title and it_title else 0.0
        same_url = bool(norm_url and it_url and norm_url == it_url)
        if same_url or sim >= 0.72:
            matches.append({
                "title": it_title or "本地已入库稿件",
                "source": f"本地工作台({it.get('source_name') or it.get('status') or '已记录'})",
                "datetime": str(it.get("updated_at") or it.get("created_at") or "")[:16].replace("T", " "),
                "read_count": 0,
                "comment_count": 0,
                "similarity": 1.0 if same_url else round(sim, 3),
                "url": it_url,
                "is_official": True,
                "match_origin": "local_history",
            })
    return matches[:3]


async def check_platform_similarity(
    title: str,
    content: str = "",
    source_url: str = "",
    limit: int = 8,
) -> Dict[str, Any]:
    """Check Toutiao search & local history before rewriting to assess first-release freshness & duplication."""
    clean_title = re.sub(r"\s+", " ", (title or "").strip()).strip()
    if len(clean_title) < 2 and len((content or "").strip()) < 10:
        return {
            "success": False,
            "status": "fresh",
            "risk_label": "未检测",
            "summary": "缺少标题或正文，无法执行平台查重。",
            "recommendation": "请先输入或解析文章标题与正文。",
            "total_hits": 0,
            "high_sim_count": 0,
            "self_media_high_sim_count": 0,
            "local_duplicate_count": 0,
            "earliest_pub_time": "",
            "matches": [],
            "error": "标题与正文为空",
        }

    queries = _build_search_queries(clean_title, content)
    target_text = f"{clean_title} {(content or '')[:400]}"
    title_terms = _key_terms(clean_title)
    body_terms = _key_terms(f"{clean_title} {(content or '')[:220]}")
    now_dt = datetime.now()

    raw_items: List[Dict[str, Any]] = []
    seen_keys: set[str] = set()
    search_error = ""

    if queries:
        try:
            async with httpx.AsyncClient(timeout=5.5, follow_redirects=True, headers=TOUTIAO_HEADERS) as client:
                for q in queries:
                    resp = await client.get(
                        f"https://so.toutiao.com/search?keyword={quote(q)}&pd=information&dvpf=pc"
                    )
                    if resp.status_code != 200:
                        continue
                    soup = BeautifulSoup(resp.text[:500_000], "html.parser")
                    for sc in soup.find_all("script"):
                        raw_js = (sc.string or "").strip()
                        if not raw_js.startswith("{"):
                            continue
                        try:
                            obj = json.loads(raw_js)
                        except Exception:
                            continue
                        d = obj.get("data")
                        if not isinstance(d, dict):
                            continue
                        emp = d.get("emphasized") if isinstance(d.get("emphasized"), dict) else {}
                        art_title = re.sub(r"<[^>]+>", "", str(d.get("title") or emp.get("title") or "")).strip()
                        art_abs = re.sub(r"<[^>]+>", "", str(d.get("abstract") or emp.get("summary") or "")).strip()
                        src_name = str(d.get("source") or emp.get("source") or "头条账号").strip()
                        art_url = str(d.get("article_url") or d.get("share_url") or "").strip()
                        if not art_title:
                            continue
                        dedup_key = f"{_normalize_title(art_title)[:28]}|{src_name}"
                        if dedup_key in seen_keys:
                            continue
                        seen_keys.add(dedup_key)

                        if _has_version_conflict(target_text, f"{art_title} {art_abs}"):
                            continue

                        t_sim = _title_similarity(clean_title, art_title) if clean_title else 0.0
                        cand_terms = _key_terms(f"{art_title} {art_abs[:120]}")
                        ref_terms = title_terms if len(title_terms) >= 3 else body_terms
                        shared_cnt = len(ref_terms & cand_terms)
                        overlap = shared_cnt / max(1, min(len(ref_terms), len(cand_terms))) if (ref_terms and cand_terms) else 0.0
                        sim = round(max(t_sim, overlap * 0.9), 3)
                        if sim < 0.36 and shared_cnt < 3:
                            continue

                        pub_dt = _parse_toutiao_dt(
                            str(d.get("datetime") or d.get("show_time") or ""),
                            d.get("publish_time") or d.get("behot_time") or d.get("create_time"),
                        )
                        dt_str = pub_dt.strftime("%Y-%m-%d %H:%M") if pub_dt else str(d.get("datetime") or "")[:16]
                        age_hours = max(0.0, (now_dt - pub_dt).total_seconds() / 3600.0) if pub_dt else None

                        raw_items.append({
                            "title": art_title,
                            "source": src_name,
                            "datetime": dt_str,
                            "read_count": int(d.get("read_count") or 0),
                            "comment_count": int(d.get("comment_count") or 0),
                            "similarity": sim,
                            "url": art_url,
                            "is_official": _is_official_publisher(src_name),
                            "match_origin": "toutiao_platform",
                            "_age_hours": age_hours,
                        })
                    if len(raw_items) >= 12:
                        break
        except Exception as exc:
            search_error = str(exc)

    local_matches = _check_local_watch_duplicates(clean_title, source_url=source_url)

    raw_items.sort(key=lambda x: (x["similarity"], x["read_count"]), reverse=True)
    top_platform = raw_items[:limit]

    high_sim = [m for m in raw_items if m["similarity"] >= 0.60]
    self_media_high = [m for m in high_sim if not m["is_official"]]

    ages = [m["_age_hours"] for m in high_sim if m.get("_age_hours") is not None]
    if not ages:
        ages = [m["_age_hours"] for m in raw_items if m.get("_age_hours") is not None]
    earliest_age = max(ages) if ages else 0.0

    timed_items = [m for m in (high_sim or raw_items) if m.get("datetime")]
    timed_items.sort(key=lambda x: x["datetime"])
    earliest_pub_time = timed_items[0]["datetime"] if timed_items else ""

    if local_matches or len(high_sim) >= 6 or (len(self_media_high) >= 3 and earliest_age >= 12) or (len(high_sim) >= 2 and earliest_age >= 36):
        status = "stale"
        risk_label = "🔴 平台高重复 / 疑似失首发时效"
        if local_matches:
            recommendation = "本地工作台已处理过同源或高相似稿件，建议跳过避免重复发文。"
        elif len(self_media_high) >= 3:
            recommendation = f"头条平台已有 {len(self_media_high)} 篇自媒体高相似稿件铺开，直接洗稿易同质限流，建议跳过或切入冷门深度点评角度。"
        else:
            recommendation = f"平台已有 {len(high_sim)} 篇高相似报道（最早 {earliest_pub_time or '较早'}），首发红利已较弱，建议换差异化视角或跳过。"
    elif len(high_sim) >= 2 or len(raw_items) >= 4:
        status = "crowded"
        risk_label = "🟡 平台已有同题报道（建议差异化）"
        if len(self_media_high) == 0:
            recommendation = f"当前命中的 {len(high_sim)} 篇高相似稿件均为官媒发布，自媒体尚未铺开，建议尽快转写或切「话题点评」抢占观点流量。"
        else:
            recommendation = "平台已有少量同题跟进，建议避开原题句式，选用「话题点评」或民生/行业细分视角写出差异。"
    else:
        status = "fresh"
        risk_label = "🟢 首发窗口良好"
        recommendation = "头条平台暂未发现高密度同质稿件，适合尽快转写或首发点评。"

    if search_error and not raw_items:
        summary = f"头条平台联网检索暂不可用（{search_error[:60]}）；本地历史命中 {len(local_matches)} 篇。"
    else:
        earliest_desc = f"，最早发布于 {earliest_pub_time}" if earliest_pub_time else ""
        summary = (
            f"头条资讯命中 {len(raw_items)} 篇相关文章（高相似 {len(high_sim)} 篇，其中非官媒/自媒体 {len(self_media_high)} 篇{earliest_desc}）；"
            f"本地记录重复 {len(local_matches)} 篇。"
        )

    cleaned_matches = []
    for item in (local_matches + top_platform)[:limit]:
        cleaned_matches.append({k: v for k, v in item.items() if k != "_age_hours"})

    return {
        "success": True,
        "status": status,
        "risk_label": risk_label,
        "summary": summary,
        "recommendation": recommendation,
        "total_hits": len(raw_items),
        "high_sim_count": len(high_sim),
        "self_media_high_sim_count": len(self_media_high),
        "local_duplicate_count": len(local_matches),
        "earliest_pub_time": earliest_pub_time,
        "matches": cleaned_matches,
        "error": search_error or None,
    }
