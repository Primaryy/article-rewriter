import asyncio
import json
import re
from datetime import datetime, timedelta
from typing import Any, Dict, List, Optional, Tuple
from urllib.parse import quote

import httpx
from bs4 import BeautifulSoup

from ..config import STORAGE_DIR
from .first_publish_advisor import evaluate_first_publish_advice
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


def _parse_relative_or_abs_dt(raw_text: str) -> Optional[datetime]:
    txt = (raw_text or "").strip()
    if not txt:
        return None
    now_dt = datetime.now()
    m_min = re.search(r"(\d+)\s*分钟前", txt)
    if m_min:
        return now_dt - timedelta(minutes=int(m_min.group(1)))
    m_hr = re.search(r"(\d+)\s*小时前", txt)
    if m_hr:
        return now_dt - timedelta(hours=int(m_hr.group(1)))
    m_day = re.search(r"(\d+)\s*天前", txt)
    if m_day:
        return now_dt - timedelta(days=int(m_day.group(1)))
    if "昨天" in txt:
        m_hm = re.search(r"(\d{1,2}):(\d{1,2})", txt)
        base = now_dt - timedelta(days=1)
        if m_hm:
            return base.replace(hour=int(m_hm.group(1)), minute=int(m_hm.group(2)), second=0)
        return base
    m_today = re.search(r"今天\s*(\d{1,2}):(\d{1,2})", txt)
    if m_today:
        return now_dt.replace(hour=int(m_today.group(1)), minute=int(m_today.group(2)), second=0)
    m_cn = re.search(r"(20\d{2})年(\d{1,2})月(\d{1,2})日(?:\s*(\d{1,2}):(\d{1,2}))?", txt)
    if m_cn:
        try:
            return datetime(
                int(m_cn.group(1)), int(m_cn.group(2)), int(m_cn.group(3)),
                int(m_cn.group(4) or 0), int(m_cn.group(5) or 0),
            )
        except ValueError:
            pass
    return _parse_toutiao_dt(txt, None)


async def _search_external_news_hits(
    query: str,
    clean_title: str,
    target_text: str,
    ref_terms: set,
) -> Tuple[List[Dict[str, Any]], str]:
    """轻量检索全网新闻资讯（百度资讯），用于交叉验证是否属于全网非首发。"""
    if not query:
        return [], ""
    ext_items: List[Dict[str, Any]] = []
    seen_titles: set[str] = set()
    now_dt = datetime.now()
    url = f"https://www.baidu.com/s?tn=news&rtt=4&bsst=1&cl=2&word={quote(query)}"
    try:
        async with httpx.AsyncClient(timeout=4.5, follow_redirects=True, headers=TOUTIAO_HEADERS) as client:
            resp = await client.get(url)
            if resp.status_code != 200:
                return [], f"baidu_news_http_{resp.status_code}"
            html_txt = resp.text[:400_000]
            if "安全验证" in html_txt or "wappass.baidu.com" in str(resp.url):
                return [], "baidu_news_captcha"
            soup = BeautifulSoup(html_txt, "html.parser")
            for card in soup.select("div.result-op, div.result"):
                h3 = card.select_one("h3 a, a[href]")
                if not h3:
                    continue
                art_title = re.sub(r"\s+", " ", h3.get_text(" ", strip=True)).strip()
                if len(art_title) < 6:
                    continue
                norm_t = _normalize_title(art_title)[:28]
                if not norm_t or norm_t in seen_titles:
                    continue
                seen_titles.add(norm_t)
                if _has_version_conflict(target_text, art_title):
                    continue

                t_sim = _title_similarity(clean_title, art_title) if clean_title else 0.0
                cand_terms = _key_terms(art_title)
                shared_cnt = len(ref_terms & cand_terms)
                overlap = shared_cnt / max(1, min(len(ref_terms), len(cand_terms))) if (ref_terms and cand_terms) else 0.0
                sim = round(max(t_sim, overlap * 0.9), 3)
                if sim < 0.36 and shared_cnt < 3:
                    continue

                meta_txt = re.sub(r"\s+", " ", card.get_text(" ", strip=True))
                src_el = card.select_one("span.c-color-gray, span.news-source, a.c-color-gray")
                src_name = (src_el.get_text(" ", strip=True) if src_el else "") or "全网媒体"
                src_name = re.sub(r"\s+\d+.*$", "", src_name)[:24] or "全网媒体"
                pub_dt = _parse_relative_or_abs_dt(meta_txt)
                dt_str = pub_dt.strftime("%Y-%m-%d %H:%M") if pub_dt else ""
                age_hours = max(0.0, (now_dt - pub_dt).total_seconds() / 3600.0) if pub_dt else None

                ext_items.append({
                    "title": art_title,
                    "source": src_name,
                    "datetime": dt_str,
                    "read_count": 0,
                    "comment_count": 0,
                    "similarity": sim,
                    "url": str(h3.get("href") or ""),
                    "is_official": _is_official_publisher(src_name),
                    "match_origin": "external_news",
                    "_age_hours": age_hours,
                })
                if len(ext_items) >= 6:
                    break
        return ext_items, ""
    except Exception as exc:
        return [], str(exc)


