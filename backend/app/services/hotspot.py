import os
import re
import json
import asyncio
import datetime
from pathlib import Path
from typing import List, Dict, Any, Optional
from urllib.parse import urlparse
import httpx
from bs4 import BeautifulSoup

from ..schemas import HotspotItem, HotspotListResponse, HotspotConfig, PushLogItem, PlatformOption
from ..config import STORAGE_DIR
from .scraper import ArticleScraper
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
    "bilibili": ("哔哩哔哩", "📺", "news_entertainment", "年轻人文化"),
    "douyin": ("抖音", "🎵", "news_entertainment", "短视频热点"),
    "tieba": ("百度贴吧", "🟤", "news_discussion", "社区热议"),
}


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
                        content_type="video" if is_video else "article",
                        is_video=is_video,
                        created_at=datetime.datetime.now().strftime("%Y-%m-%d %H:%M"),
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

    async def fetch_toutiao_articles(self, client: httpx.AsyncClient) -> List[HotspotItem]:
        """抓取今日头条各频道优质高互动长图文文章 (100% 真实图文长文，非视频)"""
        items = []
        categories = [
            ("news_hot", "社会热点"),
            ("news_tech", "科技前沿"),
            ("news_finance", "财经商业"),
            ("news_society", "民生热点"),
            ("news_entertainment", "娱乐生活")
        ]
        seen_ids = set()
        global_rank = 1
        for cat_code, cat_label in categories:
            try:
                url = f"https://www.toutiao.com/api/pc/feed/?category={cat_code}&utm_source=toutiao"
                resp = await client.get(url, headers=self.headers, timeout=8)
                if resp.status_code == 200:
                    data = resp.json().get("data", [])
                    for d in data:
                        genre = d.get("article_genre")
                        item_id = d.get("item_id")
                        title = d.get("title", "").strip()
                        # 严格限制：只保留 article_genre == "article" 的长图文文章，剔除 video, weitoutiao
                        if genre != "article" or not item_id or not title:
                            continue
                        if item_id in seen_ids:
                            continue
                        seen_ids.add(item_id)

                        source_name = d.get("source", "今日头条")
                        comments_cnt = d.get("comments_count", 0)
                        image_url = d.get("image_url") or (d.get("image_list", [{}])[0].get("url") if d.get("image_list") else None)
                        article_url = f"https://www.toutiao.com/article/{item_id}/"
                        raw_abstract = (d.get("abstract") or "").strip()

                        is_official, official_name, reason = self.scraper.detect_official_source(
                            title=title,
                            content=raw_abstract,
                            url=article_url
                        )

                        hot_val = f"{comments_cnt}评" if comments_cnt > 0 else ""
                        badge_type = "official" if is_official else ("viral" if comments_cnt >= 20 else "hot")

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
                            read_count_est="",
                            abstract=raw_abstract,
                            article_url=article_url,
                            cover_image=image_url,
                            is_official=is_official,
                            official_reason=reason,
                            badge_type=badge_type,
                            content_type="article",
                            is_video=False,
                            created_at=datetime.datetime.now().strftime("%Y-%m-%d %H:%M")
                        ))
                        global_rank += 1
            except Exception as e:
                print(f"Fetch Toutiao articles [{cat_code}] error: {e}")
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
                                content_type="video" if is_video_platform else "article",
                                is_video=is_video_platform,
                                created_at=datetime.datetime.now().strftime("%Y-%m-%d %H:%M")
                            ))
                            rank_counter += 1
        except Exception as e:
            print(f"Fetch TopHub error: {e}")
        return items
        return items

    def _build_platform_options(self, items: List[HotspotItem], only_articles: bool = True) -> List[PlatformOption]:
        p_counts = {}
        for it in items:
            if only_articles and it.is_video:
                continue
            p_counts[it.platform] = p_counts.get(it.platform, 0) + 1

        total_cnt = sum(p_counts.values())
        opts = [
            PlatformOption(id="all", name="全网图文" if only_articles else "全网综合", icon="📄" if only_articles else "🌐", count=total_cnt),
            PlatformOption(id="toutiao", name="今日头条", icon="🔴", count=p_counts.get("toutiao", 0)),
            PlatformOption(id="weixin", name="微信公众号", icon="🟢", count=p_counts.get("weixin", 0)),
            PlatformOption(id="zhihu", name="知乎", icon="🔵", count=p_counts.get("zhihu", 0)),
            PlatformOption(id="36kr", name="36氪", icon="⚡", count=p_counts.get("36kr", 0)),
            PlatformOption(id="huxiu", name="虎嗅网", icon="🐯", count=p_counts.get("huxiu", 0)),
            PlatformOption(id="qqnews", name="腾讯新闻", icon="🐧", count=p_counts.get("qqnews", 0)),
            PlatformOption(id="baidu", name="百度", icon="🔍", count=p_counts.get("baidu", 0)),
            PlatformOption(id="weibo", name="微博", icon="🟡", count=p_counts.get("weibo", 0)),
            PlatformOption(id="tieba", name="贴吧", icon="🟤", count=p_counts.get("tieba", 0)),
            PlatformOption(id="bilibili", name="B站", icon="📺", count=p_counts.get("bilibili", 0)),
            PlatformOption(id="douyin", name="抖音", icon="🎵", count=p_counts.get("douyin", 0)),
        ]
        return [o for o in opts if o.id == "all" or o.count > 0]

    async def refresh_all_hotspots(self) -> HotspotListResponse:
        """并发刷新 TopHub、NewsNow 与头条原生文章/热榜。"""
        async with httpx.AsyncClient(timeout=14) as client:
            tt_art_task = self.fetch_toutiao_articles(client)
            board_task = self.fetch_hot_board(client)
            newsnow_task = self.fetch_newsnow(client)
            tophub_task = self.fetch_tophub_platforms(client)
            results = await asyncio.gather(newsnow_task, tt_art_task, board_task, tophub_task, return_exceptions=True)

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
            # Version 4 invalidates cached Toutiao trending items that were mislabeled as articles.
            "cache_version": 4,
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
        only_articles: bool = True
    ) -> HotspotListResponse:
        """获取热点列表，支持严格仅图文长文章筛选（默认过滤所有视频与视频事件）"""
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
                        if data.get("cache_version") == 4 and (datetime.datetime.now() - updated_time).total_seconds() < 900:
                            items = [HotspotItem(**item) for item in data.get("items", [])]
            except Exception as e:
                print(f"Read cache error: {e}")

        if not items:
            res = await self.refresh_all_hotspots()
            items = res.items
            updated_at_str = res.updated_at

        # 核心：根据 only_articles 过滤视频（只保留纯图文长文章）
        if only_articles:
            items = [i for i in items if not i.is_video]

        # 动态根据当前模式重构可用平台选项
        platforms = self._build_platform_options(items, only_articles=only_articles)

        # 平台筛选
        if platform and platform != "all":
            items = [i for i in items if i.platform == platform]

        # 分类筛选
        if filter_type == "official":
            items = [i for i in items if i.is_official]
        elif filter_type == "viral":
            items = [i for i in items if (not i.is_official and (i.rank <= 10 or i.badge_type == "viral"))]
        elif filter_type == "tech_finance":
            items = [i for i in items if i.category in ["news_tech", "news_finance", "technology", "finance"] or i.platform in ["36kr", "huxiu"]]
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
