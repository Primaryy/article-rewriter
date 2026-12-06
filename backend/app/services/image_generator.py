import asyncio
import base64
import hashlib
import json
import re
import struct
import urllib.parse
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional, Set, Tuple

import httpx
from bs4 import BeautifulSoup

from ..config import IMAGES_DIR
from ..schemas import GeneratedImage
from .llm_client import LLMClient


BLOCKED_IMAGE_HOSTS = (
    "vcg.com",
    "500px.com",
    "nipic.com",
    "58pic.com",
    "699pic.com",
    "ibaotu.com",
    "tukuppt.com",
    "veer.com",
    "quanjing.com",
    "shutterstock.com",
    "gettyimages.com",
    "istockphoto.com",
    "alamy.com",
)

PREFERRED_NEWS_HOSTS = (
    "cctv.com",
    "news.cn",
    "xinhuanet.com",
    "people.com.cn",
    "chinanews.com",
    "thepaper.cn",
    "gmw.cn",
    "ce.cn",
    "cnr.cn",
    "qq.com",
    "163.com",
    "sina.com.cn",
    "sohu.com",
    "ifeng.com",
    "ithome.com",
    "36kr.com",
)

BOILERPLATE_ALT_RE = re.compile(r"(二维码|扫码|公众号|长按识别|微信关注|点击阅读|往期推荐|赞赏|logo|avatar|icon|banner)", re.IGNORECASE)
GENERIC_SEARCH_STOPWORDS = {
    "现场", "图片", "照片", "新闻", "最新", "高清", "实拍", "图文", "视频", "示意图",
    "报道", "消息", "画面", "情况", "相关", "近日", "今日", "网友", "问题", "工作",
    "活动", "举行", "召开", "发布",
}
TECH_MODEL_UNIT_SUFFIXES = {"k", "p", "h", "g", "w", "m", "gb", "tb", "mb", "px", "mm", "cm", "km", "kg", "mah", "kw", "wh", "fps", "hz"}

_CN_DIGIT_MAP = {
    "零": 0, "〇": 0, "一": 1, "二": 2, "两": 2, "三": 3, "四": 4,
    "五": 5, "六": 6, "七": 7, "八": 8, "九": 9,
}


def _cn_numeral_to_int(token: str) -> Optional[int]:
    """Convert short Chinese/Arabic numeral strings (1-999) into an integer for version matching."""
    token = token.strip()
    if not token:
        return None
    if token.isdigit():
        return int(token)
    if token == "十":
        return 10
    if "百" in token:
        parts = token.split("百", 1)
        hundreds = _CN_DIGIT_MAP.get(parts[0], 1 if not parts[0] else -1)
        if hundreds < 0:
            return None
        rest = parts[1].lstrip("零〇")
        rem = _cn_numeral_to_int(rest) if rest else 0
        return hundreds * 100 + rem if rem is not None else None
    if "十" in token:
        parts = token.split("十", 1)
        tens = _CN_DIGIT_MAP.get(parts[0], 1 if not parts[0] else -1)
        ones = _CN_DIGIT_MAP.get(parts[1], 0) if parts[1] else 0
        if tens < 0 or (parts[1] and parts[1] not in _CN_DIGIT_MAP):
            return None
        return tens * 10 + ones
    if all(ch in _CN_DIGIT_MAP for ch in token):
        val = 0
        for ch in token:
            val = val * 10 + _CN_DIGIT_MAP[ch]
        return val
    return None


def _strip_json_fences(raw: str) -> str:
    text = (raw or "").strip()
    if text.startswith("```json"):
        text = text[7:]
    elif text.startswith("```"):
        text = text[3:]
    if text.endswith("```"):
        text = text[:-3]
    return text.strip()


def _get_image_dimensions(content: bytes) -> Optional[Tuple[int, int]]:
    """Decode (width, height) from PNG, GIF, WebP, or JPEG image headers without external dependencies."""
    if len(content) >= 24 and content[:8] == b"\x89PNG\r\n\x1a\n":
        w, h = struct.unpack(">II", content[16:24])
        return w, h
    if len(content) >= 10 and content[:6] in (b"GIF87a", b"GIF89a"):
        w, h = struct.unpack("<HH", content[6:10])
        return w, h
    if len(content) >= 30 and content[:4] == b"RIFF" and content[8:12] == b"WEBP":
        chunk = content[12:16]
        if chunk == b"VP8 ":
            w, h = struct.unpack("<HH", content[26:30])
            return w & 0x3FFF, h & 0x3FFF
        if chunk == b"VP8L":
            b0, b1, b2, b3 = content[21:25]
            w = 1 + (((b1 & 0x3F) << 8) | b0)
            h = 1 + (((b3 & 0xF) << 10) | (b2 << 2) | ((b1 & 0xC0) >> 6))
            return w, h
        if chunk == b"VP8X":
            w = 1 + int.from_bytes(content[24:27], "little")
            h = 1 + int.from_bytes(content[27:30], "little")
            return w, h
    if len(content) >= 4 and content[:2] == b"\xff\xd8":
        i = 2
        n = len(content)
        while i + 9 < n:
            if content[i] != 0xFF:
                i += 1
                continue
            while i < n and content[i] == 0xFF:
                i += 1
            if i >= n:
                break
            marker = content[i]
            i += 1
            if marker in (0xD8, 0xD9, 0x01) or (0xD0 <= marker <= 0xD7):
                continue
            if i + 2 > n:
                break
            seg_len = struct.unpack(">H", content[i:i + 2])[0]
            if seg_len < 2:
                break
            if marker in (0xC0, 0xC1, 0xC2, 0xC3, 0xC5, 0xC6, 0xC7, 0xC9, 0xCA, 0xCB, 0xCD, 0xCE, 0xCF):
                if i + 7 <= n:
                    h, w = struct.unpack(">HH", content[i + 3:i + 7])
                    return w, h
            i += seg_len
    return None


def _detect_image_mime(content: bytes) -> Optional[str]:
    if content.startswith(b"\xff\xd8\xff"):
        return "image/jpeg"
    if content.startswith(b"\x89PNG"):
        return "image/png"
    if content.startswith(b"RIFF") and b"WEBP" in content[:16]:
        return "image/webp"
    if content.startswith(b"GIF8"):
        return "image/gif"
    return None


def _is_acceptable_photo_dims(width: int, height: int, min_width: int = 480, min_height: int = 250, min_ratio: float = 0.95) -> bool:
    """Reject tiny thumbnails, portrait phone screenshots/short-video covers, and thin banners."""
    if width < min_width or height < min_height:
        return False
    ratio = width / max(height, 1)
    return min_ratio <= ratio <= 2.8


def _extract_version_signatures(text: str) -> Dict[str, Set[str]]:
    """Extract mission/program numbers, launch sequences, satellite counts, sessions, and model codes."""
    missions: Set[str] = set()
    models: Set[str] = set()
    launches: Set[str] = set()
    sats: Set[str] = set()
    sessions: Set[str] = set()
    if not text:
        return {"missions": missions, "models": models, "launches": launches, "sats": sats, "sessions": sessions}

    # Named spacecraft/program series (normalize "神十九"/"神舟十九号" -> "神舟:19", "长六丙"/"长征六号丙" -> "长征:6丙")
    for prefix, num_raw, variant in re.findall(
        r"(神舟|神|嫦娥|天问|天舟|长征|天宫)\s*([一二三四五六七八九十百零]+|\d+)号?([甲乙丙丁])?",
        text,
    ):
        canonical_prefix = "神舟" if prefix == "神" else prefix
        num = _cn_numeral_to_int(num_raw)
        if num is not None:
            missions.add(f"{canonical_prefix}:{num}{variant or ''}")
    for num_raw, variant in re.findall(r"(?<![a-zA-Z\u4e00-\u9fa5])长([二三四五六七八九十])([甲乙丙丁])", text):
        num = _cn_numeral_to_int(num_raw)
        if num is not None:
            missions.add(f"长征:{num}{variant}")

    # Rocket batch / launch sequence ("遥三" vs "遥一", "第3次发射" vs "首飞"/"首次发射")
    for num_raw in re.findall(r"遥\s*([一二三四五六七八九十百零]+|\d+)", text):
        num = _cn_numeral_to_int(num_raw)
        if num is not None:
            launches.add(str(num))
    for num_raw in re.findall(r"第\s*([一二三四五六七八九十百零]+|\d+)\s*次(?:发射|试飞)", text):
        num = _cn_numeral_to_int(num_raw)
        if num is not None:
            launches.add(str(num))
    if re.search(r"首飞|首次(?:发射|飞行|试飞)", text):
        launches.add("1")

    # Multi-satellite count ("一箭四星" vs "一箭七星")
    for num_raw in re.findall(r"一箭\s*([一二三四五六七八九十百零]+|\d+)\s*星", text):
        num = _cn_numeral_to_int(num_raw)
        if num is not None:
            sats.add(str(num))

    # Conference / exhibition sessions ("COP31" vs "COP30", "第15届" vs "第14届")
    for s_num in re.findall(r"\bCOP\s*[-_]?(\d{1,3})\b", text, re.IGNORECASE):
        sessions.add(f"cop:{int(s_num)}")
    for num_raw in re.findall(r"第\s*([一二三四五六七八九十百零]+|\d+)\s*届", text):
        num = _cn_numeral_to_int(num_raw)
        if num is not None:
            sessions.add(f"jie:{num}")

    # Alphanumeric product models like YU7, SU7, iPhone 17, Mate 70 (works cleanly next to Chinese characters)
    for alpha, tail in re.findall(r"(?<![a-zA-Z])([A-Za-z]{1,10})[-_\s]?(\d{1,3}[A-Za-z]?)(?![a-zA-Z0-9])", text):
        alpha_l = alpha.lower()
        tail_l = tail.lower()
        if alpha_l in TECH_MODEL_UNIT_SUFFIXES or tail_l in TECH_MODEL_UNIT_SUFFIXES:
            continue
        if len(alpha_l) >= 2 or (len(alpha_l) == 1 and re.search(r"\d", tail_l)):
            models.add(f"{alpha_l}{tail_l}")

    return {"missions": missions, "models": models, "launches": launches, "sats": sats, "sessions": sessions}


def _has_version_conflict(target_text: str, candidate_title: str) -> bool:
    """Return True if candidate names a conflicting mission, launch batch, satellite count, session, or model."""
    tgt = _extract_version_signatures(target_text)
    cand = _extract_version_signatures(candidate_title)
    if not any(cand.values()):
        return False

    if tgt["missions"] and cand["missions"]:
        tgt_by_prefix: Dict[str, Set[str]] = {}
        for m in tgt["missions"]:
            p, _ = m.split(":", 1)
            tgt_by_prefix.setdefault(p, set()).add(m)
        for cm in cand["missions"]:
            p, _ = cm.split(":", 1)
            if p in tgt_by_prefix and cm not in tgt_by_prefix[p]:
                return True

    if tgt["launches"] and cand["launches"] and not (tgt["launches"] & cand["launches"]):
        return True
    if tgt["sats"] and cand["sats"] and not (tgt["sats"] & cand["sats"]):
        return True
    if tgt["sessions"] and cand["sessions"]:
        tgt_sess_by_p: Dict[str, Set[str]] = {}
        for s in tgt["sessions"]:
            p, _ = s.split(":", 1)
            tgt_sess_by_p.setdefault(p, set()).add(s)
        for cs in cand["sessions"]:
            p, _ = cs.split(":", 1)
            if p in tgt_sess_by_p and cs not in tgt_sess_by_p[p]:
                return True

    if tgt["models"] and cand["models"] and not (tgt["models"] & cand["models"]):
        for tm in tgt["models"]:
            t_letters = re.sub(r"[^a-z]", "", tm)
            t_digits = re.sub(r"[^0-9]", "", tm)
            for cm in cand["models"]:
                c_letters = re.sub(r"[^a-z]", "", cm)
                c_digits = re.sub(r"[^0-9]", "", cm)
                if (t_letters == c_letters or (t_digits and t_digits == c_digits and len(c_letters) <= 3)) and tm != cm:
                    return True
    return False