async def _search_toutiao_hits(
    queries: List[str],
    clean_title: str,
    target_text: str,
    title_terms: set,
    body_terms: set,
) -> Tuple[List[Dict[str, Any]], str]:
    raw_items: List[Dict[str, Any]] = []
    seen_keys: set[str] = set()
    now_dt = datetime.now()
    search_error = ""
    if not queries:
        return raw_items, search_error

    try:
        async with httpx.AsyncClient(timeout=5.5, follow_redirects=True, headers=TOUTIAO_HEADERS) as client:
            for q in queries:
                resp = await client.get(
                    f"https://so.toutiao.com/search?keyword={quote(q)}&pd=information&dvpf=pc"
                )
                if resp.status_code != 200:
                    search_error = f"HTTP {resp.status_code}"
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
    return raw_items, search_error


async def check_platform_similarity(
    title: str,
    content: str = "",
    source_url: str = "",
    limit: int = 8,
    scene: str = "general_info",
    content_type: str = "article",
) -> Dict[str, Any]:
    """Check Toutiao search, external news, & local history before rewriting to strictly judge first-release eligibility."""
    clean_title = re.sub(r"\s+", " ", (title or "").strip()).strip()
    if len(clean_title) < 2 and len((content or "").strip()) < 10:
        return {
            "success": False,
            "status": "uncertain",
            "risk_label": "未检测",
            "summary": "缺少标题或正文，无法执行平台查重。",
            "recommendation": "请先输入或解析文章标题与正文。",
            "total_hits": 0,
            "high_sim_count": 0,
            "self_media_high_sim_count": 0,
            "local_duplicate_count": 0,
            "external_hits": 0,
            "earliest_pub_time": "",
            "matches": [],
            "first_publish_advice": evaluate_first_publish_advice(
                stage="pre_check", scene=scene, content_type=content_type,
                source_url=source_url, source_title=clean_title, source_content=content,
                similarity_res={"status": "uncertain", "error": "标题与正文为空"},
            ).model_dump(),
            "error": "标题与正文为空",
        }

    queries = _build_search_queries(clean_title, content)
    target_text = f"{clean_title} {(content or '')[:400]}"
    title_terms = _key_terms(clean_title)
    body_terms = _key_terms(f"{clean_title} {(content or '')[:220]}")
    ref_terms = title_terms if len(title_terms) >= 3 else body_terms

    (raw_items, toutiao_err), (ext_items, ext_err) = await asyncio.gather(
        _search_toutiao_hits(queries, clean_title, target_text, title_terms, body_terms),
        _search_external_news_hits(queries[0] if queries else clean_title, clean_title, target_text, ref_terms),
    )

    local_matches = _check_local_watch_duplicates(clean_title, source_url=source_url)

    # Deduplicate external hits against Toutiao hits by normalized title
    toutiao_norms = {_normalize_title(it["title"])[:26] for it in raw_items}
    dedup_ext = [it for it in ext_items if _normalize_title(it["title"])[:26] not in toutiao_norms]

    raw_items.sort(key=lambda x: (x["similarity"], x["read_count"]), reverse=True)
    dedup_ext.sort(key=lambda x: x["similarity"], reverse=True)

    high_sim = [m for m in raw_items if m["similarity"] >= 0.60]
    self_media_high = [m for m in high_sim if not m["is_official"]]

    all_platform_items = high_sim or raw_items or dedup_ext
    ages = [m["_age_hours"] for m in (high_sim + raw_items + dedup_ext) if m.get("_age_hours") is not None]
    earliest_age = max(ages) if ages else None

    timed_items = [m for m in (all_platform_items + dedup_ext) if m.get("datetime")]
    timed_items.sort(key=lambda x: x["datetime"])
    earliest_pub_time = timed_items[0]["datetime"] if timed_items else ""

    both_failed_unverified = bool(toutiao_err) and len(raw_items) == 0 and len(dedup_ext) == 0
    if local_matches or len(high_sim) >= 4 or (len(self_media_high) >= 2 and (earliest_age or 0) >= 6) or (len(high_sim) >= 1 and (earliest_age or 0) >= 12) or len(dedup_ext) >= 3:
        status = "stale"
        risk_label = "🔴 平台/全网高重复 · 已失首发时效"
        if local_matches:
            recommendation = "本地工作台已处理过同源或高相似稿件，建议跳过且严禁声明首发。"
        elif len(self_media_high) >= 1:
            recommendation = f"头条平台已有 {len(self_media_high)} 篇自媒体高相似稿件铺开，直接转写无首发优势，严禁勾选「平台首发」。"
        elif len(dedup_ext) >= 3:
            recommendation = f"全网新闻检索命中 {len(dedup_ext)} 家外部报道，全网已非首发，建议切换冷门观点或仅做常规分发。"
        else:
            recommendation = f"站内已有 {len(high_sim)} 篇高相似报道（最早 {earliest_pub_time or '较早'}），首发红利已过，严禁声明首发。"
    elif both_failed_unverified:
        status = "uncertain"
        risk_label = "❓ 联网查重受限 · 禁止盲判首发"
        recommendation = "头条或全网检索请求未正常返回，无法排除已存在先发文章，出于严格风控不建议勾选「平台首发」。"
    elif len(high_sim) >= 1 or len(raw_items) >= 3 or len(dedup_ext) >= 1:
        status = "crowded"
        risk_label = "🟡 站内/全网已有同题（谨慎跟进）"
        if len(self_media_high) == 0 and len(high_sim) >= 1:
            recommendation = f"命中 {len(high_sim)} 篇同题报道（全网新闻 {len(dedup_ext)} 篇），资讯已非首发；若要切入建议改用「话题点评」并取消勾选首发。"
        else:
            recommendation = "已有同类报道存在，建议避开原题叙述，使用「话题点评」或细分民生角度产出差异化解读。"
    else:
        status = "fresh"
        risk_label = "🟢 站内暂未撞车（仍禁止AI直发申首发）"
        recommendation = "头条与全网暂未命中高密同题稿件；但 AI 辅助生成或二手资讯改写直接勾选「头条首发」仍极易触发“不满足原创要求”扣 5 分信用分，建议常规发文不选首发，或人工深度原创重写后再考虑。"

    search_error = toutiao_err if toutiao_err else ("" if not ext_err or raw_items else ext_err)
    if both_failed_unverified:
        summary = f"头条联网查重异常（{toutiao_err[:60]}）；本地历史命中 {len(local_matches)} 篇。"
    else:
        earliest_desc = f"，最早发布于 {earliest_pub_time}" if earliest_pub_time else ""
        summary = (
            f"头条资讯命中 {len(raw_items)} 篇相关（高相似 {len(high_sim)} 篇，自媒体 {len(self_media_high)} 篇），"
            f"全网新闻命中 {len(dedup_ext)} 篇{earliest_desc}；本地重复 {len(local_matches)} 篇。"
        )

    cleaned_matches = []
    for item in (local_matches + raw_items[:limit] + dedup_ext[:4])[:limit]:
        cleaned_matches.append({k: v for k, v in item.items() if k != "_age_hours"})

    advice = evaluate_first_publish_advice(
        stage="pre_check",
        scene=scene,
        content_type=content_type,
        source_url=source_url,
        source_title=clean_title,
        source_content=content,
        similarity_res={
            "status": status,
            "total_hits": len(raw_items),
            "high_sim_count": len(high_sim),
            "self_media_high_sim_count": len(self_media_high),
            "local_duplicate_count": len(local_matches),
            "external_hits": len(dedup_ext),
            "earliest_pub_time": earliest_pub_time,
            "earliest_age_hours": earliest_age,
            "error": search_error or "",
        },
    )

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
        "external_hits": len(dedup_ext),
        "earliest_pub_time": earliest_pub_time,
        "matches": cleaned_matches,
        "first_publish_advice": advice.model_dump(),
        "error": search_error or None,
    }
