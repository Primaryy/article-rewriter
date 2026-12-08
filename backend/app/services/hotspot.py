import os
import re
import json
import asyncio
import datetime
import hashlib
import xml.etree.ElementTree as ET
from pathlib import Path
from typing import List, Dict, Any, Optional
from urllib.parse import quote, urljoin, urlparse
import httpx
from bs4 import BeautifulSoup

from ..schemas import HotspotItem, HotspotListResponse, HotspotConfig, PushLogItem, PlatformOption, TopicResolveResponse
from ..config import STORAGE_DIR
from .scraper import ArticleScraper
BEIJING_TZ = datetime.timezone(datetime.timedelta(hours=8))
HOTSPOTS_CACHE_FILE = STORAGE_DIR / "hotspots.json"
HOTSPOT_CONFIG_FILE = STORAGE_DIR / "hotspot_config.json"
PUSH_LOGS_FILE = STORAGE_DIR / "push_logs.json"

TOPHUB_PLATFORMS = {
    "微博": {"id": "weibo", "name": "微博热搜", "icon": "🟡", "cat": "news_social", "label": "社会热议"},
    "知乎": {"id": "zhihu", "name": "知乎热榜", "icon": "🔵", "cat": "news_discussion", "label": "深度问答"},
    "微信": {"id": "weixin", "name": "微信热门", "icon": "🟢", "cat": "news_hot", "label": "深度图文"},
    "百度": {"id": "baidu", "name": "百度热搜", "icon": "🔍", "cat": "news_hot", "label": "全网焦点"},
    "36氪": {"id": "36kr", "name": "36氪", "icon": "⚡", "cat": "news_tech", "label": "科技创投"},
    "虎嗅网": {"id": "huxiu", "name": "虎嗅网", "icon": "🐯", "cat": "news_tech", "label": "商业深度"},
    "腾讯新闻": {"id": "qqnews", "name": "腾讯新闻", "icon": "🐧", "cat": "news_hot", "label": "综合资讯"},
    "哔哩哔哩": {"id": "bilibili", "name": "哔哩哔哩", "icon": "📺", "cat": "news_entertainment", "label": "年轻人文化"},
    "抖音": {"id": "douyin", "name": "抖音热点", "icon": "🎵", "cat": "news_entertainment", "label": "短视频爆款"},
}

NEWSNOW_SOURCES = {
    "weibo": ("微博热搜", "🟡", "news_social", "社会热议"),
    "zhihu": ("知乎热榜", "🔵", "news_discussion", "深度问答"),
    "baidu": ("百度热搜", "🔍", "news_hot", "全网焦点"),
    "toutiao": ("今日头条", "🔴", "news_hot", "今日头条"),
    "36kr": ("36氪", "⚡", "news_tech", "科技创投"),
    "ithome": ("IT之家", "🖥️", "news_tech", "硬核科技"),
    "wallstreetcn-hot": ("华尔街见闻", "📈", "news_finance", "产经深度"),
    "bilibili": ("哔哩哔哩", "📺", "news_entertainment", "年轻人文化"),
    "douyin": ("抖音", "🎵", "news_entertainment", "短视频热点"),
    "tieba": ("百度贴吧", "🟤", "news_discussion", "社区热议"),
}

HARDTECH_KEYWORDS_RE = re.compile(
    r"航天|火箭|卫星|神舟|长征|空间站|嫦娥|探月|航展|发动机|大飞机|C919|芯片|光刻|晶圆|半导体|算力|大模型|AI|人工智能|机器人|人形|具身|大桥|高铁|铁路|隧道|盾构|跨海|特高压|水电|核电|风电|光伏|储能|电池|固态|新能源|宁德|比亚迪|华为|低空|无人机|量子|超算|深海|邮轮|造船|港口|自动驾驶|智驾|工业软件|国产替代|商业航天|基建",
    re.IGNORECASE,
)

TOPIC_ONLY_PLATFORMS = {"weibo", "baidu", "tieba", "bilibili", "douyin"}
TOPIC_ONLY_URL_RE = re.compile(
    r"toutiao\.com/(?:trending|hot-event)/|/trending/\d+|s\.weibo\.com/weibo|(?:^|//)(?:www\.)?baidu\.com/s\?|tieba\.baidu\.com/hottopic|search\.bilibili\.com/|douyin\.com/",
    re.IGNORECASE,
)


