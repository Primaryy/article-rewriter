import json
import httpx
import hashlib
import asyncio
import urllib.parse
from bs4 import BeautifulSoup
from typing import List, Tuple, Dict, Any, Callable, Optional
from .llm_client import LLMClient
from ..schemas import GeneratedImage
from ..config import IMAGES_DIR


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
            return "high-end editorial photojournalism, authentic scene, natural lighting, 8k resolution, cinematic atmosphere, shot on 35mm lens, sharp focus, no AI artifacts, realistic photography."
        elif style == "real":
            return "photorealistic documentary style, vivid details, dramatic lighting, sharp focus, professional color grading, ultra-detailed."
        else:
            return "high quality modern digital illustration, stylish graphic design, artistic aesthetic, harmonious colors, clean lines."

    @staticmethod
    def _has_matching_subject(search_keyword: str, result_title: str) -> bool:
        terms = [term.strip().lower() for term in search_keyword.split() if term.strip()]
        title = result_title.strip().lower()
        if not terms or not title or title == search_keyword.strip().lower():
            return False
        meaningful_terms = [term for term in terms if term not in {"现场", "图片", "照片", "新闻", "最新"}]
        required = min(3, len(meaningful_terms))
        return required > 0 and sum(term in title for term in meaningful_terms) >= required

    async def search_web_images(self, keyword: str, count: int = 6) -> List[Tuple[str, str]]:
        """
        从全网检索真实新闻实拍图（百度图片 API + 必应图片多通道检索）。
        返回 [(image_url, title_or_desc), ...]
        """
        results: List[Tuple[str, str]] = []
        clean_kw = keyword.strip()
        if not clean_kw:
            return results

        # 通道 1: 百度图片检索 (针对国内资讯、中文新闻实体最准确)
        try:
            b_url = (
                f"https://image.baidu.com/search/acjson?tn=resultjson_com&logid=123&ipn=rj&ct=201326592"
                f"&is=&fp=result&fr=&word={urllib.parse.quote(clean_kw)}&queryWord={urllib.parse.quote(clean_kw)}"
                f"&cl=2&lm=-1&ie=utf-8&oe=utf-8&pn=30&rn={max(10, count * 2)}"
            )
            b_headers = dict(self.browser_headers)
            b_headers["Accept"] = "application/json, text/plain, */*"
            b_headers["Referer"] = "https://image.baidu.com/"
            async with httpx.AsyncClient(headers=b_headers, timeout=8.0, follow_redirects=True) as client:
                resp = await client.get(b_url)
                if resp.status_code == 200:
                    data = resp.json()
                    items = data.get("data", [])
                    for item in items:
                        img_url = item.get("middleURL") or item.get("thumbURL")
                        title = item.get("fromPageTitleEnc", "").replace("<strong>", "").replace("</strong>", "").strip()
                        if img_url and img_url.startswith("http"):
                            results.append((img_url, title or clean_kw))
                            if len(results) >= count:
                                break
        except Exception as e:
            print(f"[WebImage] Baidu search error for [{clean_kw}]: {e}")

        # 通道 2: 必应图片补充 (针对国际人物、科技硬件、海外突发事件)
        if len(results) < count:
            try:
                bing_url = f"https://www.bing.com/images/search?q={urllib.parse.quote(clean_kw)}&form=HDRSC2&first=1"
                async with httpx.AsyncClient(headers=self.browser_headers, timeout=8.0, follow_redirects=True) as client:
                    resp = await client.get(bing_url)
                    if resp.status_code == 200:
                        soup = BeautifulSoup(resp.text, "html.parser")
                        for node in soup.select("a.iusc"):
                            try:
                                metadata = json.loads(node.get("m", "{}"))
                            except (TypeError, json.JSONDecodeError):
                                continue
                            image_url = metadata.get("murl")
                            title = metadata.get("t", "").strip()
                            if image_url and title and image_url not in [r[0] for r in results]:
                                results.append((image_url, title))
                                if len(results) >= count:
                                    break
            except Exception as e:
                print(f"[WebImage] Bing search error for [{clean_kw}]: {e}")

        return results

    async def download_and_localize_image(self, img_url: str) -> Optional[str]:
        """
        防盗链安全下载外网真实图片并本地转存到 /storage/images/web_{md5}.jpg。
        校验图片真实魔数与文件尺寸（>= 5KB），确保杜绝空图与损坏图片。
        """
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

        if filepath.exists() and filepath.stat().st_size >= 5000:
            return f"/storage/images/{filename}"

        try:
            async with httpx.AsyncClient(headers=headers, timeout=10.0, follow_redirects=True) as client:
                resp = await client.get(img_url)
                if resp.status_code == 200 and len(resp.content) >= 5000:
                    content = resp.content
                    is_valid_image = (
                        content.startswith(b"\xff\xd8\xff") or  # JPEG
                        content.startswith(b"\x89PNG") or       # PNG
                        content.startswith(b"RIFF") or          # WebP
                        content.startswith(b"GIF8")             # GIF
                    )
                    if is_valid_image:
                        with open(filepath, "wb") as f:
                            f.write(content)
                        return f"/storage/images/{filename}"
        except Exception as e:
            print(f"[WebImage] Failed to download and cache {img_url}: {e}")
        return None

    async def generate_and_insert_images(
        self,
        content: str,
        image_mode: str = "3",
        image_style: str = "photo",
        fallback_images: List[str] = None,
        image_source_preference: str = "web_first",
        on_log: Optional[Callable] = None,
        article_title: str = ""
    ) -> Tuple[str, List[GeneratedImage], List[Dict[str, Any]]]:
        """
        根据文章脉络与用户偏好，执行多级分层配图流水线：
        1. 优先全网与原文找图 (web_first): 优先检索全网真实新闻实拍图或原文缓存，不足时由 AI 生图无缝补齐；
        2. 仅全网与原文真实图片 (web_only): 100% 真实实拍，零消耗 AI 生图 Token；
        3. 纯 AI 深度原创生图 (ai_only): 全部由中转站生图模型生成。
        """
        logs = []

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

        num_images = 3
        if image_mode == "1":
            num_images = 1
        elif image_mode == "inline":
            num_images = max(2, min(3, len(paragraphs) // 3))
        else:
            num_images = 3

        pref_label = {
            "web_first": "优先全网/原文找图（不足AI补齐）[推荐]",
            "web_only": "仅全网/原文真实图片（0消耗Token）",
            "ai_only": "纯 AI 深度原创生图"
        }.get(image_source_preference, "优先全网/原文找图")

        log_step(
            stage="image",
            level="info",
            title="配图场景规划启动",
            message=f"正文共 {len(paragraphs)} 段，配图规格锁定为 {num_images} 张（偏好：【{pref_label}】，画风：{image_style}）。正在深度提炼真实主体锚点与检索词..."
        )
        if fallback_images:
            log_step(
                stage="image",
                level="info",
                title="跳过未关联段落的原文缓存图",
                message="原文图片没有段落级说明，无法确认与改写后的具体内容对应，因此不自动插入。"
            )

        # 让 LLM 紧密锚定文章真实实体与搜索关键词，严禁空洞套图（如白板开会/握手）
        plan_prompt = f"""你是一名顶级新闻画报摄影总监与今日头条视觉主编。
请仔细阅读以下文章，提炼文章讨论的【核心真实主体事物与实体场景】（例如：半导体芯片光刻机/晶圆洁净室、民航客机与机场停机坪、新能源汽车三电技术流水线、庄严大气的政务会议大厅、真实医院手术室精密仪器、城市早市烟火实景等）。

【严格红线（严禁牛头不搭马嘴，严禁假大空套图）】：
❌ 绝对禁止生成泛泛空洞的“几个人在会议室白板前讨论”、“办公室开会”、“握手”、“握笔假装签字”等与文章真实核心事物毫无关系的陈词滥调！
❌ 每一张配图必须死死咬住文章对应段落所写的【具体物理实体、核心器械、新闻现场、科技构件或典型社会风貌】！
❌ 为支持全网真实新闻图检索，请提炼精准的中文实体检索词（2-4个词，如“黄仁勋 英伟达芯片”、“美国航空 停飞 客机”、“进博会 现场”）。

【配图数量要求】：请严格规划 {num_images} 处真实具象配图（不多不少）。

【格式要求】：
1. paragraph_index：建议插入的段落序号（从 0 开始计数；首图放在第 1 段或第 2 段后）。
2. caption：简短中文图说，必须包含 source_anchor 原文短语，不可扩写成正文没有的事实。
3. search_keyword：适合全网检索新闻实拍照片的中文关键词（2-4个词），每个实体词都必须出现在对应原文段落中。
4. source_anchor：从对应段落逐字摘录至少 4 个连续汉字，程序会验证该原句确实出现在该段落中。

请严格输出 JSON 格式如下：
[
  {{
    "paragraph_index": 1,
    "source_anchor": "晶圆洁净室内的精密光刻设备",
    "caption": "▲ AI示意图：晶圆洁净室内的精密光刻设备",
    "search_keyword": "晶圆 光刻设备"
  }}
]

【文章标题】：{article_title}
【待分析文章段落】：
{json.dumps([{"paragraph_index": i, "text": p[:500]} for i, p in enumerate(paragraphs)], ensure_ascii=False)}
"""

        generated_list: List[GeneratedImage] = []
        image_plans = []
        try:
            messages = [
                {"role": "system", "content": "You are a professional art editor for high-circulation magazines. Output JSON only."},
                {"role": "user", "content": plan_prompt}
            ]
            res = await self.llm.chat_completion(messages, temperature=0.4)
            clean_res = res.strip()
            if clean_res.startswith("```json"):
                clean_res = clean_res[7:]
            elif clean_res.startswith("```"):
                clean_res = clean_res[3:]
            if clean_res.endswith("```"):
                clean_res = clean_res[:-3]
            raw_plans = json.loads(clean_res.strip())
            if not isinstance(raw_plans, list):
                raise ValueError("配图计划必须是 JSON 数组")
            image_plans = []
            seen_paragraphs = set()
            for plan in raw_plans:
                if not isinstance(plan, dict):
                    continue
                try:
                    paragraph_index = int(plan.get("paragraph_index"))
                except (TypeError, ValueError):
                    continue
                if not 0 <= paragraph_index < len(paragraphs):
                    continue
                if paragraph_index in seen_paragraphs:
                    continue
                anchor = plan.get("source_anchor", "")
                if not isinstance(anchor, str) or len(anchor.strip()) < 4 or anchor.strip() not in paragraphs[paragraph_index]:
                    continue
                if not all(isinstance(plan.get(key), str) and plan[key].strip() for key in ("caption", "search_keyword")):
                    continue
                if anchor.strip() not in plan["caption"]:
                    continue
                search_terms = [term.strip() for term in plan["search_keyword"].split() if term.strip()]
                if len(search_terms) < 2 or not all(term in paragraphs[paragraph_index] for term in search_terms):
                    continue
                plan["paragraph_index"] = paragraph_index
                plan["source_anchor"] = anchor.strip()
                seen_paragraphs.add(paragraph_index)
                image_plans.append(plan)
            if not image_plans:
                raise ValueError("没有配图计划能通过原文段落锚点校验")
            log_step(
                stage="image",
                level="success",
                title="配图场景规划完成",
                message=f"成功规划 {len(image_plans)} 处具象插图点及实体检索词，启动【{pref_label}】执行链路。"
            )
        except Exception as e:
            log_step(
                stage="image",
                level="warning",
                title="配图规划模型解析异常",
                message=f"配图规划未通过校验: {e}，已跳过无原文依据的插图计划。"
            )
            image_plans = []

        style_suffix = self._get_style_prompt_suffix(image_style)
        used_cached_urls = set()

        # 逐一执行配图获取
        for idx, item in enumerate(image_plans[:num_images]):
            p_idx = item["paragraph_index"]
            caption = item["caption"].strip()
            if caption.startswith("▲ AI示意图："):
                caption = caption.removeprefix("▲ AI示意图：").strip()
            search_kw = item["search_keyword"].strip()
            source_anchor = item["source_anchor"]
            paragraph_context = paragraphs[p_idx]
            full_prompt = (
                f"Create an editorial illustration of only the subject explicitly described here: {source_anchor}. "
                f"Source text: {paragraph_context[:500]}. Show only objects and setting directly supported by that text. "
                f"Do not invent people, brands, locations, events, actions, labels, or extra objects. {style_suffix} "
                "No text or lettering. Clearly illustrative, not documentary evidence."
            )

            slot_matched = False

            # 分支 A: 优先全网/原文找图 (web_first / web_only)
            if image_source_preference in ["web_first", "web_only"]:
                log_step(
                    stage="image",
                    level="info",
                    title=f"全网/原文找图 [图{idx+1}/{num_images}]",
                    message=f"正在为图{idx+1}检索全网真实新闻实拍，实体关键词: “{search_kw}”..."
                )

                if not slot_matched:
                    web_results = await self.search_web_images(search_kw, count=6)
                    for web_img_url, web_title in web_results:
                        if not self._has_matching_subject(search_kw, web_title):
                            continue
                        if web_img_url in used_cached_urls:
                            continue
                        local_cached_path = await self.download_and_localize_image(web_img_url)
                        if local_cached_path:
                            used_cached_urls.add(web_img_url)
                            gen_obj = GeneratedImage(
                                paragraph_index=p_idx,
                                image_url=local_cached_path,
                                caption=caption,
                                prompt=f"web_search:{search_kw}"
                            )
                            generated_list.append(gen_obj)
                            slot_matched = True
                            log_step(
                                stage="image",
                                level="success",
                                title=f"全网真实配图成功 [图{idx+1}/{num_images}]",
                                message=f"全网匹配到真实新闻实拍并安全本地转存！检索词: “{search_kw}”，图说: “{caption}”"
                            )
                            break

                # 若全网搜图未命中，且用户允许 AI 补齐 (web_first)
                if not slot_matched and image_source_preference == "web_first":
                    log_step(
                        stage="image",
                        level="info",
                        title=f"AI 生图补齐 [图{idx+1}/{num_images}]",
                        message=f"网上未匹配到高清晰度实拍，启动 AI 生图引擎合成具象原创插图..."
                    )
                    if idx > 0:
                        await asyncio.sleep(1.5)  # 频次平滑
                    try:
                        img_url_or_b64 = await self.llm.generate_image(full_prompt)
                        local_file_name = f"ai_gen_{hashlib.md5(full_prompt.encode()).hexdigest()[:12]}.jpg"
                        local_file_path = IMAGES_DIR / local_file_name

                        if img_url_or_b64.startswith("http"):
                            async with httpx.AsyncClient(timeout=30.0) as client:
                                resp = await client.get(img_url_or_b64)
                                if resp.status_code == 200:
                                    with open(local_file_path, "wb") as f:
                                        f.write(resp.content)
                        elif img_url_or_b64.startswith("data:image"):
                            import base64
                            header, b64_str = img_url_or_b64.split(",", 1)
                            with open(local_file_path, "wb") as f:
                                f.write(base64.b64decode(b64_str))

                        if local_file_path.exists():
                            local_url = f"/storage/images/{local_file_name}"
                            gen_obj = GeneratedImage(
                                paragraph_index=p_idx,
                                image_url=local_url,
                                caption=f"▲ AI示意图：{caption}",
                                prompt=full_prompt
                            )
                            generated_list.append(gen_obj)
                            slot_matched = True
                            log_step(
                                stage="image",
                                level="success",
                                title=f"AI 补充生图成功 [图{idx+1}/{num_images}]",
                                message=f"成功生成并本地转存: {local_file_name}，图说: “{caption}”"
                            )
                    except Exception as e:
                        log_step(
                            stage="image",
                            level="warning",
                            title=f"AI 补充生图异常 [图{idx+1}/{num_images}]",
                            message=f"调用中转站生图失败: {e}"
                        )

                # 若是 web_only 且未搜到
                if not slot_matched and image_source_preference == "web_only":
                    log_step(
                        stage="image",
                        level="info",
                        title=f"跳过图{idx+1}生成",
                        message=f"因偏好设置为【仅全网真实图片】，未检索到真实图片时跳过 AI 生成，保持 100% 真实度并 0 消耗 Token。"
                    )

            # 分支 B: 纯 AI 原创生图 (ai_only)
            else:
                if idx > 0:
                    await asyncio.sleep(1.5)  # 频次平滑避免 429
                log_step(
                    stage="image",
                    level="info",
                    title=f"AI 深度生图渲染 [图{idx+1}/{num_images}]",
                    message=f"图说: “{caption}”，正在请求生图模型渲染具象场景..."
                )
                try:
                    img_url_or_b64 = await self.llm.generate_image(full_prompt)
                    local_file_name = f"ai_gen_{hashlib.md5(full_prompt.encode()).hexdigest()[:12]}.jpg"
                    local_file_path = IMAGES_DIR / local_file_name

                    if img_url_or_b64.startswith("http"):
                        async with httpx.AsyncClient(timeout=30.0) as client:
                            resp = await client.get(img_url_or_b64)
                            if resp.status_code == 200:
                                with open(local_file_path, "wb") as f:
                                    f.write(resp.content)
                    elif img_url_or_b64.startswith("data:image"):
                        import base64
                        header, b64_str = img_url_or_b64.split(",", 1)
                        with open(local_file_path, "wb") as f:
                            f.write(base64.b64decode(b64_str))

                    if local_file_path.exists():
                        local_url = f"/storage/images/{local_file_name}"
                        gen_obj = GeneratedImage(
                            paragraph_index=p_idx,
                            image_url=local_url,
                            caption=f"▲ AI示意图：{caption}",
                            prompt=full_prompt
                        )
                        generated_list.append(gen_obj)
                        log_step(
                            stage="image",
                            level="success",
                            title=f"生图成功 [图{idx+1}/{num_images}]",
                            message=f"成功生成并本地转存: {local_file_name}，图说: “{caption}”"
                        )
                except Exception as e:
                    log_step(
                        stage="image",
                        level="warning",
                        title=f"AI 生图异常 [图{idx+1}/{num_images}]",
                        message=f"调用中转站生图失败: {e}"
                    )

        if len(generated_list) == 0:
            log_step(
                stage="image",
                level="warning",
                title="未插入配图",
                message="未能成功匹配全网真实配图且未生成 AI 图片，文章将以纯文本清爽格式呈现。"
            )

        # 将生成的图片按段落逆序插入（避免下标漂移）
        sorted_images = sorted(generated_list, key=lambda x: x.paragraph_index, reverse=True)
        for img in sorted_images:
            img_markdown = f"\n\n![{img.caption}]({img.image_url})\n*{img.caption}*\n\n"
            if 0 <= img.paragraph_index < len(paragraphs):
                paragraphs[img.paragraph_index] += img_markdown
            else:
                paragraphs.append(img_markdown)

        new_content = "\n\n".join(paragraphs)
        return new_content, generated_list, logs