def _parse_pub_datetime(
    raw_ts: Any = None,
    raw_time_str: str = "",
    url: str = "",
    page_url: str = "",
    text: str = "",
    now_dt: Optional[datetime] = None,
) -> Optional[datetime]:
    """Extract naive local datetime from epoch timestamp, relative text, URL path, or headline date."""
    now = now_dt or datetime.now()
    if raw_ts is not None and str(raw_ts).strip():
        try:
            val = float(raw_ts)
            if val > 1e12:
                val /= 1000.0
            if 1_400_000_000 <= val <= 2_500_000_000:
                return datetime.fromtimestamp(val)
        except (TypeError, ValueError, OSError):
            pass

    s = (raw_time_str or "").strip()
    if s:
        if "刚刚" in s:
            return now
        m_min = re.search(r"(\d+)\s*分钟前", s)
        if m_min:
            return now - timedelta(minutes=int(m_min.group(1)))
        m_hr = re.search(r"(\d+)\s*小时前", s)
        if m_hr:
            return now - timedelta(hours=int(m_hr.group(1)))
        if "昨天" in s:
            return now - timedelta(days=1)
        if "前天" in s:
            return now - timedelta(days=2)
        m_full = re.search(r"(20\d{2})[-/年.](\d{1,2})[-/月.](\d{1,2})(?:[日\sT]+(\d{1,2}):(\d{1,2})(?::(\d{1,2}))?)?", s)
        if m_full:
            try:
                return datetime(
                    int(m_full.group(1)), int(m_full.group(2)), int(m_full.group(3)),
                    int(m_full.group(4) or 0), int(m_full.group(5) or 0), int(m_full.group(6) or 0),
                )
            except ValueError:
                pass

    for u in (page_url, url):
        if not u:
            continue
        m_u1 = re.search(r"/(20\d{2})[-/](\d{2})[-/](\d{2})/", u)
        if m_u1:
            try:
                return datetime(int(m_u1.group(1)), int(m_u1.group(2)), int(m_u1.group(3)))
            except ValueError:
                pass
        m_u2 = re.search(r"/(20\d{2})[-/](\d{2})(\d{2})/", u)
        if m_u2:
            try:
                return datetime(int(m_u2.group(1)), int(m_u2.group(2)), int(m_u2.group(3)))
            except ValueError:
                pass
        m_u3 = re.search(r"/(20\d{2})(\d{2})(\d{2})/", u)
        if m_u3:
            try:
                return datetime(int(m_u3.group(1)), int(m_u3.group(2)), int(m_u3.group(3)))
            except ValueError:
                pass

    if text:
        m_t1 = re.search(r"(20\d{2})[年./-](\d{1,2})[月./-](\d{1,2})日?", text)
        if m_t1:
            try:
                return datetime(int(m_t1.group(1)), int(m_t1.group(2)), int(m_t1.group(3)))
            except ValueError:
                pass
        m_t2 = re.search(r"(\d{1,2})月(\d{1,2})日", text)
        if m_t2:
            try:
                cand_dt = datetime(now.year, int(m_t2.group(1)), int(m_t2.group(2)))
                if cand_dt > now + timedelta(days=2):
                    cand_dt = datetime(now.year - 1, int(m_t2.group(1)), int(m_t2.group(2)))
                return cand_dt
            except ValueError:
                pass

    return None


def _is_stale_for_target(
    target_text: str,
    cand: Dict[str, Any],
    now_dt: Optional[datetime] = None,
    max_age_days: int = 21,
) -> Tuple[bool, str]:
    """Check first-release/timeliness validity: reject archival or prior-cycle candidates for fresh news."""
    now = now_dt or datetime.now()
    explicit_years = {int(y) for y in re.findall(r"(20\d{2})年?", target_text or "")}
    # If article is explicitly about a historical year only (no current year mention), don't enforce current-year freshness
    if explicit_years and now.year not in explicit_years and max(explicit_years) < now.year:
        return False, ""

    explicit_md = {(int(m), int(d)) for m, d in re.findall(r"(\d{1,2})月(\d{1,2})日", target_text or "")}
    pub_dt = _parse_pub_datetime(
        raw_ts=cand.get("pub_ts"),
        raw_time_str=str(cand.get("pub_time") or ""),
        url=str(cand.get("url") or ""),
        page_url=str(cand.get("page_url") or ""),
        text=f"{cand.get('title', '')} {cand.get('context', '')}",
        now_dt=now,
    )
    if pub_dt is not None:
        if pub_dt.year < now.year and pub_dt.year not in explicit_years:
            return True, f"往年旧图({pub_dt.strftime('%Y-%m-%d')})"
        age_days = (now - pub_dt).days
        if age_days > max_age_days and (pub_dt.month, pub_dt.day) not in explicit_md:
            return True, f"过期报道({pub_dt.strftime('%Y-%m-%d')}，距今{age_days}天)"

    # Also catch bare year markers like /2024/ or "2024年" in URL/title when full month/day wasn't parsed
    joined = f"{cand.get('page_url', '')} {cand.get('url', '')} {cand.get('title', '')}"
    for y_str in re.findall(r"(?:^|[/_年])(20\d{2})(?:$|[/_年])", joined):
        y_int = int(y_str)
        if y_int < now.year and y_int not in explicit_years:
            return True, f"往年旧资源({y_int}年)"

    return False, ""


def _freshness_score(cand: Dict[str, Any], now_dt: Optional[datetime] = None) -> int:
    """Rank breaking/first-release photos (<=48h) highest, followed by <=7d and <=21d."""
    now = now_dt or datetime.now()
    pub_dt = _parse_pub_datetime(
        raw_ts=cand.get("pub_ts"),
        raw_time_str=str(cand.get("pub_time") or ""),
        url=str(cand.get("url") or ""),
        page_url=str(cand.get("page_url") or ""),
        text=cand.get("title", ""),
        now_dt=now,
    )
    if pub_dt is None:
        return 0
    age_hours = (now - pub_dt).total_seconds() / 3600.0
    if age_hours <= 48:
        return 30
    if age_hours <= 24 * 7:
        return 20
    if age_hours <= 24 * 21:
        return 10
    return -10