class HotspotService:
    def __init__(self):
        STORAGE_DIR.mkdir(parents=True, exist_ok=True)
        self.scraper = ArticleScraper()
        self.headers = {
            "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36",
            "Referer": "https://www.toutiao.com/"
        }

    def load_config(self) -> HotspotConfig:
        if HOTSPOT_CONFIG_FILE.exists():
            try:
                with open(HOTSPOT_CONFIG_FILE, "r", encoding="utf-8") as f:
                    data = json.load(f)
                    return HotspotConfig(**data)
            except Exception:
                pass
        cfg = HotspotConfig()
        self.save_config(cfg)
        return cfg

    def save_config(self, cfg: HotspotConfig) -> HotspotConfig:
        with open(HOTSPOT_CONFIG_FILE, "w", encoding="utf-8") as f:
            json.dump(cfg.model_dump(), f, ensure_ascii=False, indent=2)
        return cfg

    async def _send_webhook(self, cfg: HotspotConfig, brief_text: str) -> tuple[bool, str]:
        if not cfg.auto_push_webhook:
            return True, "disabled"

        parsed = urlparse(cfg.webhook_url)
        if parsed.scheme != "https" or not parsed.hostname:
            return False, "Webhook 地址必须是有效的 HTTPS URL。"

        host = parsed.hostname.lower()
        if host == "open.feishu.cn":
            payload = {"msg_type": "text", "content": {"text": brief_text}}
        elif host == "qyapi.weixin.qq.com":
            payload = {"msgtype": "text", "text": {"content": brief_text}}
        elif host == "oapi.dingtalk.com":
            payload = {"msgtype": "text", "text": {"content": brief_text}}
        else:
            return False, "仅支持企业微信、飞书或钉钉机器人 Webhook 地址。"

        try:
            async with httpx.AsyncClient(timeout=10.0, follow_redirects=False) as client:
                response = await client.post(cfg.webhook_url, json=payload)
                response.raise_for_status()
                result = response.json()
                if host == "open.feishu.cn" and result.get("code", 0) != 0:
                    return False, result.get("msg", "飞书 Webhook 返回失败。")
                if host == "qyapi.weixin.qq.com" and result.get("errcode", 0) != 0:
                    return False, result.get("errmsg", "企业微信 Webhook 返回失败。")
                if host == "oapi.dingtalk.com" and result.get("errcode", 0) != 0:
                    return False, result.get("errmsg", "钉钉 Webhook 返回失败。")
            return True, "早报已发送到协作群。"
        except Exception as e:
            return False, str(e)

    def _format_hot_value(self, val: Any) -> str:
        if not val:
            return ""
        try:
            num = int(str(val).replace(",", "").strip())
            if num >= 10000000:
                return f"{num / 10000:.0f}万"
            elif num >= 10000:
                return f"{num / 10000:.1f}万"
            elif num > 0:
                return str(num)
        except Exception:
            pass
        return str(val).strip()

    @staticmethod
    def _format_pub_ts(ts_val: Any) -> tuple[int, str]:
        """Convert Unix seconds/milliseconds or ISO date to (epoch_sec, 'YYYY-MM-DD HH:MM' Beijing time)."""
        if not ts_val:
            return 0, ""
        try:
            if isinstance(ts_val, (int, float)) or str(ts_val).strip().isdigit():
                ts_num = int(float(ts_val))
                if ts_num > 10_000_000_000:
                    ts_num //= 1000
                if ts_num > 1_000_000_000:
                    dt = datetime.datetime.fromtimestamp(ts_num, tz=BEIJING_TZ)
                    return ts_num, dt.strftime("%Y-%m-%d %H:%M")
            raw = str(ts_val).strip()
            if raw:
                dt = datetime.datetime.fromisoformat(raw.replace("Z", "+00:00"))
                if dt.tzinfo is None:
                    dt = dt.replace(tzinfo=BEIJING_TZ)
                bjt = dt.astimezone(BEIJING_TZ)
                return int(dt.timestamp()), bjt.strftime("%Y-%m-%d %H:%M")
        except Exception:
            pass
        return 0, ""

    @staticmethod
    def _extract_newsnow_heat(extra: Any) -> str:
        if not isinstance(extra, dict):
            return ""
        info = extra.get("info")
        if isinstance(info, str) and re.search(r"(?:热度|热搜值|指数)", info):
            return info.strip()
        return ""

    async def fetch_newsnow(self, client: httpx.AsyncClient) -> List[HotspotItem]:
        """读取 NewsNow 公开榜单；未提供明确热度的数据保持为空。"""
        async def fetch_source(source_id: str, meta: tuple) -> List[HotspotItem]:
            name, icon, category, label = meta
            try:
                response = await client.get(
                    "https://newsnow.world/api/s",
                    params={"id": source_id, "latest": ""},
                    headers={"Referer": "https://newsnow.world/"},
                    timeout=10,
                )
                response.raise_for_status()
                payload = response.json()
                if payload.get("status") not in {"success", "cache"}:
                    return []

                items = []
                for rank, entry in enumerate(payload.get("items", []), 1):
                    title = (entry.get("title") or "").strip()
                    url = (entry.get("url") or entry.get("mobileUrl") or "").strip()
                    if not title or not url.startswith(("https://", "http://")):
                        continue
                    extra = entry.get("extra") or {}
                    abstract = extra.get("hover", "") if isinstance(extra, dict) else ""
                    pub_ts, pub_at = self._format_pub_ts(
                        entry.get("pubDate") or (extra.get("date") if isinstance(extra, dict) else None)
                    )
                    is_official, official_name, reason = self.scraper.detect_official_source(title, abstract, url=url)
                    is_video = source_id in {"bilibili", "douyin"}
                    items.append(HotspotItem(
                        id=f"newsnow_{source_id}_{entry.get('id') or rank}",
                        title=title,
                        source=official_name if is_official else name,
                        platform=source_id,
                        platform_name=name,
                        platform_icon=icon,
                        rank=rank,
                        category="news_political" if is_official else category,
                        category_label="权威时政" if is_official else label,
                        hot_value=self._extract_newsnow_heat(extra),
                        comments_count=0,
                        read_count_est="",
                        abstract=abstract if isinstance(abstract, str) else "",
                        article_url=url,
                        is_official=is_official,
                        official_reason=reason,
                        badge_type="official" if is_official else ("viral" if rank <= 3 else "hot"),
                        content_type="video" if is_video else ("topic" if (source_id in TOPIC_ONLY_PLATFORMS or TOPIC_ONLY_URL_RE.search(url)) else "article"),
                        is_video=is_video,
                        created_at=datetime.datetime.now().strftime("%Y-%m-%d %H:%M"),
                        published_at=pub_at,
                        published_ts=pub_ts,
                    ))
                return items
            except Exception as e:
                print(f"Fetch NewsNow [{source_id}] error: {e}")
                return []

        results = await asyncio.gather(*[
            fetch_source(source_id, meta) for source_id, meta in NEWSNOW_SOURCES.items()
        ])
        return [item for source_items in results for item in source_items]

    async def fetch_hot_board(self, client: httpx.AsyncClient) -> List[HotspotItem]:
        """抓取今日头条官方总榜热点 (头条热榜多数为短视频热点事件)"""
        items = []
        url = "https://www.toutiao.com/hot-event/hot-board/?origin=toutiao_pc"
        try:
            resp = await client.get(url, headers=self.headers, timeout=8)
            if resp.status_code == 200:
                data = resp.json().get("data", [])
                for idx, d in enumerate(data):
                    title = d.get("Title", "").strip()
                    if not title:
                        continue
                    cluster_id = str(d.get("ClusterId", ""))
                    hot_val_raw = d.get("HotValue", "")
                    hot_val_str = self._format_hot_value(hot_val_raw)
                    image_url = d.get("Image", {}).get("url")
                    query_word = d.get("QueryWord") or title

                    # 严格判定信源属性
                    is_official, source_name, reason = self.scraper.detect_official_source(
                        title=title,
                        content=query_word,
                        url=f"https://www.toutiao.com/trending/{cluster_id}/"
                    )

                    cat_list = d.get("InterestCategory") or []
                    primary_cat = cat_list[0] if cat_list else "news_hot"

                    # 细分分类映射
                    if is_official:
                        cat_label = "权威时政"
                        primary_cat = "news_political"
                        display_source = source_name if source_name != "普通资讯/商业自媒体" else "时政权威要闻"
                        badge_type = "official"
                    else:
                        display_source = "今日头条热榜"
                        badge_type = "viral" if idx < 3 else ("hot" if idx < 15 else "normal")
                        if "health" in primary_cat:
                            cat_label = "健康科普"
                        elif "tech" in primary_cat or "technology" in primary_cat:
                            cat_label = "科技前沿"
                            primary_cat = "news_tech"
                        elif "finance" in primary_cat:
                            cat_label = "财经商业"
                            primary_cat = "news_finance"
                        elif "entertainment" in primary_cat or "culture" in primary_cat:
                            cat_label = "娱乐生活"
                            primary_cat = "news_entertainment"
                        else:
                            cat_label = "社会热点"
                            primary_cat = "news_hot"

                    items.append(HotspotItem(
                        id=f"cluster_{cluster_id}_{idx}",
                        title=title,
                        source=display_source,
                        platform="toutiao",
                        platform_name="今日头条",
                        platform_icon="🔴",
                        rank=idx + 1,
                        category=primary_cat,
                        category_label=cat_label,
                        hot_value=hot_val_str,
                        comments_count=0,
                        read_count_est="",
                        abstract="",
                        article_url=f"https://www.toutiao.com/trending/{cluster_id}/",
                        cover_image=image_url,
                        is_official=is_official,
                        official_reason=reason,
                        badge_type=badge_type,
                        content_type="video",
                        is_video=True,
                        created_at=datetime.datetime.now().strftime("%Y-%m-%d %H:%M")
                    ))
        except Exception as e:
            print(f"Fetch Toutiao hot board error: {e}")
        return items

    @staticmethod
    def _format_metric_num(val: int) -> str:
        if val >= 10000:
            return f"{val / 10000:.1f}万"
        return str(val)

    @classmethod
    def _format_engagement_label(cls, likes: int = 0, comments: int = 0) -> str:
        parts = []
        if likes > 0:
            parts.append(f"{cls._format_metric_num(likes)}赞")
        if comments > 0:
            parts.append(f"{cls._format_metric_num(comments)}评")
        return " · ".join(parts)

    async def fetch_toutiao_articles(self, client: httpx.AsyncClient) -> List[HotspotItem]:
        """抓取今日头条各频道优质高互动长图文文章，并并发补全点赞数与评论数"""
        items: List[HotspotItem] = []
        categories = [
            ("news_hot", "社会热点"),
            ("news_tech", "科技前沿"),
            ("news_finance", "财经商业"),
            ("news_society", "民生热点"),
            ("news_entertainment", "娱乐生活")
        ]

        async def fetch_cat(cat_code: str, cat_label: str):
            try:
                url = f"https://www.toutiao.com/api/pc/feed/?category={cat_code}&utm_source=toutiao"
                resp = await client.get(url, headers=self.headers, timeout=8)
                if resp.status_code == 200:
                    return cat_code, cat_label, resp.json().get("data", [])
            except Exception as e:
                print(f"Fetch Toutiao articles [{cat_code}] error: {e}")
            return cat_code, cat_label, []

        cat_batches = await asyncio.gather(*(fetch_cat(c, l) for c, l in categories))

        raw_entries: List[tuple] = []
        seen_ids = set()
        for cat_code, cat_label, data in cat_batches:
            for d in data:
                genre = d.get("article_genre")
                item_id = str(d.get("item_id") or "").strip()
                title = (d.get("title") or "").strip()
                # 严格限制：只保留 article_genre == "article" 的长图文文章，剔除 video, weitoutiao
                if genre != "article" or not item_id or not title or item_id in seen_ids:
                    continue
                seen_ids.add(item_id)
                raw_entries.append((cat_code, cat_label, item_id, d))

        # 并发补全点赞数 (digg_count) 与准确评论数
        sem = asyncio.Semaphore(16)
        mobile_headers = {
            "User-Agent": (
                "Mozilla/5.0 (iPhone; CPU iPhone OS 17_0 like Mac OS X) "
                "AppleWebKit/605.1.15 (KHTML, like Gecko) Version/17.0 Mobile/15E148 Safari/604.1"
            ),
            "Referer": "https://m.toutiao.com/",
        }

        async def fetch_counts(gid: str) -> tuple[str, int, int, int]:
            async with sem:
                try:
                    resp = await client.get(
                        f"https://m.toutiao.com/i{gid}/info/",
                        headers=mobile_headers,
                        timeout=4.0,
                    )
                    if resp.status_code == 200:
                        info = resp.json().get("data") or {}
                        digg = int(info.get("digg_count") or 0)
                        comm = int(info.get("comment_count") or 0)
                        pub_ts = int(info.get("publish_time") or 0)
                        return gid, max(0, digg), max(0, comm), max(0, pub_ts)
                except Exception:
                    pass
                return gid, 0, 0, 0

        stats_map: Dict[str, tuple[int, int, int]] = {}
        if raw_entries:
            count_results = await asyncio.gather(*(fetch_counts(entry[2]) for entry in raw_entries))
            stats_map = {gid: (digg, comm, pub_ts) for gid, digg, comm, pub_ts in count_results}

        for global_rank, (cat_code, cat_label, item_id, d) in enumerate(raw_entries, 1):
            title = (d.get("title") or "").strip()
            source_name = d.get("source", "今日头条")
            feed_comments = int(d.get("comments_count") or 0)
            likes_cnt, info_comments, info_pub_ts = stats_map.get(item_id, (0, 0, 0))
            comments_cnt = max(feed_comments, info_comments)
            pub_ts, pub_at = self._format_pub_ts(info_pub_ts or d.get("behot_time"))

            image_url = d.get("image_url") or (d.get("image_list", [{}])[0].get("url") if d.get("image_list") else None)
            article_url = f"https://www.toutiao.com/article/{item_id}/"
            raw_abstract = (d.get("abstract") or "").strip()

            is_official, official_name, reason = self.scraper.detect_official_source(
                title=title,
                content=raw_abstract,
                url=article_url
            )

            hot_val = self._format_engagement_label(likes=likes_cnt, comments=comments_cnt)
            badge_type = "official" if is_official else ("viral" if (comments_cnt >= 20 or likes_cnt >= 100) else "hot")

            items.append(HotspotItem(
                id=f"tt_art_{item_id}",
                title=title,
                source=official_name if is_official else source_name,
                platform="toutiao",
                platform_name="今日头条",
                platform_icon="🔴",
                rank=global_rank,
                category="news_political" if is_official else cat_code,
                category_label="权威时政" if is_official else cat_label,
                hot_value=hot_val,
                comments_count=comments_cnt,
                likes_count=likes_cnt,
                read_count_est="",
                abstract=raw_abstract,
                article_url=article_url,
                cover_image=image_url,
                is_official=is_official,
                official_reason=reason,
                badge_type=badge_type,
                content_type="article",
                is_video=False,
                created_at=datetime.datetime.now().strftime("%Y-%m-%d %H:%M"),
                published_at=pub_at,
                published_ts=pub_ts,
            ))
        return items

    async def fetch_gmw_articles(self, client: httpx.AsyncClient) -> List[HotspotItem]:
        """直接抓取光明网（新闻中心 / 科技 / 科普 / 百度新闻XML）最新图文报道"""
        listing_sources = (
            ("https://news.gmw.cn/", "news_political", "光明要闻"),
            ("https://tech.gmw.cn/", "news_tech", "光明科技"),
            ("https://kepu.gmw.cn/", "news_tech", "光明科普"),
        )
        article_url_re = re.compile(
            r"^https?://([a-z0-9-]+\.)?gmw\.cn/(?:[a-z0-9-]+/)*(20\d{2})-(\d{2})/(\d{2})/content_\d+\.htm",
            re.I,
        )
        now_dt = datetime.datetime.now(tz=BEIJING_TZ)
        cutoff = now_dt - datetime.timedelta(days=5)

        listing_coros = [client.get(u, headers=self.headers, timeout=8, follow_redirects=True) for u, _, _ in listing_sources]
        xml_coro = client.get("https://news.gmw.cn/baidu_news.xml", headers=self.headers, timeout=8, follow_redirects=True)
        fetched = await asyncio.gather(*listing_coros, xml_coro, return_exceptions=True)

        lastmod_map: Dict[str, tuple[int, str]] = {}
        xml_entries: List[tuple[str, int, str]] = []
        xml_resp = fetched[-1]
        if isinstance(xml_resp, httpx.Response) and xml_resp.status_code == 200:
            try:
                root = ET.fromstring(xml_resp.content[:2_000_000])
                for node in root:
                    if node.tag.rsplit("}", 1)[-1].lower() != "url":
                        continue
                    loc = next((c.text.strip() for c in node if c.tag.rsplit("}", 1)[-1].lower() == "loc" and c.text), "")
                    mod = next((c.text.strip() for c in node if c.tag.rsplit("}", 1)[-1].lower() == "lastmod" and c.text), "")
                    if loc.startswith("http://"):
                        loc = "https://" + loc[len("http://"):]
                    if not article_url_re.match(loc):
                        continue
                    pub_ts, pub_at = self._format_pub_ts(mod)
                    lastmod_map[loc] = (pub_ts, pub_at)
                    xml_entries.append((loc, pub_ts, pub_at))
            except Exception as e:
                print(f"Parse gmw baidu_news.xml error: {e}")

        seen_urls: set[str] = set()
        candidates: List[Dict[str, Any]] = []
        for (base_url, default_cat, default_label), resp in zip(listing_sources, fetched[:-1]):
            if not isinstance(resp, httpx.Response) or resp.status_code != 200:
                continue
            html_txt = resp.content.decode("utf-8", errors="replace")[:1_500_000]
            soup = BeautifulSoup(html_txt, "html.parser")
            for a in soup.find_all("a", href=True):
                art_url = urljoin(str(resp.url), a["href"].strip())
                if art_url.startswith("http://"):
                    art_url = "https://" + art_url[len("http://"):]
                m = article_url_re.match(art_url)
                if not m or art_url in seen_urls:
                    continue
                title = re.sub(r"\s+", " ", a.get_text(" ", strip=True)).strip()
                if len(title) < 8:
                    continue
                yr, mo, dy = int(m.group(2)), int(m.group(3)), int(m.group(4))
                try:
                    day_dt = datetime.datetime(yr, mo, dy, 8, 0, tzinfo=BEIJING_TZ)
                except ValueError:
                    continue
                if day_dt < cutoff:
                    continue
                pub_ts, pub_at = lastmod_map.get(art_url) or (int(day_dt.timestamp()), day_dt.strftime("%Y-%m-%d"))
                seen_urls.add(art_url)
                candidates.append({
                    "title": title,
                    "url": art_url,
                    "pub_ts": pub_ts,
                    "pub_at": pub_at,
                    "default_cat": default_cat,
                    "default_label": default_label,
                })

        # 补充 baidu_news.xml 中当日最新尚未上首页的报道（最多并发 10 条轻量抓取标题）
        extra_xml = [(u, pts, pat) for u, pts, pat in xml_entries if u not in seen_urls][:10]
        if extra_xml:
            sem = asyncio.Semaphore(6)

            async def fetch_xml_title(entry_url: str, pts: int, pat: str) -> Optional[Dict[str, Any]]:
                async with sem:
                    try:
                        r = await client.get(entry_url, headers=self.headers, timeout=4.5, follow_redirects=True)
                        if r.status_code != 200:
                            return None
                        txt = r.content.decode("utf-8", errors="replace")[:250_000]
                        sp = BeautifulSoup(txt, "html.parser")
                        og = sp.find("meta", property="og:title")
                        h1 = sp.find("h1")
                        t = (og.get("content", "") if og else "") or (h1.get_text(" ", strip=True) if h1 else "") or (sp.title.get_text(" ", strip=True) if sp.title else "")
                        t = re.sub(r"\s*[-—|_：:]\s*光明网$", "", re.sub(r"\s+", " ", t).strip()).strip()
                        if len(t) < 6:
                            return None
                        return {
                            "title": t,
                            "url": entry_url,
                            "pub_ts": pts,
                            "pub_at": pat,
                            "default_cat": "news_political",
                            "default_label": "光明要闻",
                        }
                    except Exception:
                        return None

            extra_res = await asyncio.gather(*(fetch_xml_title(u, pts, pat) for u, pts, pat in extra_xml), return_exceptions=True)
            for res in extra_res:
                if isinstance(res, dict) and res["url"] not in seen_urls:
                    seen_urls.add(res["url"])
                    candidates.append(res)

        candidates.sort(key=lambda x: x["pub_ts"], reverse=True)
        items: List[HotspotItem] = []
        for rank, c in enumerate(candidates[:40], 1):
            title = c["title"]
            art_url = c["url"]
            host = (urlparse(art_url).hostname or "").lower()
            is_tech = (
                host.startswith(("tech.", "kepu.", "it.", "digital."))
                or c["default_cat"] == "news_tech"
                or bool(HARDTECH_KEYWORDS_RE.search(title))
            )
            cat_code = "news_tech" if is_tech else c["default_cat"]
            cat_label = "硬核科技" if is_tech else c["default_label"]
            aid = hashlib.md5(art_url.encode("utf-8")).hexdigest()[:12]
            items.append(HotspotItem(
                id=f"gmw_{aid}",
                title=title,
                source="光明网",
                platform="gmw",
                platform_name="光明网",
                platform_icon="🔆",
                rank=rank,
                category=cat_code,
                category_label=cat_label,
                hot_value="权威精选",
                comments_count=0,
                read_count_est="",
                abstract="",
                article_url=art_url,
                is_official=True,
                official_reason="匹配官方权威站点域名 (gmw.cn)",
                badge_type="official",
                content_type="article",
                is_video=False,
                created_at=now_dt.strftime("%Y-%m-%d %H:%M"),
                published_at=c["pub_at"],
                published_ts=c["pub_ts"],
            ))
        return items

    async def fetch_tophub_platforms(self, client: httpx.AsyncClient) -> List[HotspotItem]:
        """抓取 TopHub (今日热榜) 聚合的各大平台全网热榜 (微博、知乎、微信、百度、36氪、虎嗅网等)"""
        items = []
        try:
            resp = await client.get("https://tophub.today/", headers=self.headers, timeout=10)
            if resp.status_code == 200:
                soup = BeautifulSoup(resp.text, "html.parser")
                cards = soup.find_all("div", class_="cc-cd")
                seen_platforms = set()
                for c in cards:
                    lb = c.find("div", class_="cc-cd-lb")
                    raw_pname = lb.get_text(strip=True) if lb else ""
                    if raw_pname in TOPHUB_PLATFORMS and raw_pname not in seen_platforms:
                        seen_platforms.add(raw_pname)
                        p_meta = TOPHUB_PLATFORMS[raw_pname]
                        p_id = p_meta["id"]
                        p_name = p_meta["name"]
                        p_icon = p_meta["icon"]
                        p_cat = p_meta["cat"]
                        p_label = p_meta["label"]

                        card_links = [
                            a for a in c.find_all("a")
                            if a.get("href") and not a.get("href", "").startswith("/n/")
                        ]
                        card_heat_values = [
                            value.get_text(strip=True)
                            for a in card_links
                            if (value := a.find("span", class_="e")) and value.get_text(strip=True)
                        ]
                        repeated_heat_placeholders = set()
                        if p_id == "weixin":
                            # TopHub may repeat a capped placeholder heat across many accounts.
                            for value in set(card_heat_values):
                                if card_heat_values.count(value) >= 3:
                                    repeated_heat_placeholders.add(value)

                        rank_counter = 1
                        for a in card_links:
                            href = a.get("href", "")
                            if href.startswith("/n/") or not href:
                                continue

                            s_el = a.find("span", class_="s")
                            t_el = a.find("span", class_="t")
                            e_el = a.find("span", class_="e")

                            rank_val = rank_counter
                            if s_el and s_el.get_text(strip=True).isdigit():
                                rank_val = int(s_el.get_text(strip=True))

                            title = t_el.get_text(strip=True) if t_el else a.get_text(strip=True)
                            title = re.sub(r"^\d+\s*", "", title).strip()
                            heat = e_el.get_text(strip=True) if e_el else ""
                            if heat in repeated_heat_placeholders:
                                heat = ""
                            if not title or len(title) < 2:
                                continue

                            is_official, src_name, reason = self.scraper.detect_official_source(title, "", url=href)

                            is_video_platform = p_id in ["bilibili", "douyin"]
                            items.append(HotspotItem(
                                id=f"tophub_{p_id}_{rank_val}_{abs(hash(title))%100000}",
                                title=title,
                                source=src_name if is_official else p_name,
                                platform=p_id,
                                platform_name=p_name,
                                platform_icon=p_icon,
                                rank=rank_val,
                                category="news_political" if is_official else p_cat,
                                category_label="权威时政" if is_official else p_label,
                                hot_value=heat,
                                comments_count=0,
                                read_count_est="",
                                abstract="",
                                article_url=href,
                                is_official=is_official,
                                official_reason=reason,
                                badge_type="official" if is_official else ("viral" if rank_val <= 3 else "hot"),
                                content_type="video" if is_video_platform else ("topic" if (p_id in TOPIC_ONLY_PLATFORMS or TOPIC_ONLY_URL_RE.search(href)) else "article"),
                                is_video=is_video_platform,
                                created_at=datetime.datetime.now().strftime("%Y-%m-%d %H:%M")
                            ))
                            rank_counter += 1
        except Exception as e:
            print(f"Fetch TopHub error: {e}")
        return items
        return items

    @staticmethod
    def is_topic_item(item: HotspotItem) -> bool:
        """Identify hot-search / video topic stubs vs genuine readable long articles."""
        if not item:
            return False
        if item.is_video or item.content_type in {"topic", "video"}:
            return True
        if item.platform in TOPIC_ONLY_PLATFORMS:
            return True
        return bool(TOPIC_ONLY_URL_RE.search(item.article_url or ""))

    def _build_platform_options(
        self,
        items: List[HotspotItem],
        only_articles: bool = True,
        kind: str = ""
    ) -> List[PlatformOption]:
        p_counts = {}
        for it in items:
            if not kind and only_articles and it.is_video:
                continue
            p_counts[it.platform] = p_counts.get(it.platform, 0) + 1

        total_cnt = sum(p_counts.values())
        normalized_kind = (kind or "").strip().lower()
        all_label = (
            "全网文章" if normalized_kind == "articles"
            else ("全网话题" if normalized_kind == "topics"
                  else ("全网图文" if only_articles else "全网综合"))
        )
        all_icon = "🔥" if normalized_kind == "topics" else ("📄" if (normalized_kind == "articles" or only_articles) else "🌐")
        opts = [
            PlatformOption(id="all", name=all_label, icon=all_icon, count=total_cnt),
            PlatformOption(id="gmw", name="光明网", icon="🔆", count=p_counts.get("gmw", 0)),
            PlatformOption(id="toutiao", name="今日头条", icon="🔴", count=p_counts.get("toutiao", 0)),
            PlatformOption(id="weixin", name="微信公众号", icon="🟢", count=p_counts.get("weixin", 0)),
            PlatformOption(id="zhihu", name="知乎", icon="🔵", count=p_counts.get("zhihu", 0)),
            PlatformOption(id="36kr", name="36氪", icon="⚡", count=p_counts.get("36kr", 0)),
            PlatformOption(id="ithome", name="IT之家", icon="🖥️", count=p_counts.get("ithome", 0)),
            PlatformOption(id="huxiu", name="虎嗅网", icon="🐯", count=p_counts.get("huxiu", 0)),
            PlatformOption(id="wallstreetcn-hot", name="华尔街见闻", icon="📈", count=p_counts.get("wallstreetcn-hot", 0)),
            PlatformOption(id="qqnews", name="腾讯新闻", icon="🐧", count=p_counts.get("qqnews", 0)),
            PlatformOption(id="baidu", name="百度", icon="🔍", count=p_counts.get("baidu", 0)),
            PlatformOption(id="weibo", name="微博", icon="🟡", count=p_counts.get("weibo", 0)),
            PlatformOption(id="tieba", name="贴吧", icon="🟤", count=p_counts.get("tieba", 0)),
            PlatformOption(id="bilibili", name="B站", icon="📺", count=p_counts.get("bilibili", 0)),
            PlatformOption(id="douyin", name="抖音", icon="🎵", count=p_counts.get("douyin", 0)),
        ]
        return [o for o in opts if o.id == "all" or o.count > 0]

    async def refresh_all_hotspots(self) -> HotspotListResponse:
        """并发刷新 TopHub、NewsNow、光明网与头条原生文章/热榜。"""
        async with httpx.AsyncClient(timeout=14) as client:
            tt_art_task = self.fetch_toutiao_articles(client)
            board_task = self.fetch_hot_board(client)
            newsnow_task = self.fetch_newsnow(client)
            tophub_task = self.fetch_tophub_platforms(client)
            gmw_task = self.fetch_gmw_articles(client)
            results = await asyncio.gather(tt_art_task, board_task, newsnow_task, tophub_task, gmw_task, return_exceptions=True)

        all_items = []
        seen_titles = set()

        for res in results:
            if isinstance(res, list):
                for item in res:
                    if "/trending/" in (item.article_url or ""):
                        item.is_video = True
                        item.content_type = "video"
                    key = item.title.replace(" ", "").replace("，", "").replace("！", "")[:15]
                    if key and key not in seen_titles:
                        seen_titles.add(key)
                        all_items.append(item)

        platforms = self._build_platform_options(all_items, only_articles=True)
        categories = ["全部", "🏛️ 权威时政", "💬 爆款热议", "🚀 科技财经", "🎭 娱乐生活"]

        response_data = {
            "success": True,
            "total": len(all_items),
            "updated_at": datetime.datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
            # Version 8 adds direct 光明网 (gmw) authoritative & hard-tech feed.
            "cache_version": 8,
            "only_articles": True,
            "platforms": [p.model_dump() for p in platforms],
            "categories": categories,
            "items": [i.model_dump() for i in all_items]
        }

        with open(HOTSPOTS_CACHE_FILE, "w", encoding="utf-8") as f:
            json.dump(response_data, f, ensure_ascii=False, indent=2)

        return HotspotListResponse(
            success=True,
            total=len(all_items),
            updated_at=response_data["updated_at"],
            only_articles=True,
            platforms=platforms,
            categories=categories,
            items=all_items
        )

    async def get_hotspots(
        self,
        platform: str = "all",
        filter_type: str = "all",
        kw: str = "",
        only_articles: bool = True,
        kind: str = ""
    ) -> HotspotListResponse:
        """获取热点列表，支持 articles(可抓取图文) / topics(热搜话题) 分离及旧版 only_articles 参数"""
        items = []
        updated_at_str = ""
        categories = ["全部", "🏛️ 权威时政", "💬 爆款热议", "🚀 科技财经", "🎭 娱乐生活"]

        if HOTSPOTS_CACHE_FILE.exists():
            try:
                with open(HOTSPOTS_CACHE_FILE, "r", encoding="utf-8") as f:
                    data = json.load(f)
                    updated_at_str = data.get("updated_at", "")
                    if updated_at_str:
                        updated_time = datetime.datetime.strptime(updated_at_str, "%Y-%m-%d %H:%M:%S")
                        if data.get("cache_version") == 8 and (datetime.datetime.now() - updated_time).total_seconds() < 900:
                            items = [HotspotItem(**item) for item in data.get("items", [])]
            except Exception as e:
                print(f"Read cache error: {e}")

        if not items:
            res = await self.refresh_all_hotspots()
            items = res.items
            updated_at_str = res.updated_at

        # 统一规范缓存项类型，确保热搜聚合页准确标记为 topic
        for item in items:
            if not item.is_video and self.is_topic_item(item) and item.content_type == "article":
                item.content_type = "topic"

        normalized_kind = (kind or "").strip().lower()
        if normalized_kind == "articles":
            items = [i for i in items if not self.is_topic_item(i)]
        elif normalized_kind == "topics":
            items = [i for i in items if self.is_topic_item(i)]
        elif only_articles:
            # 兼容旧参数：只过滤视频类
            items = [i for i in items if not i.is_video]

        # 动态根据当前模式重构可用平台选项
        platforms = self._build_platform_options(items, only_articles=only_articles, kind=normalized_kind)

        # 平台筛选
        if platform and platform != "all":
            items = [i for i in items if i.platform == platform]

        # 分类筛选
        if filter_type == "official":
            items = [i for i in items if i.is_official]
        elif filter_type == "viral":
            items = [i for i in items if (not i.is_official and (i.rank <= 10 or i.badge_type == "viral"))]
        elif filter_type == "hard_tech":
            items = [
                i for i in items
                if i.category == "news_tech"
                or i.platform in ("ithome", "36kr", "huxiu")
                or bool(HARDTECH_KEYWORDS_RE.search(f"{i.title} {i.abstract}"))
            ]
        elif filter_type == "tech_finance":
            items = [i for i in items if i.category in ["news_tech", "news_finance", "technology", "finance"] or i.platform in ["36kr", "ithome", "huxiu", "wallstreetcn-hot"]]
        elif filter_type == "entertainment_life":
            items = [i for i in items if i.category in ["news_entertainment", "entertainment", "health", "culture", "life"] or i.platform in ["bilibili", "douyin"]]

        # 关键字筛选
        if kw:
            q = kw.strip().lower()
            items = [i for i in items if q in i.title.lower() or q in i.source.lower() or q in i.platform_name.lower()]

        return HotspotListResponse(
            success=True,
            total=len(items),
            updated_at=updated_at_str,
            only_articles=only_articles,
            platforms=platforms,
            categories=categories,
            items=items
        )

    async def trigger_daily_push(self, is_manual: bool = False) -> Dict[str, Any]:
        """触发每日全网热点推送与选题早报（严格只推长图文文章，杜绝视频）"""
        res = await self.refresh_all_hotspots()
        cfg = self.load_config()

        # 严格过滤视频与视频话题，只推 100% 纯图文长文章
        articles_only = [i for i in res.items if not i.is_video]

        top_official = [i for i in articles_only if i.is_official][:4]
        top_viral = [i for i in articles_only if not i.is_official][:8]

        now_str = datetime.datetime.now().strftime("%Y-%m-%d %H:%M")
        today_date = datetime.datetime.now().strftime("%Y-%m-%d")

        brief_lines = [f"📢 【全网图文爆款与长文章早报 · {now_str}】\n（已开启严格文章模式，已过滤所有视频与视频事件）\n"]
        if top_official:
            brief_lines.append("🏛️ 【权威时政与官方通稿精选】")
            for idx, item in enumerate(top_official, 1):
                brief_lines.append(f"{idx}. [{item.platform_name}] {item.title} ({item.source} · {item.hot_value})")

        if top_viral:
            brief_lines.append("\n🔥 【全网高互动·深度图文精选】")
            for idx, item in enumerate(top_viral, 1):
                brief_lines.append(f"{idx}. [{item.platform_name}] {item.title} ({item.hot_value})")

        brief_text = "\n".join(brief_lines)

        push_item = {
            "success": True,
            "id": f"push_{datetime.datetime.now().strftime('%Y%m%d_%H%M%S')}",
            "pushed_at": now_str,
            "title": f"全网多平台爆款早报 ({now_str})",
            "item_count": len(top_official) + len(top_viral),
            "official_count": len(top_official),
            "viral_count": len(top_viral),
            "brief": brief_text,
            "summary": brief_text,
            "official_items": [i.model_dump() for i in top_official],
            "viral_items": [i.model_dump() for i in top_viral]
        }

        webhook_ok, webhook_message = await self._send_webhook(cfg, brief_text)
        push_item["webhook_status"] = "disabled" if not cfg.auto_push_webhook else ("sent" if webhook_ok else "failed")
        if cfg.auto_push_webhook:
            if webhook_ok:
                push_item["webhook_message"] = webhook_message
            else:
                push_item["webhook_error"] = webhook_message

        # 保存推送历史
        push_logs = []
        if PUSH_LOGS_FILE.exists():
            try:
                with open(PUSH_LOGS_FILE, "r", encoding="utf-8") as f:
                    push_logs = json.load(f)
            except Exception:
                pass
        push_logs.insert(0, push_item)
        push_logs = push_logs[:30]
        with open(PUSH_LOGS_FILE, "w", encoding="utf-8") as f:
            json.dump(push_logs, f, ensure_ascii=False, indent=2)

        if not is_manual:
            cfg.last_push_date = today_date
            self.save_config(cfg)

        return push_item

    def get_push_logs(self) -> List[Dict[str, Any]]:
        if PUSH_LOGS_FILE.exists():
            try:
                with open(PUSH_LOGS_FILE, "r", encoding="utf-8") as f:
                    return json.load(f)
            except Exception:
                pass
        return []

    @staticmethod
    def find_cached_item_by_url(url: str) -> Optional[Dict[str, Any]]:
        """Look up a cached hotspot entry by URL so blocked sites (e.g. Zhihu) can reuse rich abstracts."""
        target = (url or "").strip()
        if not target or not HOTSPOTS_CACHE_FILE.exists():
            return None
        try:
            with open(HOTSPOTS_CACHE_FILE, "r", encoding="utf-8") as f:
                for it in (json.load(f).get("items") or []):
                    if (it.get("article_url") or "").strip() == target:
                        return it
        except Exception:
            pass
        return None

    @staticmethod
    def _topic_relevance(query_terms: set[str], candidate_text: str, key_terms_fn: Any) -> int:
        if not query_terms or not candidate_text:
            return 0
        cand_terms = key_terms_fn(candidate_text)
        return len(query_terms & cand_terms)

    async def resolve_topic_context(
        self,
        title: str,
        *,
        platform_name: str = "",
        rank: int = 0,
        hot_value: str = "",
        abstract: str = "",
    ) -> TopicResolveResponse:
        """Gather real official-pool and live news reports as a factual brief for a hot-search topic."""
        from .official_watch import STATE_PATH as WATCH_STATE_PATH, _allowed_url, _key_terms, _normalize_title

        clean_title = re.sub(r"\s+", " ", (title or "").strip().strip("#")).strip()
        if len(clean_title) < 2:
            return TopicResolveResponse(success=False, title=clean_title, content="", error="话题标题不能为空")

        query_terms = _key_terms(clean_title)
        norm_query = _normalize_title(clean_title)
        evidence_sources: List[Dict[str, str]] = []
        seen_titles: set[str] = set()
        candidate_official_urls: List[Dict[str, str]] = []
        collected_images: List[str] = []

        # 1. Check local recent official articles cache for instant authoritative reports.
        if WATCH_STATE_PATH.exists():
            try:
                with open(WATCH_STATE_PATH, "r", encoding="utf-8") as f:
                    pool = json.load(f).get("recent_official_articles", [])
                scored_pool = []
                for art in pool:
                    art_title = str(art.get("title") or "").strip()
                    overlap = self._topic_relevance(query_terms, art_title, _key_terms)
                    if overlap >= 2 or (len(norm_query) >= 4 and norm_query in _normalize_title(art_title)):
                        scored_pool.append((overlap, art))
                scored_pool.sort(key=lambda pair: pair[0], reverse=True)
                for _, art in scored_pool[:2]:
                    art_url = str(art.get("url") or "").strip()
                    if art_url and _allowed_url(art_url):
                        candidate_official_urls.append({
                            "url": art_url,
                            "title": art.get("title", ""),
                            "source": art.get("source_name", "权威媒体"),
                            "published_at": art.get("published_at", ""),
                        })
            except Exception:
                pass

        # 2. Query Toutiao Information Search SSR JSON for live factual reporting snippets & official coverage.
        news_snippets: List[Dict[str, Any]] = []
        try:
            async with httpx.AsyncClient(timeout=8.0, follow_redirects=True, headers=self.headers) as client:
                resp = await client.get(
                    f"https://so.toutiao.com/search?keyword={quote(clean_title)}&pd=information&dvpf=pc"
                )
                if resp.status_code == 200:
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
                        src_name = str(d.get("source") or emp.get("source") or "").strip()
                        art_url = str(d.get("article_url") or d.get("share_url") or "").strip()
                        if not (art_title and art_abs and len(art_abs) >= 24):
                            continue
                        rel = self._topic_relevance(query_terms, f"{art_title} {art_abs}", _key_terms)
                        if rel < 1:
                            continue
                        norm_t = _normalize_title(art_title)[:18]
                        if norm_t in seen_titles:
                            continue
                        seen_titles.add(norm_t)
                        is_off, det_src, _ = self.scraper.detect_official_source(art_title, art_abs, url=art_url, author=src_name)
                        if is_off and art_url and _allowed_url(art_url) and len(candidate_official_urls) < 3:
                            candidate_official_urls.append({
                                "url": art_url,
                                "title": art_title,
                                "source": det_src or src_name or "官方媒体",
                                "published_at": "",
                            })
                        # Prioritize official/credible media outlets above random self-media snippets.
                        weight = rel + (10 if is_off else (4 if src_name in {"人民日报", "新华社", "央视新闻", "光明网", "澎湃新闻", "观察者网", "经济日报", "中国新闻网", "新浪财经"} else 0))
                        news_snippets.append({
                            "weight": weight,
                            "is_official": is_off,
                            "source": (det_src if is_off else src_name) or "公开报道",
                            "title": art_title,
                            "abstract": art_abs,
                            "url": art_url,
                        })
        except Exception as e:
            print(f"[TopicResolve] search failed for {clean_title}: {e}")

        news_snippets.sort(key=lambda item: item["weight"], reverse=True)

        # 3. Fetch up to 1 full allowlisted official article directly first (avoid overseas Jina latency) for deep facts + images.
        official_full_excerpt = ""
        official_hits = 0
        if candidate_official_urls:
            import trafilatura
            from urllib.parse import urljoin
            async with httpx.AsyncClient(timeout=5.0, follow_redirects=True, headers=self.headers) as art_client:
                for cand in candidate_official_urls[:2]:
                    art_url = cand["url"]
                    if not _allowed_url(art_url):
                        continue
                    try:
                        page_resp = await art_client.get(art_url)
                        if page_resp.status_code == 200 and _allowed_url(str(page_resp.url)):
                            soup_art = BeautifulSoup(page_resp.text[:800_000], "html.parser")
                            extracted = trafilatura.extract(str(soup_art), include_images=False, include_links=False) or ""
                            if len(extracted.strip()) >= 120:
                                h1_el = soup_art.find("h1")
                                art_t = (h1_el.get_text(" ", strip=True) if h1_el else "") or cand["title"]
                                imgs_found: List[str] = []
                                for im in soup_art.select("article img, .content img, .text img, #Content img, .rm_txt_con img, .cnt_bd img, main img"):
                                    src_raw = (im.get("data-src") or im.get("src") or "").strip()
                                    if src_raw.startswith(("http://", "https://", "//", "/")):
                                        abs_img = "https:" + src_raw if src_raw.startswith("//") else urljoin(str(page_resp.url), src_raw)
                                        low_img = abs_img.lower()
                                        if any(marker in low_img for marker in ("logo", "templet", "icon", "avatar", "qrcode", "share.png")):
                                            continue
                                        if abs_img.startswith(("https://", "http://")) and abs_img not in imgs_found:
                                            imgs_found.append(abs_img)
                                official_hits += 1
                                official_full_excerpt = extracted.strip()[:2400]
                                collected_images.extend(imgs_found[:4])
                                evidence_sources.append({
                                    "title": art_t,
                                    "source": cand["source"],
                                    "url": str(page_resp.url),
                                    "type": "official_article",
                                })
                                break
                    except Exception:
                        continue

        # 4. Assemble clean, factual commentary source brief (strictly grounded, zero fluff).
        lines = [f"【热议话题】：{clean_title}"]
        meta_parts = []
        if platform_name:
            meta_parts.append(platform_name)
        if rank:
            meta_parts.append(f"第 {rank} 名")
        if hot_value:
            meta_parts.append(f"热度 {hot_value}")
        if meta_parts:
            lines.append(f"【榜单位置】：{' · '.join(meta_parts)}")
        if abstract and abstract.strip() and abstract.strip() not in clean_title:
            lines.append(f"【热榜梗概】：{abstract.strip()}")

        if official_full_excerpt and evidence_sources:
            top_off = evidence_sources[0]
            lines.append(f"\n【权威媒体底稿 · {top_off['source']}】：《{top_off['title']}》")
            lines.append(official_full_excerpt)

        selected_snips = news_snippets[:4]
        if selected_snips:
            lines.append("\n【全网最新报道要点汇总】：")
            for idx, sn in enumerate(selected_snips, 1):
                lines.append(f"{idx}. 【{sn['source']}】{sn['title']}：{sn['abstract']}")
                if not any(es.get("title") == sn["title"] for es in evidence_sources):
                    evidence_sources.append({
                        "title": sn["title"],
                        "source": sn["source"],
                        "url": sn["url"],
                        "type": "official_snippet" if sn["is_official"] else "news_snippet",
                    })

        brief_content = "\n".join(lines).strip()
        prose_chars = len(official_full_excerpt) + sum(len(s["abstract"]) for s in selected_snips)
        has_rich_facts = official_hits > 0 or len(selected_snips) >= 2 or prose_chars >= 180

        return TopicResolveResponse(
            success=True,
            title=clean_title,
            content=brief_content,
            images=collected_images[:6],
            evidence_sources=evidence_sources[:5],
            official_hits=official_hits + sum(1 for s in selected_snips if s["is_official"]),
            news_hits=len(selected_snips),
            has_rich_facts=has_rich_facts,
        )