class AIImageSynthesizer:
    def __init__(self):
        self.llm = LLMClient()
        self.browser_headers = {
            "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/128.0.0.0 Safari/537.36",
            "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,image/avif,image/webp,*/*;q=0.8",
            "Accept-Language": "zh-CN,zh;q=0.9,en;q=0.8",
        }

    def _get_style_prompt_suffix(self, style: str) -> str:
        if style == "photo":
            return "editorial documentary photography, authentic scene, natural lighting, sharp focus, 35mm lens, realistic textures, candid atmosphere."
        elif style == "real":
            return "photorealistic editorial style, vivid details, natural daylight, sharp focus, clean balanced composition."
        elif style == "comic":
            return "modern editorial narrative comic illustration (manhua / ligne claire graphic novel style), crisp expressive black ink outlines, vibrant cel-shaded gouache palette, dynamic storytelling composition, clean panel-free full-bleed artwork, zero speech bubbles, zero sound-effect letters, zero overlaid text."
        return "modern clean digital editorial illustration, harmonious colors, structured composition, clear visual focal point, no overlaid text."

    @staticmethod
    def _has_matching_subject(search_keyword: str, result_title: str) -> bool:
        terms = [term.strip().lower() for term in search_keyword.split() if term.strip()]
        title = result_title.strip().lower()
        if not terms or not title:
            return False
        meaningful_terms = [t for t in terms if t not in GENERIC_SEARCH_STOPWORDS]
        if not meaningful_terms:
            meaningful_terms = terms
        title_missions = _extract_version_signatures(result_title)["missions"]
        hits = 0
        for t in meaningful_terms:
            if t in title:
                hits += 1
            else:
                t_missions = _extract_version_signatures(t)["missions"]
                if t_missions and (t_missions & title_missions):
                    hits += 1
        required = 1 if len(meaningful_terms) == 1 else min(2, len(meaningful_terms))
        return hits >= required

    @classmethod
    def _matches_slot_keywords(cls, search_kw: str, fallback_kw: str, cand_text: str) -> bool:
        """Match slot keywords or primary specific entity (>=3 chars or mission signature) against candidate text."""
        if cls._has_matching_subject(search_kw, cand_text):
            return True
        if fallback_kw and cls._has_matching_subject(fallback_kw, cand_text):
            return True
        cand_lower = (cand_text or "").lower()
        cand_missions = _extract_version_signatures(cand_text)["missions"]
        for kw in (search_kw, fallback_kw):
            for t in (kw or "").split():
                t_clean = t.strip()
                if not t_clean or t_clean in GENERIC_SEARCH_STOPWORDS:
                    continue
                if len(t_clean) >= 3 and t_clean.lower() in cand_lower:
                    return True
                t_missions = _extract_version_signatures(t_clean)["missions"]
                if t_missions and (t_missions & cand_missions):
                    return True
                break  # Only check the primary subject token per keyword phrase
        return False

    @staticmethod
    def _is_blocked_host(host_or_url: str) -> bool:
        lower = (host_or_url or "").lower()
        return any(bad in lower for bad in BLOCKED_IMAGE_HOSTS)

    @staticmethod
    def _host_score(host_or_url: str) -> int:
        lower = (host_or_url or "").lower()
        if any(good in lower for good in PREFERRED_NEWS_HOSTS):
            return 20
        if any(vid in lower for vid in ("douyin.com", "kuaishou.com", "tiktok.com")):
            return -20
        if any(vid in lower for vid in ("bilibili.com", "iqiyi.com")):
            return -5
        return 5

    async def search_web_images(self, keyword: str, count: int = 12) -> List[Dict[str, Any]]:
        """
        从全网检索真实新闻实拍图（百度图片 API pn=0 + 必应高清横图检索）。
        返回结构化列表 [{"url", "title", "width", "height", "host", "source"}, ...]
        """
        results: List[Dict[str, Any]] = []
        seen_urls: Set[str] = set()
        clean_kw = keyword.strip()
        if not clean_kw:
            return results

        # 通道 1: 百度图片检索（pn=0 从高相关头部结果抓起，过滤窄竖图与版权图库水印站）
        try:
            b_url = (
                f"https://image.baidu.com/search/acjson?tn=resultjson_com&logid=123&ipn=rj&ct=201326592"
                f"&is=&fp=result&fr=&word={urllib.parse.quote(clean_kw)}&queryWord={urllib.parse.quote(clean_kw)}"
                f"&cl=2&lm=-1&ie=utf-8&oe=utf-8&pn=0&rn={max(16, count * 2)}"
            )
            b_headers = dict(self.browser_headers)
            b_headers["Accept"] = "application/json, text/plain, */*"
            b_headers["Referer"] = "https://image.baidu.com/"
            async with httpx.AsyncClient(headers=b_headers, timeout=5.0, follow_redirects=True) as client:
                resp = await client.get(b_url)
                if resp.status_code == 200:
                    data = resp.json()
                    for item in data.get("data", []):
                        if not isinstance(item, dict):
                            continue
                        img_url = item.get("middleURL") or item.get("hoverURL") or item.get("thumbURL")
                        if not img_url or not img_url.startswith("http") or img_url in seen_urls:
                            continue
                        host = (item.get("fromURLHost") or "").strip()
                        if self._is_blocked_host(host) or self._is_blocked_host(img_url):
                            continue
                        w = int(item.get("width") or 0)
                        h = int(item.get("height") or 0)
                        if w > 0 and h > 0 and not _is_acceptable_photo_dims(w, h, min_width=460, min_height=240, min_ratio=0.95):
                            continue
                        title = (item.get("fromPageTitleEnc") or "").replace("<strong>", "").replace("</strong>", "").strip()
                        page_url = (item.get("fromURL") or "").strip()
                        pub_dt = _parse_pub_datetime(
                            raw_ts=item.get("ObjTime") or item.get("createTime"),
                            raw_time_str=str(item.get("bdImgnewsDate") or ""),
                            url=img_url,
                            page_url=page_url,
                            text=title,
                        )
                        seen_urls.add(img_url)
                        results.append({
                            "url": img_url,
                            "page_url": page_url,
                            "title": title or clean_kw,
                            "width": w,
                            "height": h,
                            "host": host,
                            "pub_ts": pub_dt.timestamp() if pub_dt else None,
                            "pub_time": pub_dt.strftime("%Y-%m-%d") if pub_dt else "",
                            "source": "baidu",
                        })
                        if len(results) >= count:
                            break
        except Exception as e:
            print(f"[WebImage] Baidu search error for [{clean_kw}]: {e}")

        # 通道 2: 必应大尺寸横图补充（仅当百度头部高质量结果不足 4 张时触发）
        if len(results) < min(4, count):
            try:
                bing_url = (
                    f"https://www.bing.com/images/search?q={urllib.parse.quote(clean_kw)}"
                    "&qft=+filterui:aspect-wide+filterui:imagesize-large&form=HDRSC2&first=1"
                )
                async with httpx.AsyncClient(headers=self.browser_headers, timeout=5.0, follow_redirects=True) as client:
                    resp = await client.get(bing_url)
                    if resp.status_code == 200:
                        soup = BeautifulSoup(resp.text, "html.parser")
                        for node in soup.select("a.iusc"):
                            try:
                                metadata = json.loads(node.get("m", "{}"))
                            except (TypeError, json.JSONDecodeError):
                                continue
                            image_url = metadata.get("murl")
                            title = (metadata.get("t") or "").strip()
                            purl = metadata.get("purl") or ""
                            host = urllib.parse.urlparse(purl or image_url or "").netloc
                            if not image_url or not title or image_url in seen_urls:
                                continue
                            if self._is_blocked_host(host) or self._is_blocked_host(image_url):
                                continue
                            pub_dt = _parse_pub_datetime(url=image_url, page_url=purl, text=title)
                            seen_urls.add(image_url)
                            results.append({
                                "url": image_url,
                                "page_url": purl,
                                "title": title,
                                "width": 0,
                                "height": 0,
                                "host": host,
                                "pub_ts": pub_dt.timestamp() if pub_dt else None,
                                "pub_time": pub_dt.strftime("%Y-%m-%d") if pub_dt else "",
                                "source": "bing",
                            })
                            if len(results) >= count:
                                break
            except Exception as e:
                print(f"[WebImage] Bing search error for [{clean_kw}]: {e}")

        return results

    async def _download_and_inspect_image(self, img_url: str, min_bytes: int = 15000) -> Optional[Dict[str, Any]]:
        """Download external image with anti-hotlink Referer and verify real pixel dimensions & magic header."""
        headers = dict(self.browser_headers)
        if "baidu.com" in img_url:
            headers["Referer"] = "https://image.baidu.com/"
        elif "weixin.qq.com" in img_url or "qpic.cn" in img_url:
            headers["Referer"] = "https://mp.weixin.qq.com/"
        elif "zhihu.com" in img_url:
            headers["Referer"] = "https://www.zhihu.com/"
        elif "weibo.com" in img_url:
            headers["Referer"] = "https://weibo.com/"
        else:
            headers["Referer"] = "https://www.bing.com/"

        url_hash = hashlib.md5(img_url.encode("utf-8")).hexdigest()[:12]
        filename = f"web_{url_hash}.jpg"
        filepath = IMAGES_DIR / filename

        raw_bytes: Optional[bytes] = None
        if filepath.exists() and filepath.stat().st_size >= min_bytes:
            raw_bytes = filepath.read_bytes()
        else:
            try:
                async with httpx.AsyncClient(headers=headers, timeout=5.0, follow_redirects=True) as client:
                    resp = await client.get(img_url)
                    if resp.status_code == 200 and len(resp.content) >= min_bytes:
                        mime = _detect_image_mime(resp.content)
                        if mime:
                            dims = _get_image_dimensions(resp.content)
                            if dims and _is_acceptable_photo_dims(dims[0], dims[1]):
                                filepath.write_bytes(resp.content)
                                raw_bytes = resp.content
                            elif dims is None:
                                # Cannot verify dims; skip strict landscape risk on unknown binary headers
                                pass
            except Exception as e:
                print(f"[WebImage] Failed to download and cache {img_url}: {e}")
                return None

        if not raw_bytes:
            return None
        mime = _detect_image_mime(raw_bytes)
        dims = _get_image_dimensions(raw_bytes)
        if not mime or not dims or not _is_acceptable_photo_dims(dims[0], dims[1]):
            return None

        return {
            "local_url": f"/storage/images/{filename}",
            "filepath": filepath,
            "width": dims[0],
            "height": dims[1],
            "byte_size": len(raw_bytes),
            "mime": mime,
            "bytes": raw_bytes,
        }

    async def download_and_localize_image(self, img_url: str) -> Optional[str]:
        """Compatibility wrapper returning localized URL string if quality and dimension checks pass."""
        info = await self._download_and_inspect_image(img_url)
        return info["local_url"] if info else None

    def _extract_source_image_contexts(
        self,
        source_content: str,
        fallback_images: Optional[List[str]],
        source_title: str = "",
    ) -> List[Dict[str, Any]]:
        """Collect valid local article images paired with surrounding context snippets (excluding QR/icons/banners)."""
        contexts: List[Dict[str, Any]] = []
        seen_urls: Set[str] = set()

        blocks = [b.strip() for b in (source_content or "").split("\n\n") if b.strip()]
        img_re = re.compile(r'!\[([^\]]*)\]\((/storage/images/[^\s\)]+)\)')

        def register_local_image(local_url: str, alt: str, adj_text: str):
            if not local_url or local_url in seen_urls or not local_url.startswith("/storage/images/"):
                return
            filename = local_url.split("/storage/images/", 1)[1].split("?", 1)[0]
            fpath = IMAGES_DIR / filename
            if not fpath.exists() or fpath.stat().st_size < 12000:
                return
            data = fpath.read_bytes()
            mime = _detect_image_mime(data)
            dims = _get_image_dimensions(data)
            # Require genuine editorial landscape photo proportions (>=480x250, w/h >= 1.05 filters square QR codes)
            if not mime or not dims or not _is_acceptable_photo_dims(dims[0], dims[1], min_width=480, min_height=250, min_ratio=1.05):
                return
            if BOILERPLATE_ALT_RE.search(f"{alt} {adj_text}"):
                return
            seen_urls.add(local_url)
            contexts.append({
                "url": local_url,
                "local_url": local_url,
                "filepath": fpath,
                "width": dims[0],
                "height": dims[1],
                "byte_size": len(data),
                "mime": mime,
                "bytes": data,
                "title": alt if alt and alt != "文章配图" else (adj_text[:80] or source_title or "原文实拍配图"),
                "context": adj_text[:300],
                "host": "原文抓拍",
                "source": "original_article",
            })

        for idx, block in enumerate(blocks):
            matches = list(img_re.finditer(block))
            if not matches:
                continue
            prev_text = blocks[idx - 1] if idx > 0 and not blocks[idx - 1].startswith("![") else ""
            next_text = blocks[idx + 1] if idx + 1 < len(blocks) and not blocks[idx + 1].startswith("![") else ""
            own_text = img_re.sub("", block).strip()
            adj_text = " ".join(part for part in (own_text, prev_text, next_text) if part).strip()
            for m in matches:
                register_local_image(m.group(2), m.group(1).strip(), adj_text)

        for fb_url in (fallback_images or []):
            register_local_image(fb_url, "原文新闻配图", source_title)

        return contexts

    def _build_fallback_search_query(self, article_title: str, source_anchor: str) -> str:
        """Build a concise entity-focused fallback query from article title when paragraph keywords underperform."""
        lead_terms: List[str] = []
        for raw_m in re.findall(r"(?:神舟|嫦娥|天问|天舟|长征|天宫)\s*(?:[一二三四五六七八九十百零]+|\d+)号?", f"{article_title} {source_anchor}"):
            t_clean = raw_m.strip()
            if t_clean not in lead_terms:
                lead_terms.append(t_clean)
        sigs = _extract_version_signatures(f"{article_title} {source_anchor}")
        for mod in sorted(sigs["models"]):
            if mod not in lead_terms:
                lead_terms.append(mod.upper())

        cleaned = re.sub(r"[！!？?，,。.“”\"'：:（）()【】\[\]《》、]+", " ", article_title or "")
        for t in cleaned.split():
            t = t.strip()
            t_stem = re.sub(r"(?:完成|开始|举行|公布|发布|宣布|曝光|回应|解读)$", "", t)
            for candidate_t in (t_stem, t):
                if 2 <= len(candidate_t) <= 8 and candidate_t not in lead_terms:
                    lead_terms.append(candidate_t)
                    break
            if len(t) > 8:
                # Extract short sub-phrases (e.g. 在轨交接 from long clauses)
                for sub in re.findall(r"(?:在轨交接|发射升空|返回地球|着陆场|空间站|发布会|出舱活动|神秘礼物)", t):
                    if sub not in lead_terms:
                        lead_terms.append(sub)
        if source_anchor:
            anchor_short = re.split(r"[，。；！？、\s]", source_anchor.strip())[0][:8]
            if len(anchor_short) >= 2 and anchor_short not in " ".join(lead_terms):
                lead_terms.append(anchor_short)
        return " ".join(lead_terms[:3]).strip() or (article_title or "")[:16].strip()

    @staticmethod
    def _is_clean_sibling_image_url(img_url: str, page_url: str = "") -> bool:
        """Reject template icons, avatars, share buttons, and older-year footer promos on sibling news pages."""
        lower = (img_url or "").lower()
        if not lower.startswith(("http://", "https://")):
            return False
        if any(bad in lower for bad in BLOCKED_IMAGE_HOSTS):
            return False
        if any(marker in lower for marker in ("share.png", "/wbc/imgs/", "qrcode", "avatar", "favicon", "/icon", "/logo")):
            return False
        m_page_yr = re.search(r"/(20\d{2})/", page_url or "")
        m_img_yr = re.search(r"NMediaFile/(20\d{2})/", img_url or "")
        if m_page_yr and m_img_yr and m_page_yr.group(1) != m_img_yr.group(1):
            return False
        return True

    async def _fetch_thepaper_sibling_images(self, queries: List[str], max_articles: int = 3) -> List[Dict[str, Any]]:
        """Fetch cover + article body images from ThePaper (澎湃新闻) matching news reports."""
        items: List[Dict[str, Any]] = []
        seen_pages: Set[str] = set()
        seen_imgs: Set[str] = set()
        headers = {**self.browser_headers, "Referer": "https://www.thepaper.cn/"}
        try:
            async with httpx.AsyncClient(headers=headers, timeout=6.0, follow_redirects=True) as client:
                matched_articles: List[Dict[str, Any]] = []
                for q in queries:
                    if not q:
                        continue
                    resp = await client.post(
                        "https://api.thepaper.cn/search/web/news",
                        json={"word": q, "orderType": 3, "pageNum": 1, "pageSize": 5, "searchType": 1},
                    )
                    if resp.status_code != 200:
                        continue
                    for art in (resp.json().get("data", {}).get("list") or []):
                        cid = str(art.get("contId") or "")
                        if not cid or cid in seen_pages:
                            continue
                        seen_pages.add(cid)
                        clean_title = re.sub(r"<[^>]+>", "", art.get("name", "")).strip()
                        author = (art.get("nodeInfo") or {}).get("name") or "澎湃新闻"
                        pub_dt = _parse_pub_datetime(
                            raw_ts=art.get("pubTimeLong"),
                            raw_time_str=str(art.get("pubTime") or art.get("pubTimeNew") or ""),
                            text=clean_title,
                        )
                        matched_articles.append({
                            "contId": cid,
                            "title": clean_title,
                            "author": author,
                            "pic": art.get("pic") or "",
                            "pub_ts": pub_dt.timestamp() if pub_dt else 0,
                            "pub_time": pub_dt.strftime("%Y-%m-%d %H:%M") if pub_dt else str(art.get("pubTime") or ""),
                        })
                # Sort freshest first so breaking news articles are scraped before older archive hits
                matched_articles.sort(key=lambda a: a.get("pub_ts") or 0, reverse=True)
                matched_articles = matched_articles[:max_articles]

                async def load_detail(art_meta: Dict[str, Any]):
                    cid = art_meta["contId"]
                    page_url = f"https://www.thepaper.cn/newsDetail_forward_{cid}"
                    out: List[Dict[str, Any]] = []
                    try:
                        pg = await client.get(page_url)
                        if pg.status_code == 200:
                            soup = BeautifulSoup(pg.text, "html.parser")
                            nd = soup.find("script", id="__NEXT_DATA__")
                            if nd and nd.string:
                                detail = json.loads(nd.string).get("props", {}).get("pageProps", {}).get("detailData", {}).get("contentDetail", {})
                                body_html = detail.get("content", "")
                                bsoup = BeautifulSoup(body_html, "html.parser")
                                for im in bsoup.select("img"):
                                    u = (im.get("src") or im.get("data-src") or "").strip()
                                    if u and self._is_clean_sibling_image_url(u, page_url):
                                        p_text = im.find_parent().get_text(" ", strip=True) if im.find_parent() else ""
                                        out.append({
                                            "url": u,
                                            "page_url": page_url,
                                            "title": art_meta["title"],
                                            "context": (im.get("alt") or p_text or art_meta["title"])[:200],
                                            "host": f"澎湃新闻·{art_meta['author']}",
                                            "pub_ts": art_meta.get("pub_ts") or None,
                                            "pub_time": art_meta.get("pub_time") or "",
                                            "source": "sibling_article:thepaper",
                                        })
                    except Exception:
                        pass
                    pic = art_meta.get("pic")
                    if pic and self._is_clean_sibling_image_url(pic, page_url):
                        out.append({
                            "url": pic,
                            "page_url": page_url,
                            "title": art_meta["title"],
                            "context": art_meta["title"],
                            "host": f"澎湃新闻·{art_meta['author']}",
                            "pub_ts": art_meta.get("pub_ts") or None,
                            "pub_time": art_meta.get("pub_time") or "",
                            "source": "sibling_article:thepaper",
                        })
                    return out

                detail_batches = await asyncio.gather(*(load_detail(a) for a in matched_articles), return_exceptions=True)
                for batch in detail_batches:
                    if not isinstance(batch, list):
                        continue
                    for c in batch:
                        if c["url"] not in seen_imgs:
                            seen_imgs.add(c["url"])
                            items.append(c)
        except Exception as e:
            print(f"[SiblingOfficial] ThePaper fetch error: {e}")
        return items

    async def _fetch_cctv_sibling_images(self, queries: List[str], max_items: int = 6) -> List[Dict[str, Any]]:
        """Fetch recent matching official news images from CCTV (央视网) search API."""
        items: List[Dict[str, Any]] = []
        seen_urls: Set[str] = set()
        headers = {**self.browser_headers, "Referer": "https://search.cctv.com/"}
        try:
            async with httpx.AsyncClient(headers=headers, timeout=6.0, follow_redirects=True) as client:
                for q in queries:
                    if not q:
                        continue
                    u = f"https://search.cctv.com/ifsearch.php?page=1&qtext={urllib.parse.quote(q)}&sort=date&pageSize=6&type=web"
                    resp = await client.get(u)
                    if resp.status_code != 200:
                        continue
                    for row in (resp.json().get("list") or []):
                        img_url = (row.get("imglink") or "").strip()
                        page_url = (row.get("urllink") or "").strip()
                        title = re.sub(r"<[^>]+>", "", row.get("title", "")).strip()
                        brief = re.sub(r"<[^>]+>", "", row.get("all_content", "")).strip()
                        # Skip full broadcast episode wrappers ("《新闻联播》 20261128", "《军事报道》 20261128") whose thumbnail is a show logo or another segment
                        if not title or re.match(r"^《[^》]+》\s*(?:\d{6,8}|$)", title):
                            continue
                        if not img_url or img_url in seen_urls or not self._is_clean_sibling_image_url(img_url, page_url):
                            continue
                        pub_dt = _parse_pub_datetime(
                            raw_time_str=str(row.get("uploadtime") or ""),
                            url=img_url,
                            page_url=page_url,
                            text=title,
                        )
                        seen_urls.add(img_url)
                        items.append({
                            "url": img_url,
                            "page_url": page_url,
                            "title": title,
                            "context": brief[:200] or title,
                            "host": "央视网",
                            "pub_ts": pub_dt.timestamp() if pub_dt else None,
                            "pub_time": pub_dt.strftime("%Y-%m-%d %H:%M") if pub_dt else str(row.get("uploadtime") or ""),
                            "source": "sibling_article:cctv",
                        })
                        if len(items) >= max_items:
                            return items
        except Exception as e:
            print(f"[SiblingOfficial] CCTV fetch error: {e}")
        return items

    async def _fetch_people_sibling_images(self, queries: List[str], max_articles: int = 3) -> List[Dict[str, Any]]:
        """Fetch non-boilerplate article body images from People's Daily Online (人民网)."""
        items: List[Dict[str, Any]] = []
        seen_pages: Set[str] = set()
        seen_imgs: Set[str] = set()
        headers = {**self.browser_headers, "Referer": "http://search.people.cn/", "Content-Type": "application/json"}
        try:
            async with httpx.AsyncClient(headers=headers, timeout=6.0, follow_redirects=True) as client:
                pages: List[Dict[str, Any]] = []
                for q in queries:
                    if not q:
                        continue
                    resp = await client.post(
                        "http://search.people.cn/search-platform/front/search",
                        json={"key": q, "page": 1, "limit": 6, "hasTitle": True, "hasContent": True, "isFuzzy": True, "type": 0, "sortType": 2},
                    )
                    if resp.status_code != 200:
                        continue
                    recs = (resp.json().get("data") or {}).get("records") or []
                    for rec in recs:
                        url = (rec.get("url") or "").strip()
                        title = re.sub(r"<[^>]+>", "", rec.get("title", "")).strip()
                        if not url or url in seen_pages:
                            continue
                        seen_pages.add(url)
                        pub_dt = _parse_pub_datetime(
                            raw_ts=rec.get("displayTime") or rec.get("inputTime"),
                            page_url=url,
                            text=title,
                        )
                        pages.append({
                            "url": url,
                            "title": title,
                            "pub_ts": pub_dt.timestamp() if pub_dt else 0,
                            "pub_time": pub_dt.strftime("%Y-%m-%d") if pub_dt else "",
                        })

                pages.sort(key=lambda p: p.get("pub_ts") or 0, reverse=True)
                pages = pages[:max_articles]

                async def scrape_page(page_meta: Dict[str, Any]):
                    url = page_meta["url"]
                    title = page_meta["title"]
                    out: List[Dict[str, Any]] = []
                    try:
                        pr = await client.get(url)
                        if pr.status_code == 200:
                            soup = BeautifulSoup(pr.text, "html.parser")
                            for im in soup.select(".rm_txt_con img, #rwb_zw img, .box_con img"):
                                raw_src = (im.get("src") or "").strip()
                                if not raw_src:
                                    continue
                                full_img = urllib.parse.urljoin(url, raw_src)
                                if self._is_clean_sibling_image_url(full_img, url):
                                    out.append({
                                        "url": full_img,
                                        "page_url": url,
                                        "title": title,
                                        "context": (im.get("alt") or title)[:200],
                                        "host": "人民网",
                                        "pub_ts": page_meta.get("pub_ts") or None,
                                        "pub_time": page_meta.get("pub_time") or "",
                                        "source": "sibling_article:people",
                                    })
                    except Exception:
                        pass
                    return out

                batches = await asyncio.gather(*(scrape_page(p) for p in pages), return_exceptions=True)
                for batch in batches:
                    if not isinstance(batch, list):
                        continue
                    for c in batch:
                        if c["url"] not in seen_imgs:
                            seen_imgs.add(c["url"])
                            items.append(c)
        except Exception as e:
            print(f"[SiblingOfficial] People.cn fetch error: {e}")
        return items

    async def _collect_sibling_official_photos(
        self,
        article_title: str,
        source_title: str,
        plan_keywords: List[str],
        source_content: str = "",
    ) -> List[Dict[str, Any]]:
        """Query official/authoritative sibling outlets concurrently and validate downloaded photos."""
        queries: List[str] = []
        # 1. Prioritize each planned slot's own keywords so multi-topic articles cover every slot
        for kw in plan_keywords:
            tokens = [t.strip() for t in kw.split() if 2 <= len(t.strip()) <= 10]
            if not tokens:
                continue
            q_two = " ".join(tokens[:2]).strip()
            if q_two and q_two not in queries:
                queries.append(q_two)

        # 2. Add title core entity query only if room remains
        core_entity_query = self._build_fallback_search_query(source_title or article_title, "")
        ce_tokens = [t.strip() for t in core_entity_query.split() if 2 <= len(t.strip()) <= 10]
        if len(ce_tokens) >= 2:
            q_ce = f"{ce_tokens[0]} {ce_tokens[1]}".strip()
            if q_ce not in queries:
                queries.append(q_ce)

        queries = queries[:4]
        if not queries:
            return []

        tp_res, cctv_res, ppl_res = await asyncio.gather(
            self._fetch_thepaper_sibling_images(queries, max_articles=3),
            self._fetch_cctv_sibling_images(queries, max_items=6),
            self._fetch_people_sibling_images(queries, max_articles=3),
            return_exceptions=True,
        )
        raw_pool: List[Dict[str, Any]] = []
        for batch in (tp_res, cctv_res, ppl_res):
            if isinstance(batch, list):
                raw_pool.extend(batch)

        target_text = f"{article_title} {source_title} {' '.join(plan_keywords)} {(source_content or '')[:500]}"
        subject_tokens = [
            t.lower()
            for q in queries
            for t in q.split()
            if len(t.strip()) >= 2 and t.strip() not in GENERIC_SEARCH_STOPWORDS
        ]
        # Also include normalized Chinese mission form if _extract_version_signatures converted 二十三 -> 23
        for m in _extract_version_signatures(target_text)["missions"]:
            pref, num = m.split(":", 1)
            subject_tokens.append(f"{pref}{num}".lower())
        filtered: List[Dict[str, Any]] = []
        seen_u: Set[str] = set()
        for cand in raw_pool:
            u = cand["url"]
            cand_title = cand.get("title", "")
            cand_title_l = cand_title.lower()
            if u in seen_u:
                continue
            if subject_tokens and not any(tok in cand_title_l for tok in subject_tokens):
                continue
            if _has_version_conflict(target_text, f"{cand_title} {cand.get('context', '')}"):
                continue
            stale, _ = _is_stale_for_target(target_text, cand)
            if stale:
                continue
            seen_u.add(u)
            filtered.append(cand)

        if not filtered:
            return []

        filtered.sort(key=lambda c: (_freshness_score(c), self._host_score(c.get("host") or c.get("url", ""))), reverse=True)
        targets = filtered[:8]
        dl_results = await asyncio.gather(
            *(self._download_and_inspect_image(c["url"]) for c in targets),
            return_exceptions=True,
        )
        verified_pool: List[Dict[str, Any]] = []
        seen_local: Set[str] = set()
        for meta, dl in zip(targets, dl_results):
            if isinstance(dl, dict) and dl.get("local_url") and dl["local_url"] not in seen_local:
                seen_local.add(dl["local_url"])
                verified_pool.append({
                    **dl,
                    "url": meta["url"],
                    "page_url": meta.get("page_url", ""),
                    "title": meta.get("title", ""),
                    "context": meta.get("context", ""),
                    "host": meta.get("host", ""),
                    "pub_ts": meta.get("pub_ts"),
                    "pub_time": meta.get("pub_time", ""),
                    "source": meta.get("source", "sibling_article"),
                })
        return verified_pool

    async def _select_candidate_indices_with_llm(
        self,
        article_title: str,
        paragraph_text: str,
        caption: str,
        visual_expectation: str,
        candidates: List[Dict[str, Any]],
        search_keyword: str = "",
        avoid_scenes: Optional[List[str]] = None,
    ) -> List[int]:
        """Rank/filter candidates via LLM using paragraph context, caption, visual expectation, and candidate metadata."""
        if not candidates:
            return []

        today_str = datetime.now().strftime("%Y-%m-%d")
        lines = []
        for idx, c in enumerate(candidates):
            extra = f" | context={c['context'][:160]}" if c.get("context") else ""
            pub_str = c.get("pub_time") or "未知"
            if _freshness_score(c) >= 30:
                pub_str = f"{pub_str}[当日/48h首发]"
            lines.append(
                f"[{idx}] source={c.get('source')} | pub={pub_str} | {c.get('width')}x{c.get('height')} | "
                f"host={c.get('host') or '-'} | title={c.get('title', '')[:100]}{extra}"
            )

        diversity_hint = (
            f"\n【已使用画面（请优先挑选不同画面/角度避免重复）】：{'; '.join(avoid_scenes[:3])}"
            if avoid_scenes else ""
        )

        prompt = f"""你是严谨的新闻视觉摄影审核主编。请为下方【目标段落】和【图说】筛选真正图文相符且符合首发时效的候选配图索引（按视觉贴合度与新鲜度从高到低返回最多 3 个索引）。
核心原则：**宁缺毋滥，主体强一致，严禁跨事件或跨批次凑数**。若所有候选图都存在明显偏差，直接返回空数组 `[]`。

【当前日期参考】：{today_str}
【文章标题（仅背景参考）】：{article_title}
【目标段落】：{paragraph_text[:400]}
【检索词】：{search_keyword or '-'}
【计划图说】：{caption}
【期望画面】：{visual_expectation or caption}{diversity_hint}

【硬性淘汰标准（触发任一条即淘汰）】：
1. **批次/遥号与时效冲突（高危）**：若本文报道最新发射或近期事件（如“遥三”“第3次”“一箭四星”或最新政策），候选图若是数月前/往年旧报道、或“遥一/首飞/旧批次”图，**直接淘汰**；同等贴合度优先标注 `[当日/48h首发]` 的官媒最新实拍。
2. **跨段/跨主题串台**：必须核对【目标段落】与【计划图说】！段落讲具体地点灾情/街头实景/产品细节时，大会合影、峰会主视觉、领导握手、Logo 背景板哪怕来自同一篇总报道也**必须淘汰**。
3. **实体/型号/阶段错位**：火箭型号、车企车型、人物身份、地点或事件阶段不符必须淘汰。
4. **标题误导警惕**：网页 `title`/`context` 若与【计划图说】核心视觉主体缺乏对应，或属于拼图封面、娱乐八卦、手机端宣传海报，宁可淘汰返回 `[]`。

【候选列表】：
{chr(10).join(lines)}

只输出合法 JSON，不要额外说明：
{{"selected_indices": [0], "reason": "简短说明入选匹配点或全淘汰原因"}}"""

        try:
            raw = await self.llm.chat_completion(
                [
                    {"role": "system", "content": "You are a strict newsroom photo editor. Verify concrete entity, event batch freshness, and visual fit. Reject mismatches cleanly and return valid JSON only."},
                    {"role": "user", "content": prompt},
                ],
                temperature=0.0,
                timeout=22.0,
            )
            parsed = json.loads(_strip_json_fences(raw))
            raw_idxs = parsed.get("selected_indices", [])
            if isinstance(raw_idxs, list):
                valid = []
                for x in raw_idxs:
                    try:
                        xi = int(x)
                    except (TypeError, ValueError):
                        continue
                    if 0 <= xi < len(candidates) and xi not in valid:
                        valid.append(xi)
                return valid[:3]
        except Exception as e:
            print(f"[WebImage] LLM candidate selection fallback: {e}")

        # Deterministic safe fallback: never blindly accept sibling articles without slot-keyword matching
        fallback_query = search_keyword or re.sub(r"[！!？?，,。.“”\"'：:（）()【】]+", " ", caption or paragraph_text[:80] or "")
        return [
            i for i, c in enumerate(candidates)
            if not _has_version_conflict(f"{article_title} {paragraph_text}", f"{c.get('title', '')} {c.get('context', '')}")
            and self._has_matching_subject(fallback_query, f"{c.get('title', '')} {c.get('context', '')}")
        ][:2]

    async def _pick_verified_candidate(
        self,
        candidates: List[Dict[str, Any]],
        article_title: str,
        paragraph_text: str,
        caption: str,
        visual_expectation: str,
        search_kw: str,
        used_cached_urls: Set[str],
        avoid_scenes: List[str],
        vision_available: bool,
    ) -> Tuple[Optional[Dict[str, Any]], str, bool]:
        """Select and visually verify the best unused candidate from a prepared candidate pool."""
        if not candidates:
            return None, "", vision_available

        ranked_indices = await self._select_candidate_indices_with_llm(
            article_title=article_title,
            paragraph_text=paragraph_text,
            caption=caption,
            visual_expectation=visual_expectation,
            candidates=candidates,
            search_keyword=search_kw,
            avoid_scenes=avoid_scenes,
        )
        for cand_idx in ranked_indices:
            cand = candidates[cand_idx]
            if cand.get("local_url") in used_cached_urls or cand.get("url") in used_cached_urls:
                continue

            vision_note = ""
            if vision_available and cand.get("byte_size", 0) <= 2_000_000:
                fit, v_reason = await self._verify_image_visually(
                    cand,
                    article_title=article_title,
                    paragraph_text=paragraph_text,
                    caption=caption,
                    visual_expectation=visual_expectation,
                )
                if fit is False:
                    used_cached_urls.add(cand.get("local_url", ""))
                    if cand.get("url"):
                        used_cached_urls.add(cand["url"])
                    print(f"[WebImage] Vision rejected [{cand.get('title','')[:40]}]: {v_reason}")
                    continue
                elif fit is None and "vision_unavailable" in v_reason:
                    vision_available = False
                elif fit is True and v_reason:
                    vision_note = f"（视觉复核：{v_reason}）"

            return cand, vision_note, vision_available
        return None, "", vision_available

    async def _verify_image_visually(
        self,
        candidate: Dict[str, Any],
        article_title: str,
        paragraph_text: str,
        visual_expectation: str,
        caption: str = "",
    ) -> Tuple[Optional[bool], str]:
        """Inspect downloaded candidate image visually via multimodal model when <=2MB.

        Returns (True/False if evaluated, reason) or (None, reason) if vision is unavailable/skipped.
        """
        raw_bytes = candidate.get("bytes")
        mime = candidate.get("mime")
        if not raw_bytes or not mime or len(raw_bytes) > 2_000_000:
            return None, "skipped_size_or_bytes"

        today_str = datetime.now().strftime("%Y-%m-%d")
        data_url = f"data:{mime};base64,{base64.b64encode(raw_bytes).decode()}"
        prompt = (
            f"请作为专业视觉质检主编，**先客观描述图中实际拍到了什么物体/人物/环境/明显文字，再核对其是否符合下方【图说】【期望画面】与【首发时效】**。\n"
            f"【当前日期参考】：{today_str}\n"
            f"【计划图说】：{caption or visual_expectation}\n"
            f"【期望画面】：{visual_expectation}\n"
            f"【目标段落】：{paragraph_text[:300]}\n"
            f"【文章标题】：{article_title}\n\n"
            f"以下任一情况必须判为 fit=false（淘汰）：\n"
            f"1. **图文场景错位**：如期望现场实景/产品实物/自然灾情/发射画面，图内却是会议室背景墙、发言讲台、合影、纯图表PPT或无关人物肖像（或反之）。\n"
            f"2. **图内文字/编号/日期打脸**：画面横幅、大屏文字、字幕条、任务编号（如遥一 vs 遥三）或日期水印明确指向往年旧事件、错误地点或其他产品。\n"
            f"3. **低质截图与牛皮癣遮挡**：手机 App 整屏截图（电量条、底部导航、点赞图标）、带巨大花哨大字的短视频封面、糊满居中的机构大水印、二维码或纯装饰花纹底图。\n"
            f"（仅当视觉主体清晰吻合期望画面且无明显错批/过期印记时判 fit=true；正规新闻角落台标或与本事件一致的单条底部新闻字幕可放行。）\n"
            f"只返回合法 JSON：{{\"observed\": \"15-30字客观画面白描\", \"fit\": true/false, \"reason\": \"简洁明确的放行或淘汰依据\"}}"
        )

        try:
            raw = await self.llm.chat_completion(
                [
                    {
                        "role": "user",
                        "content": [
                            {"type": "text", "text": prompt},
                            {"type": "image_url", "image_url": {"url": data_url}},
                        ],
                    }
                ],
                temperature=0.0,
                timeout=16.0,
            )
            parsed = json.loads(_strip_json_fences(raw))
            if "fit" in parsed:
                observed = str(parsed.get("observed", "")).strip()
                reason = str(parsed.get("reason", "")).strip()
                summary = f"{observed} — {reason}" if observed and reason else (reason or observed)
                return bool(parsed["fit"]), summary
        except Exception as e:
            return None, f"vision_unavailable:{e}"
        return None, "vision_unparsed"

    async def _save_image_result(self, img_url_or_b64: str, prefix: str, cache_key: str) -> Optional[str]:
        """将远程 URL 或 data:image Base64 统一落盘到 IMAGES_DIR，返回 /storage/images/... 路径。"""
        if not img_url_or_b64:
            return None
        local_file_name = f"{prefix}_{hashlib.md5(cache_key.encode('utf-8')).hexdigest()[:12]}.jpg"
        local_file_path = IMAGES_DIR / local_file_name

        if img_url_or_b64.startswith("http"):
            async with httpx.AsyncClient(timeout=30.0) as client:
                resp = await client.get(img_url_or_b64)
                if resp.status_code == 200:
                    local_file_path.write_bytes(resp.content)
        elif img_url_or_b64.startswith("data:image") and "," in img_url_or_b64:
            _, b64_str = img_url_or_b64.split(",", 1)
            local_file_path.write_bytes(base64.b64decode(b64_str))

        return f"/storage/images/{local_file_name}" if local_file_path.exists() else None

    async def _generate_and_save_ai_image(self, full_prompt: str) -> Optional[str]:
        img_url_or_b64 = await self.llm.generate_image(full_prompt)
        return await self._save_image_result(img_url_or_b64, prefix="ai_gen", cache_key=full_prompt)

    @staticmethod
    def _resolve_local_image_bytes(source_candidate: Dict[str, Any]) -> Tuple[Optional[bytes], str, str]:
        """安全读取本地候选图片字节，防止路径穿越。"""
        raw_bytes = source_candidate.get("bytes")
        mime = source_candidate.get("mime") or "image/jpeg"
        local_url = str(source_candidate.get("local_url") or "")
        filename = "source.jpg"

        if local_url.startswith("/storage/images/"):
            raw_name = Path(local_url.split("/storage/images/", 1)[1].split("?", 1)[0]).name
            if raw_name:
                filename = raw_name
                if not raw_bytes:
                    base_dir = IMAGES_DIR.resolve()
                    target_path = (base_dir / raw_name).resolve()
                    if target_path.is_relative_to(base_dir) and target_path.is_file():
                        raw_bytes = target_path.read_bytes()
                        detected = _detect_image_mime(raw_bytes)
                        if detected:
                            mime = detected
        elif isinstance(source_candidate.get("filepath"), Path):
            fpath: Path = source_candidate["filepath"].resolve()
            if fpath.is_relative_to(IMAGES_DIR.resolve()) and fpath.is_file():
                filename = fpath.name
                if not raw_bytes:
                    raw_bytes = fpath.read_bytes()

        return raw_bytes, mime, filename

    async def _describe_image_for_comic_redraw(
        self,
        raw_bytes: bytes,
        mime: str,
        caption: str,
        article_title: str,
    ) -> str:
        """当生图端不支持 /images/edits 时，先用视觉模型提取构图与主体白描再行漫绘重绘。"""
        if not raw_bytes or len(raw_bytes) > 2_500_000:
            raise ValueError("source image unavailable or exceeds 2.5MB for vision fallback")
        data_url = f"data:{mime};base64,{base64.b64encode(raw_bytes).decode()}"
        describe_prompt = (
            f"Analyze this news photograph for a comic artist who will faithfully redraw the same scene.\n"
            f"Article context: {article_title} | Caption: {caption}\n"
            f"Output a single concise English visual description (45-75 words) covering exact subjects, "
            f"positions, poses, clothing/colors, foreground action, background setting, and camera framing. "
            f"Ignore corner logos, watermarks, or captions. Output plain English text only."
        )
        desc = await self.llm.chat_completion(
            [
                {
                    "role": "user",
                    "content": [
                        {"type": "text", "text": describe_prompt},
                        {"type": "image_url", "image_url": {"url": data_url}},
                    ],
                }
            ],
            temperature=0.1,
            timeout=20.0,
        )
        cleaned = re.sub(r"\s+", " ", (desc or "")).strip()
        if len(cleaned) < 12:
            raise ValueError("vision scene description too short")
        return cleaned

    async def _convert_local_image_to_comic(
        self,
        source_candidate: Dict[str, Any],
        caption: str,
        visual_scene: str,
        article_title: str,
        paragraph_context: str = "",
    ) -> Tuple[Optional[str], str]:
        """将原文实拍图转换为现代新闻漫画风格（优先 /images/edits，不兼容时降级为视觉提取+漫绘重绘）。"""
        raw_bytes, mime, filename = self._resolve_local_image_bytes(source_candidate)
        if not raw_bytes:
            return None, "missing_source_bytes"

        local_url = str(source_candidate.get("local_url") or filename)
        comic_style = self._get_style_prompt_suffix("comic")
        scene_focus = (caption or visual_scene or article_title or paragraph_context[:80] or "the main scene").strip()
        edit_prompt = (
            f"Redraw and restyle this photograph faithfully into {comic_style} "
            f"Preserve the exact subjects, layout, composition, poses, clothing details, and key objects corresponding to: {scene_focus}. "
            f"Clean up photographic glare, messy watermarks, or news ticker noise, and keep the artwork completely free of speech bubbles, captions, or gibberish text."
        )

        # Tier 1: Direct image-to-image /v1/images/edits (supported by gpt-image-1 / gpt-image-2 relays)
        try:
            img_out = await self.llm.edit_image(
                image_bytes=raw_bytes,
                prompt=edit_prompt,
                mime_type=mime,
                filename=filename,
            )
            saved = await self._save_image_result(img_out, prefix="comic_src", cache_key=f"{local_url}:{edit_prompt}")
            if saved:
                return saved, "图生漫直转"
        except Exception as edit_err:
            print(f"[ComicConvert] /images/edits fallback to vision+generate: {edit_err}")

        # Tier 2: Vision structural description + text-to-image comic redraw (works with dall-e-3 etc.)
        scene_desc = visual_scene.strip()
        method_tag = "漫绘重绘"
        try:
            scene_desc = await self._describe_image_for_comic_redraw(raw_bytes, mime, scene_focus, article_title)
            method_tag = "视觉提取+漫绘重绘"
        except Exception as vis_err:
            print(f"[ComicConvert] Vision describe skipped ({vis_err}), using caption scene")
            if not scene_desc:
                scene_desc = f"Editorial scene depicting {scene_focus}. Context: {paragraph_context[:120]}"

        fallback_prompt = (
            f"{scene_desc}. Faithfully rendered in {comic_style} "
            f"Focused on: {scene_focus}."
        )
        img_out = await self.llm.generate_image(fallback_prompt)
        saved = await self._save_image_result(img_out, prefix="comic_vis", cache_key=f"{local_url}:{fallback_prompt}")
        return saved, method_tag

    async def generate_and_insert_images(
        self,
        content: str,
        image_mode: str = "3",
        image_style: str = "photo",
        fallback_images: List[str] = None,
        image_source_preference: str = "web_first",
        on_log: Optional[Callable] = None,
        article_title: str = "",
        source_title: str = "",
        source_content: str = "",
        scene: str = "political_authoritative",
        convert_source_to_comic: bool = False,
    ) -> Tuple[str, List[GeneratedImage], List[Dict[str, Any]]]:
        """
        根据文章脉络与用户偏好执行精准配图流水线：
        1. 优先复用经分辨率与上下文核验的原文实拍图（若开启 convert_source_to_comic，则将其转为漫图）；
        2. 全网多通道检索（官媒同题 + 百度/必应），严格尺寸/版本冲突校验 + LLM 图文匹配审核；
        3. 若 web_only 未找到高匹配度真实图片，则宁缺毋滥跳过；若 web_first/ai_only 则按选定画风（含漫图）AI 生成补齐。
        """
        logs: List[Dict[str, Any]] = []

        def log_step(stage: str, level: str, title: str, message: str, details: str = None):
            item = {"stage": stage, "level": level, "title": title, "message": message, "details": details}
            logs.append(item)
            if on_log:
                try:
                    on_log(item)
                except Exception:
                    pass

        paragraphs = [p for p in content.split("\n\n") if p.strip()]
        if not paragraphs:
            return content, [], logs

        if image_mode == "1":
            num_images = 1
        elif image_mode == "inline":
            num_images = max(2, min(3, len(paragraphs) // 3))
        else:
            num_images = 3

        effective_ai_style = "comic" if (image_style == "comic" or convert_source_to_comic) else image_style
        pref_label = {
            "web_first": "优先全网/原文找图（不足AI补齐）[推荐]",
            "web_only": "仅全网/原文真实图片（0消耗Token）",
            "ai_only": "纯 AI 深度原创生图",
        }.get(image_source_preference, "优先全网/原文找图")
        style_label = {
            "photo": "纪实摄影",
            "real": "写实科技",
            "illustration": "手绘插画",
            "comic": "漫画风格",
        }.get(image_style, image_style)
        comic_note = " | 已开启「原文配图转漫图」" if convert_source_to_comic else ""

        log_step(
            stage="image",
            level="info",
            title="配图场景规划启动",
            message=f"正文共 {len(paragraphs)} 段，配图规格 {num_images} 张（偏好：【{pref_label}】，画风：{style_label}{comic_note}）。正在提炼与主题强锚定的配图计划...",
        )

        source_photo_pool = self._extract_source_image_contexts(
            source_content=source_content,
            fallback_images=fallback_images,
            source_title=source_title or article_title,
        )
        # Also localize remote http(s) fallback images (e.g. topic resolve / hotspot cover images)
        existing_locals = {s["local_url"] for s in source_photo_pool}
        remote_fallbacks = [
            u.strip() for u in (fallback_images or [])
            if isinstance(u, str) and u.strip().startswith(("http://", "https://"))
            and self._is_clean_sibling_image_url(u.strip())
        ][:5]
        if remote_fallbacks:
            fb_dls = await asyncio.gather(
                *(self._download_and_inspect_image(u) for u in remote_fallbacks),
                return_exceptions=True,
            )
            for fb_url, dl in zip(remote_fallbacks, fb_dls):
                if isinstance(dl, dict) and dl.get("local_url") and dl["local_url"] not in existing_locals:
                    existing_locals.add(dl["local_url"])
                    source_photo_pool.append({
                        **dl,
                        "url": fb_url,
                        "title": source_title or article_title or "专题依据新闻配图",
                        "context": (source_title or article_title or "")[:200],
                        "host": "专题依据实拍",
                        "source": "original_article",
                    })
        if source_photo_pool:
            log_step(
                stage="image",
                level="info",
                title=f"已纳管 {len(source_photo_pool)} 张原文合格实拍图",
                message="已自动剔除过小图、竖屏海报与二维码并绑定原文语境，将优先用于契合段落（支持直接转漫绘）。" if convert_source_to_comic else "已自动剔除过小图、竖屏海报与二维码并绑定原文语境，将优先用于契合段落。",
            )

        commentary_rule = (
            "\n7. **点评/评论稿实拍转化规则（重要）**：点评稿段落常偏分析议论或使用简称（如“长六丙”“三平测发流程”“产业链分工”）。"
            "切勿把抽象流程或评论词当搜图词！请将该段讨论的具体新闻主体转为**公开新闻里真实可拍的实体与现场**（例如把“长六丙三平测发”转为 `search_keyword`: `长征六号丙 发射 现场`，`fallback_keyword`: `长六丙 发射`；"
            "图说写为“长征六号丙运载火箭执行发射任务”，`visual_expectation` 写发射或火箭实拍现场，不要苛求厂房内部流水线等罕见画面）。"
            if scene == "topic_commentary" else ""
        )
        comic_visual_rule = (
            "\n8. **漫绘视觉构图提示**：当前启用了漫画视觉风格，`visual_scene` 请重点描绘富有叙事张力的具体人物动作、场景空间景别、道具细节与色彩光影（英文 25~45 词），禁止包含文字/对话框描述。"
            if effective_ai_style == "comic" else ""
        )
        source_title_hint = (
            f"\n【原始参考素材标题】：{source_title}"
            if source_title and source_title.strip() != article_title.strip() else ""
        )

        plan_prompt = f"""你是一名顶级新闻画报摄影总监与今日头条视觉主编。
请通读文章标题与各段落，挑选最多 {num_images} 个**画面具体可感知、信息关联度高**的段落，规划图文高度咬合的配图方案。

【防图文错位核心铁律】：
1. **单段独立锚定，忌跨段串台**：`search_keyword`、`fallback_keyword`、`caption` 和 `visual_expectation` 必须**只围绕该段自身所讲的具体地点/事件/人物/实物**来写！绝不允许把文章前段的会议峰会或背景标题词汇混入具体案例段。
2. **只选有实体画面感的段落**：优先地标现场、天灾气象/交通、科技工程/火箭卫星、消费产品实物、人物与会场实景；纯抒情过渡或干瘪统计总结段落不要硬配图。
3. **检索词须具象可搜图**：
   - `search_keyword` 用空格分隔 2-4 个实体+场景中文短词（如 `浙江 玉环 台风 暴雨`、`长征六号丙 运载火箭 发射`），剔除“不到50天”“显著增长”等不可搜图修饰语。
   - `fallback_keyword` 提供全称/简称同义替换（如 `长六丙 发射`），严禁偏离该段主体。
4. **图说所见即所说（10~28字）**：`caption` 用自然凝练的新闻短句写明画面应呈现的主体与动作，忌照抄长句统计或带括号注释。
5. **正反边界写透**：`visual_expectation` 按 `必含画面：...；排除画面：...` 写清必含要素与高频错配反例。
6. `source_anchor` 必须从对应目标段落逐字摘录至少 4 个连续汉字，程序会严格校验。{commentary_rule}{comic_visual_rule}

严格输出合法 JSON 数组（不要代码围栏）：
[
  {{
    "paragraph_index": 1,
    "source_anchor": "中国空间站举行在轨交接仪式",
    "caption": "航天员乘组在中国空间站完成在轨交接仪式",
    "search_keyword": "神舟二十三号 空间站 在轨交接",
    "fallback_keyword": "中国空间站 航天员 在轨交接",
    "visual_expectation": "必含画面：航天员在中国空间站舱内举行交接或合影实拍；排除画面：手机UI截图、大字海报、地面夜间着陆返回舱、室内新闻发布会讲台",
    "visual_scene": "Astronauts inside a bright Chinese space station module during an orbital crew handover, balanced wide framing, crisp lighting"
  }}
]

【文章标题】：{article_title}{source_title_hint}
【待分析文章段落】：
{json.dumps([{"paragraph_index": i, "text": p[:500]} for i, p in enumerate(paragraphs)], ensure_ascii=False)}
"""

        generated_list: List[GeneratedImage] = []
        image_plans: List[Dict[str, Any]] = []
        try:
            res = await self.llm.chat_completion(
                [
                    {"role": "system", "content": "You are a professional photo editor. Output valid JSON array only."},
                    {"role": "user", "content": plan_prompt},
                ],
                temperature=0.25,
                timeout=35.0,
            )
            raw_plans = json.loads(_strip_json_fences(res))
            if not isinstance(raw_plans, list):
                raise ValueError("配图计划必须是 JSON 数组")

            seen_paragraphs: Set[int] = set()
            for plan in raw_plans:
                if not isinstance(plan, dict):
                    continue
                try:
                    p_idx = int(plan.get("paragraph_index"))
                except (TypeError, ValueError):
                    continue
                if not 0 <= p_idx < len(paragraphs) or p_idx in seen_paragraphs:
                    continue
                anchor = (plan.get("source_anchor") or "").strip()
                if len(anchor) < 4 or anchor not in paragraphs[p_idx]:
                    continue
                caption = (plan.get("caption") or "").strip()
                search_kw = (plan.get("search_keyword") or "").strip()
                if not caption or not search_kw:
                    continue
                kw_terms = [t.strip() for t in search_kw.split() if t.strip()]
                if len(kw_terms) < 2:
                    continue
                para_text = paragraphs[p_idx]
                fallback_kw = (plan.get("fallback_keyword") or "").strip()
                para_missions = _extract_version_signatures(para_text)["missions"]
                kw_terms_all = kw_terms + [t.strip() for t in fallback_kw.split() if t.strip()]
                grounded = any(
                    t in para_text
                    or (len(t) >= 4 and (t[:2] in para_text or t[-2:] in para_text))
                    or bool(_extract_version_signatures(t)["missions"] & para_missions)
                    for t in kw_terms_all
                )
                if not grounded:
                    continue
                seen_paragraphs.add(p_idx)
                plan["paragraph_index"] = p_idx
                plan["source_anchor"] = anchor
                plan["caption"] = caption
                plan["search_keyword"] = search_kw
                plan["fallback_keyword"] = fallback_kw
                image_plans.append(plan)

            if not image_plans:
                raise ValueError("没有配图计划能通过原文段落锚点校验")

            log_step(
                stage="image",
                level="success",
                title="配图场景规划完成",
                message=f"成功规划 {len(image_plans)} 处具象插图点与强主体检索词。",
            )
        except Exception as e:
            log_step(
                stage="image",
                level="warning",
                title="配图规划模型解析异常",
                message=f"配图规划未通过校验: {e}，已启用段落实体兜底规划。",
            )
            # Clean anchor fallback grounded directly in real paragraphs
            fallback_p_idx = min(1, len(paragraphs) - 1)
            first_clause = re.split(r"[，。；！？\n]", re.sub(r"[#*\s]+", "", paragraphs[fallback_p_idx]))[0]
            anchor_snip = first_clause[:24] if len(first_clause) >= 4 else re.sub(r"[#*\s]+", "", paragraphs[fallback_p_idx])[:24]
            if len(anchor_snip) >= 4:
                image_plans = [{
                    "paragraph_index": fallback_p_idx,
                    "source_anchor": anchor_snip,
                    "caption": anchor_snip,
                    "search_keyword": self._build_fallback_search_query(paragraphs[fallback_p_idx][:60], anchor_snip),
                    "fallback_keyword": self._build_fallback_search_query(article_title, anchor_snip),
                    "visual_expectation": f"必含画面：{anchor_snip}；排除画面：无关会议背景板、手机截图、文字海报",
                    "visual_scene": "",
                }]

        style_suffix = self._get_style_prompt_suffix(effective_ai_style)
        used_cached_urls: Set[str] = set()
        avoid_scenes: List[str] = []
        vision_available = True

        # Pre-collect sibling official/authoritative articles' photos once across all slots
        sibling_official_pool: List[Dict[str, Any]] = []
        if image_source_preference in ("web_first", "web_only") and image_plans:
            plan_kws = [p.get("search_keyword", "") for p in image_plans[:num_images]]
            sibling_official_pool = await self._collect_sibling_official_photos(
                article_title=article_title,
                source_title=source_title,
                plan_keywords=plan_kws,
                source_content=source_content or content,
            )
            if sibling_official_pool:
                hosts_preview = " / ".join(dict.fromkeys(c.get("host", "官媒") for c in sibling_official_pool[:4]))
                log_step(
                    stage="image",
                    level="info",
                    title=f"已采编 {len(sibling_official_pool)} 张跨平台同题官媒配图",
                    message=f"已从【{hosts_preview}】同题新闻报道中抓取并校验高清新闻照片，将优先用于契合段落。",
                )

        for idx, item in enumerate(image_plans[:num_images]):
            p_idx = item["paragraph_index"]
            caption = item["caption"].removeprefix("▲ AI示意图：").removeprefix("▲ 原图漫绘：").removeprefix("▲ 漫绘示意图：").strip()
            search_kw = item["search_keyword"].strip()
            fallback_kw = (item.get("fallback_keyword") or "").strip()
            source_anchor = item["source_anchor"]
            paragraph_context = paragraphs[p_idx]
            visual_expectation = (item.get("visual_expectation") or caption).strip()
            visual_scene = (item.get("visual_scene") or "").strip()

            scene_desc = visual_scene or (
                f"Editorial visual scene illustrating: {caption or source_anchor}. "
                f"Paragraph context: {paragraph_context[:140]}."
            )
            full_prompt = (
                f"{scene_desc} Strictly depicting only subjects supported by this caption: {caption or source_anchor}. "
                f"{style_suffix} No overlaid text, watermarks, or invented faces/logos."
            )

            slot_matched = False
            target_check_text = f"{article_title} {source_title} {paragraph_context} {search_kw}"

            # 1) Priority 1: Original scraped article cached photos (also checked in ai_only when convert_source_to_comic=True)
            if source_photo_pool and (image_source_preference in ("web_first", "web_only") or convert_source_to_comic):
                unused_source_photos = [
                    s for s in source_photo_pool
                    if s["local_url"] not in used_cached_urls
                    and not _has_version_conflict(target_check_text, s.get("title", "") + " " + s.get("context", ""))
                ]
                if unused_source_photos:
                    chosen, v_note, vision_available = await self._pick_verified_candidate(
                        candidates=unused_source_photos,
                        article_title=article_title or source_title,
                        paragraph_text=paragraph_context,
                        caption=caption,
                        visual_expectation=visual_expectation,
                        search_kw=search_kw,
                        used_cached_urls=used_cached_urls,
                        avoid_scenes=avoid_scenes,
                        vision_available=vision_available,
                    )
                    if not chosen and convert_source_to_comic:
                        # When user explicitly asks to turn source photos into comics, avoid starving generic-titled photos
                        remaining_clean = [s for s in unused_source_photos if s["local_url"] not in used_cached_urls]
                        if remaining_clean:
                            chosen = remaining_clean[0]
                            v_note = "（已按原文顺序选用合规实拍图转漫绘）"

                    if chosen:
                        used_cached_urls.add(chosen["local_url"])
                        avoid_scenes.append(chosen.get("title") or caption)
                        if convert_source_to_comic:
                            log_step(
                                stage="image",
                                level="info",
                                title=f"原文配图转漫绘中 [图{idx+1}/{num_images}]",
                                message=f"已锚定原文实拍【{chosen.get('width')}x{chosen.get('height')}】，正在执行新闻漫画风格重绘...",
                            )
                            try:
                                comic_url, method_note = await self._convert_local_image_to_comic(
                                    source_candidate=chosen,
                                    caption=caption,
                                    visual_scene=visual_scene,
                                    article_title=article_title or source_title,
                                    paragraph_context=paragraph_context,
                                )
                                if comic_url:
                                    generated_list.append(GeneratedImage(
                                        paragraph_index=p_idx,
                                        image_url=comic_url,
                                        caption=f"▲ 原图漫绘：{caption}",
                                        prompt=f"comic_from_source:{search_kw}",
                                    ))
                                    slot_matched = True
                                    log_step(
                                        stage="image",
                                        level="success",
                                        title=f"原图转漫图成功 [图{idx+1}/{num_images}]",
                                        message=f"已完成原图漫绘转换（{method_note}），图说：“{caption}”{v_note}",
                                    )
                            except Exception as comic_err:
                                log_step(
                                    stage="image",
                                    level="warning",
                                    title=f"原图转漫失败，自动保留原图 [图{idx+1}/{num_images}]",
                                    message=f"漫绘转换接口异常（{comic_err}），已保留原文高清实拍图保底。",
                                )
                        if not slot_matched:
                            generated_list.append(GeneratedImage(
                                paragraph_index=p_idx,
                                image_url=chosen["local_url"],
                                caption=caption,
                                prompt=f"original_article:{search_kw}",
                            ))
                            slot_matched = True
                            log_step(
                                stage="image",
                                level="success",
                                title=f"原文高清实拍匹配成功 [图{idx+1}/{num_images}]",
                                message=f"直接选用经语境与像素核验的原文实拍图【{chosen.get('width')}x{chosen.get('height')}】，图说：“{caption}”{v_note}",
                            )

            if not slot_matched and image_source_preference in ("web_first", "web_only"):
                log_step(
                    stage="image",
                    level="info",
                    title=f"全网/官媒同题配图匹配 [图{idx+1}/{num_images}]",
                    message=f"检索关键词：“{search_kw}”，正在筛选尺寸、主体与画面一致性...",
                )

                # 2) Priority 2: Sibling official / mainstream outlets (must match THIS slot's keywords/primary entity & freshness)
                if not slot_matched and sibling_official_pool:
                    unused_sibling_photos = [
                        c for c in sibling_official_pool
                        if c.get("local_url") not in used_cached_urls
                        and c.get("url") not in used_cached_urls
                        and not _has_version_conflict(target_check_text, f"{c.get('title', '')} {c.get('context', '')}")
                        and not _is_stale_for_target(target_check_text, c)[0]
                        and self._matches_slot_keywords(search_kw, fallback_kw, f"{c.get('title', '')} {c.get('context', '')}")
                    ]
                    unused_sibling_photos.sort(key=lambda c: _freshness_score(c), reverse=True)
                    chosen, v_note, vision_available = await self._pick_verified_candidate(
                        candidates=unused_sibling_photos,
                        article_title=article_title or source_title,
                        paragraph_text=paragraph_context,
                        caption=caption,
                        visual_expectation=visual_expectation,
                        search_kw=search_kw,
                        used_cached_urls=used_cached_urls,
                        avoid_scenes=avoid_scenes,
                        vision_available=vision_available,
                    )
                    if chosen:
                        used_cached_urls.add(chosen["local_url"])
                        if chosen.get("url"):
                            used_cached_urls.add(chosen["url"])
                        avoid_scenes.append(chosen.get("context") or chosen.get("title") or caption)
                        generated_list.append(GeneratedImage(
                            paragraph_index=p_idx,
                            image_url=chosen["local_url"],
                            caption=caption,
                            prompt=f"{chosen.get('source', 'sibling_article')}:{search_kw}",
                        ))
                        slot_matched = True
                        pub_tag = f" | 首发:{chosen.get('pub_time')}" if chosen.get("pub_time") else ""
                        log_step(
                            stage="image",
                            level="success",
                            title=f"同题官媒报道配图成功 [图{idx+1}/{num_images}]",
                            message=f"跨平台提取【{chosen.get('host') or '权威媒体'} | {chosen.get('width')}x{chosen.get('height')}{pub_tag}】同题文章实拍图《{chosen.get('title', '')[:30]}》，图说：“{caption}”{v_note}",
                        )

                # 3) Priority 3: General web image search (Baidu pn=0 + Bing aspect-wide, scoped to slot scene & freshness)
                if not slot_matched:
                    raw_web = await self.search_web_images(search_kw, count=10)
                    stale_dropped = 0
                    filtered_web: List[Dict[str, Any]] = []
                    for c in raw_web:
                        if _has_version_conflict(target_check_text, c.get("title", "")):
                            continue
                        is_stale, _ = _is_stale_for_target(target_check_text, c)
                        if is_stale:
                            stale_dropped += 1
                            continue
                        filtered_web.append(c)

                    has_direct_match = any(
                        self._matches_slot_keywords(search_kw, fallback_kw, c.get("title", ""))
                        for c in filtered_web
                    )
                    if len(filtered_web) < 2 or not has_direct_match:
                        alt_kw = (
                            fallback_kw
                            if fallback_kw and fallback_kw != search_kw
                            else self._build_fallback_search_query(search_kw, source_anchor)
                        )
                        if alt_kw and alt_kw != search_kw:
                            extra_web = await self.search_web_images(alt_kw, count=8)
                            seen_w = {c["url"] for c in filtered_web}
                            for c in extra_web:
                                if c["url"] in seen_w or _has_version_conflict(target_check_text, c.get("title", "")):
                                    continue
                                is_stale, _ = _is_stale_for_target(target_check_text, c)
                                if is_stale:
                                    stale_dropped += 1
                                    continue
                                filtered_web.append(c)

                    if stale_dropped:
                        log_step(
                            stage="image",
                            level="info",
                            title=f"首发时效性拦截 [图{idx+1}/{num_images}]",
                            message=f"已自动剔除 {stale_dropped} 张往年或过时旧报道候选图，优先保留当日/近期首发实拍。",
                        )

                    filtered_web.sort(
                        key=lambda c: (
                            1 if self._matches_slot_keywords(search_kw, fallback_kw, c.get("title", "")) else 0,
                            _freshness_score(c),
                            self._host_score(c.get("host") or c.get("url", "")),
                        ),
                        reverse=True,
                    )

                    download_targets = [
                        c for c in filtered_web
                        if c["url"] not in used_cached_urls
                    ][:5]
                    candidate_pool: List[Dict[str, Any]] = []
                    if download_targets:
                        dl_results = await asyncio.gather(
                            *(self._download_and_inspect_image(c["url"]) for c in download_targets),
                            return_exceptions=True,
                        )
                        for meta, dl in zip(download_targets, dl_results):
                            if isinstance(dl, dict) and dl.get("local_url") and dl.get("local_url") not in used_cached_urls:
                                candidate_pool.append({
                                    **dl,
                                    "url": meta["url"],
                                    "page_url": meta.get("page_url", ""),
                                    "title": meta.get("title", ""),
                                    "host": meta.get("host", ""),
                                    "pub_ts": meta.get("pub_ts"),
                                    "pub_time": meta.get("pub_time", ""),
                                    "source": meta.get("source", "web"),
                                })

                    chosen, v_note, vision_available = await self._pick_verified_candidate(
                        candidates=candidate_pool,
                        article_title=article_title or source_title,
                        paragraph_text=paragraph_context,
                        caption=caption,
                        visual_expectation=visual_expectation,
                        search_kw=search_kw,
                        used_cached_urls=used_cached_urls,
                        avoid_scenes=avoid_scenes,
                        vision_available=vision_available,
                    )
                    if chosen:
                        used_cached_urls.add(chosen["local_url"])
                        if chosen.get("url"):
                            used_cached_urls.add(chosen["url"])
                        avoid_scenes.append(chosen.get("title") or caption)
                        generated_list.append(GeneratedImage(
                            paragraph_index=p_idx,
                            image_url=chosen["local_url"],
                            caption=caption,
                            prompt=f"{chosen.get('source')}:{search_kw}",
                        ))
                        slot_matched = True
                        log_step(
                            stage="image",
                            level="success",
                            title=f"全网真实配图成功 [图{idx+1}/{num_images}]",
                            message=f"选中【{chosen.get('width')}x{chosen.get('height')} | {chosen.get('host') or '全网新闻'}】图片，图说：“{caption}”{v_note}",
                        )

            if not slot_matched and image_source_preference == "web_only":
                log_step(
                    stage="image",
                    level="info",
                    title=f"跳过低匹配图{idx+1}",
                    message="全网与原文未筛选到满足画面一致性的照片，按【仅真实配图】策略宁缺毋滥跳过。",
                )
            elif not slot_matched and image_source_preference in ("web_first", "ai_only"):
                if idx > 0:
                    await asyncio.sleep(1.5)
                is_comic_ai = effective_ai_style == "comic"
                ai_title_prefix = "AI 漫绘" if is_comic_ai else "AI "
                cap_prefix = "▲ 漫绘示意图：" if is_comic_ai else "▲ AI示意图："
                log_step(
                    stage="image",
                    level="info",
                    title=f"{ai_title_prefix}{'补充' if image_source_preference == 'web_first' else '深度'}生图渲染 [图{idx+1}/{num_images}]",
                    message=f"正在渲染贴合正文的{'现代新闻漫画图' if is_comic_ai else '具象插图'}，图说：“{caption}”...",
                )
                try:
                    local_url = await self._generate_and_save_ai_image(full_prompt)
                    if local_url:
                        generated_list.append(GeneratedImage(
                            paragraph_index=p_idx,
                            image_url=local_url,
                            caption=f"{cap_prefix}{caption}",
                            prompt=full_prompt,
                        ))
                        slot_matched = True
                        log_step(
                            stage="image",
                            level="success",
                            title=f"{ai_title_prefix}{'补充' if image_source_preference == 'web_first' else ''}生图成功 [图{idx+1}/{num_images}]",
                            message=f"成功生成并本地转存，图说：“{caption}”",
                        )
                except Exception as e:
                    log_step(
                        stage="image",
                        level="warning",
                        title=f"{ai_title_prefix}生图异常 [图{idx+1}/{num_images}]",
                        message=f"调用中转站生图失败: {e}",
                    )

        if not generated_list:
            log_step(
                stage="image",
                level="warning",
                title="未插入配图",
                message="未检索到高匹配度的真实配图且未启用/成功 AI 补齐，已保持纯文本排版（避免错配无关照片）。",
            )

        sorted_images = sorted(generated_list, key=lambda x: x.paragraph_index, reverse=True)
        for img in sorted_images:
            img_markdown = f"![{img.caption}]({img.image_url})"
            if 0 <= img.paragraph_index < len(paragraphs):
                paragraphs.insert(img.paragraph_index + 1, img_markdown)
            else:
                paragraphs.append(img_markdown)

        new_content = "\n\n".join(paragraphs)
        return new_content, generated_list, logs
