import os
import asyncio
import datetime
from pathlib import Path
from fastapi import FastAPI, HTTPException
from fastapi.middleware.cors import CORSMiddleware
from fastapi.staticfiles import StaticFiles
from fastapi.responses import FileResponse, StreamingResponse
import json
from typing import Any, Callable, Dict, List, Optional

from .config import load_config, save_config, AppConfig, STORAGE_DIR, IMAGES_DIR
from .schemas import (
    ParseRequest, ParseResponse,
    TopicResolveRequest, TopicResolveResponse,
    RewriteRequest, RewriteResponse,
    AuditResponse, FixRequest, FixResponse,
    InsertImagesRequest, InsertImagesResponse,
    HotspotItem, HotspotListResponse, HotspotConfig, PushLogItem,
    ExecutionLogItem, SimilarityCheckRequest, SimilarityCheckResponse,
    ChatLinkItem, ChatSessionSummary, ChatSessionDetail,
    CreateChatSessionRequest, UpdateChatSessionRequest,
    ChatSendRequest, ChatSearchLinksRequest, ChatSendResponse,
)
from .services.scraper import ArticleScraper
from .services.rewriter import ArticleRewriter
from .services.image_generator import AIImageSynthesizer
from .services.auditor import ArticleAuditor
from .services.hotspot import HotspotService
from .services.chat_service import AIChatService
from .services.similarity_checker import check_platform_similarity
from .services.first_publish_advisor import evaluate_first_publish_advice
from .services.official_watch import router as official_watch_router, service as official_watch_service

app = FastAPI(title="智写头条 · AI文章转写与质检工作台", version="1.0.0")
app.include_router(official_watch_router)

# 跨域支持
app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"],
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
)

scraper = ArticleScraper()
rewriter = ArticleRewriter()
image_synth = AIImageSynthesizer()
auditor = ArticleAuditor()
hotspot_svc = HotspotService()
chat_svc = AIChatService()

FRONTEND_DIR = Path(__file__).resolve().parent.parent.parent / "frontend"
FRONTEND_DIR.mkdir(parents=True, exist_ok=True)


@app.on_event("startup")
async def startup_event():
    asyncio.create_task(hotspot_scheduler_loop())
    asyncio.create_task(official_watch_scheduler_loop())


async def official_watch_scheduler_loop():
    await asyncio.sleep(5)
    while True:
        try:
            await official_watch_service.scheduled_tick(hotspot_svc)
        except Exception as e:
            print(f"[OfficialWatch] 定时检查异常: {e}")
        await asyncio.sleep(60)


async def hotspot_scheduler_loop():
    """后台常驻定时检测循环：每天准时执行热点拉取与推送"""
    while True:
        try:
            cfg = hotspot_svc.load_config()
            if cfg.enabled:
                now = datetime.datetime.now()
                current_hm = now.strftime("%H:%M")
                today_str = now.strftime("%Y-%m-%d")
                if current_hm == cfg.daily_time and cfg.last_push_date != today_str:
                    print(f"[Scheduler] 命中每日推送时间 {cfg.daily_time}，正在生成热点推送与简报...")
                    await hotspot_svc.trigger_daily_push(is_manual=False)
        except Exception as e:
            print(f"[Scheduler] 定时检测异常: {e}")
        await asyncio.sleep(30)


# 1. 配置管理接口
@app.get("/api/config", response_model=AppConfig)
async def get_configuration():
    return load_config()


@app.post("/api/config", response_model=AppConfig)
async def update_configuration(cfg: AppConfig):
    return save_config(cfg)


@app.post("/api/config/test-image")
async def test_image_configuration():
    """测试生图 Base URL 与 API Key 连接有效性与模型权限"""
    from .services.llm_client import LLMClient
    client = LLMClient()
    return await client.test_image_connection()


# 2. 文章解析接口
@app.post("/api/parse", response_model=ParseResponse)
async def parse_article(req: ParseRequest):
    if req.url:
        try:
            title, content, images, is_official, source_name, reason = await scraper.fetch_and_parse(req.url)
            word_count = len(content.replace(" ", "").replace("\n", ""))
            return ParseResponse(
                success=True,
                title=title or "未命名文章",
                content=content,
                word_count=word_count,
                image_count=len(images),
                images=images,
                source_url=req.url,
                is_official=is_official,
                detected_source=source_name,
                official_reason=reason
            )
        except Exception as e:
            cached = hotspot_svc.find_cached_item_by_url(req.url)
            cached_abs = str((cached or {}).get("abstract") or "").strip()
            if len(cached_abs) >= 180:
                cached_title = str(cached.get("title") or "热点背景全文").strip()
                is_official, source_name, reason = scraper.detect_official_source(cached_title, cached_abs, url=req.url)
                word_count = len(cached_abs.replace(" ", "").replace("\n", ""))
                return ParseResponse(
                    success=True,
                    title=cached_title,
                    content=cached_abs,
                    word_count=word_count,
                    image_count=0,
                    images=[],
                    source_url=req.url,
                    is_official=is_official,
                    detected_source=source_name,
                    official_reason=f"原链接受访限，已自动加载热榜背景全文（{reason}）",
                )
            return ParseResponse(
                success=False,
                title="",
                content="",
                word_count=0,
                image_count=0,
                error=str(e)
            )
    elif req.raw_content:
        title = req.raw_title or "手动输入文章"
        word_count = len(req.raw_content.replace(" ", "").replace("\n", ""))
        is_official, source_name, reason = scraper.detect_official_source(title, req.raw_content)
        return ParseResponse(
            success=True,
            title=title,
            content=req.raw_content,
            word_count=word_count,
            image_count=0,
            images=[],
            is_official=is_official,
            detected_source=source_name,
            official_reason=reason
        )
    else:
        raise HTTPException(status_code=400, detail="请提供文章 URL 或直接输入正文内容")


@app.post("/api/check-similarity", response_model=SimilarityCheckResponse)
async def check_similarity_before_rewrite(req: SimilarityCheckRequest):
    """转写前检验头条平台、全网资讯及本地记录是否已有相似文章，并给出严格首发建议"""
    res = await check_platform_similarity(
        title=req.title,
        content=req.content,
        source_url=req.source_url or "",
        scene=req.scene,
        content_type=req.content_type,
    )
    return SimilarityCheckResponse(**res)


# 3. 智能转写与配图流水线核心（支持流式实时推送与传统阻塞返回）
async def execute_rewrite_pipeline(req: RewriteRequest, on_log: Optional[Callable] = None) -> RewriteResponse:
    logs: List[ExecutionLogItem] = []

    def add_log(stage: str, level: str, title: str, message: str, details: str = None):
        ts = datetime.datetime.now().strftime("%H:%M:%S")
        item = ExecutionLogItem(
            timestamp=ts,
            stage=stage,
            level=level,
            title=title,
            message=message,
            details=details
        )
        logs.append(item)
        if on_log:
            try:
                on_log(item)
            except Exception:
                pass

    try:
        is_commentary = req.scene == "topic_commentary"
        is_official = req.scene == "political_authoritative"
        scene_label = (
            "官方时政权威文稿" if is_official
            else (f"话题点评与时评观点（视角：{req.commentary_angle}）" if is_commentary else "大众商业/科技科普资讯")
        )
        fmt_label = ("微头条快评" if is_commentary else "微头条短动态") if req.content_type == "micro_headline" else ("深度话题时评" if is_commentary else "文章")
        action_word = "点评" if is_commentary else "转写"

        # 步骤 1: 素材与策略参数解析
        add_log(
            stage="parse",
            level="info",
            title=f"[步骤 1/6] {'话题依据' if is_commentary else '素材'}与策略参数解析",
            message=f"已读取{'点评依据' if is_commentary else '输入素材'}（主题：{req.title[:30]}...），目标格式：{fmt_label}，策略模式：{req.quality_tier}，标题风格：{req.title_mode}。"
        )

        # 步骤 2: 信源场景识别与引语风控
        add_log(
            stage="scene",
            level="success" if (is_official or is_commentary) else "info",
            title="[步骤 2/6] 场景策略与事实边界校验",
            message=f"识别为【{scene_label}】，按【{fmt_label}】模式创作。"
        )

        # 转写前平台相似文章 & 首发时效性校验（0 Token）
        sim_res: Optional[Dict[str, Any]] = None
        try:
            sim_res = await check_platform_similarity(
                title=req.source_title or req.title,
                content=req.source_content or req.content,
                source_url=req.source_url or "",
                scene=req.scene,
                content_type=req.content_type,
            )
            sim_level = "warning" if sim_res["status"] in ("stale", "uncertain") else ("info" if sim_res["status"] == "crowded" else "success")
            fp_adv = sim_res.get("first_publish_advice") or {}
            fp_tail = f" | 首发初判：{fp_adv['label']}" if fp_adv.get("label") else ""
            add_log(
                stage="scene",
                level=sim_level,
                title=f"[转写前预检] {sim_res['risk_label']}",
                message=f"{sim_res['summary']} {sim_res['recommendation']}{fp_tail}",
            )
            if req.abort_on_duplicate and sim_res["status"] == "stale":
                err_msg = f"已拦截转写：{sim_res['risk_label']} — {sim_res['summary']} {sim_res['recommendation']}"
                add_log(
                    stage="complete",
                    level="warning",
                    title="已中止转写（节省大模型额度）",
                    message=err_msg,
                )
                return RewriteResponse(success=False, logs=logs, error=err_msg)
        except Exception as sim_exc:
            add_log(
                stage="scene",
                level="info",
                title="[转写前预检] 平台查重跳过",
                message=f"查重请求异常（不影响继续创作）：{sim_exc}",
            )

        # 步骤 3: 生成初稿
        add_log(
            stage="rewrite",
            level="info",
            title=f"[步骤 3/6] 生成{fmt_label}初稿",
            message="正在结合已知事实依据提炼评论主线与观点论据..." if is_commentary else "正在按所选发布格式组织内容，并核对来源事实..."
        )
        titles, content, summary, tags, source_note, commentary_kit = await rewriter.rewrite_with_metadata(
            title=req.title,
            content=req.content,
            scene=req.scene,
            title_mode=req.title_mode,
            quality_tier=req.quality_tier,
            source_name=req.source_name or "权威信源",
            include_source_note=req.include_source_note,
            content_type=req.content_type,
            commentary_angle=req.commentary_angle,
            commentary_stance=req.commentary_stance,
            target_audience=req.target_audience,
            commentary_platform=req.commentary_platform,
            account_persona=req.account_persona,
        )

        selected_title = titles[0] if titles else req.title
        add_log(
            stage="rewrite",
            level="success",
            title="[步骤 3/6] 初稿生成完成",
            message=f"{fmt_label}初稿已生成，正文约 {len(content)} 字。"
        )

        # 步骤 4: 双维度 AI 质检初审
        add_log(
            stage="audit",
            level="info",
            title="[步骤 4/6] 启动双维度 AI 质检初审",
            message="正在从【红线合规风控 (0违规)】与【头条爆款读者打分 (100分制)】两个维度严格体检..."
        )
        audit_res = await auditor.audit(
            selected_title,
            content,
            req.scene,
            source_title=req.title,
            source_content=req.content,
            content_type=req.content_type,
            commentary_platform=req.commentary_platform,
            include_source_note=req.include_source_note,
            quality_tier=req.quality_tier,
            source_url=req.source_url or "",
            similarity_res=sim_res,
        )
        final_audit = audit_res

        dim_str = " · ".join([f"{d.name}:{d.score}/{d.max_score}分" for d in audit_res.dimensions])
        add_log(
            stage="audit",
            level="success" if audit_res.passed_gate else "warning",
            title=f"[步骤 4/6] 初审打分完成：{audit_res.total_score} 分",
            message=f"维度得分：{dim_str}。违规词检测：{len(audit_res.violations)} 处。扣分诊断：{len(audit_res.diagnosis)} 项。"
        )

        # 步骤 5: 90 分门禁审查与自动回炉提分
        if req.content_type == "micro_headline":
            add_log(
                stage="gate",
                level="success" if audit_res.success and not audit_res.violations else "warning",
                title="[步骤 5/6] 微头条质检完成",
                message="已完成合规与事实风险检查；微头条不触发长文章 90 分自动回炉。"
            )
        elif audit_res.success and not audit_res.passed_gate:
            add_log(
                stage="gate",
                level="warning",
                title="[步骤 5/6] 90 分门禁触发：启动自动回炉提分重塑",
                message=f"初审得分 {audit_res.total_score} 分（门禁阈值 90 分），携带 {len(audit_res.diagnosis)} 条诊断扣分建议自动启动重构提分..."
            )
            try:
                fix_res = await auditor.fix_and_boost(
                    title=selected_title,
                    content=content,
                    scene=req.scene,
                    fix_type="all",
                    violations=audit_res.violations,
                    diagnosis=audit_res.diagnosis,
                    source_title=req.title,
                    source_content=req.content,
                    content_type=req.content_type,
                    commentary_angle=req.commentary_angle,
                    commentary_stance=req.commentary_stance,
                    commentary_platform=req.commentary_platform,
                    similarity_res=sim_res,
                    quality_tier=req.quality_tier,
                    source_url=req.source_url or "",
                    account_persona=req.account_persona,
                )
                if fix_res.success:
                    content = fix_res.content
                    selected_title = fix_res.title
                    if fix_res.summary:
                        summary = fix_res.summary
                    if fix_res.tags:
                        tags = fix_res.tags
                    if titles:
                        titles[0] = selected_title
                    if fix_res.audit_result:
                        final_audit = fix_res.audit_result

                    if final_audit.passed_gate:
                        add_log(
                            stage="gate",
                            level="success",
                            title=f"[步骤 5/6] 自动提分完成：最终得分 {final_audit.total_score} 分 🎉",
                            message=f"文章经针对性重构，成功突破 90 分门禁！合规违规词已全部清零。"
                        )
                    else:
                        add_log(
                            stage="gate",
                            level="warning",
                            title=f"[步骤 5/6] 自动提分完成：复测得分 {final_audit.total_score} 分",
                            message=f"重构后复测得分提升至 {final_audit.total_score} 分（未满 90 分门禁）。已生成专项诊断，可在右侧随时点击“一键优化提分至 90+ 分”进一步调优。"
                        )
            except Exception as e:
                add_log(
                    stage="gate",
                    level="error",
                    title="[步骤 5/6] 自动提分回炉异常",
                    message=f"回炉过程异常: {e}，系统已保留当前最佳初稿并继续产出。"
                )
        elif audit_res.success:
            add_log(
                stage="gate",
                level="success",
                title=f"[步骤 5/6] 90 分门禁一次性通过 🎉",
                message=f"初稿表现卓越，综合得分 {audit_res.total_score} 分，零违规零风险，直接放行。"
            )
        else:
            add_log(
                stage="gate",
                level="error",
                title="[步骤 5/6] 质检未完成：不执行自动提分",
                message=audit_res.error or "AI 质检结果不可用，文章不会标记为通过。"
            )

        # 步骤 6: 智能配图与图文混排（支持优先全网找图/AI补齐）
        generated_images = []
        if req.generate_images and req.content_type == "article":
            pref_text = {
                "web_first": "优先全网/原文找图（不足AI补齐）",
                "web_only": "仅全网/原文真实配图（0消耗Token）",
                "ai_only": "纯 AI 深度原创生图"
            }.get(req.image_source_preference, "优先全网/原文找图")
            add_log(
                stage="image",
                level="info",
                title="[步骤 6/6] 启动多级智能配图与图文混排",
                message=f"配图模式：{req.image_mode} 图流，来源偏好：【{pref_text}】，画风：{req.image_style}{' | 原图转漫绘' if req.convert_source_to_comic else ''}。正在分层检索真实实拍与渲染..."
            )
            try:
                content, generated_images, img_logs = await image_synth.generate_and_insert_images(
                    content=content,
                    image_mode=req.image_mode,
                    image_style=req.image_style,
                    fallback_images=req.fallback_cached_images,
                    image_source_preference=req.image_source_preference,
                    convert_source_to_comic=req.convert_source_to_comic,
                    scene=req.scene,
                    article_title=selected_title,
                    source_title=req.source_title or req.title,
                    source_content=req.source_content or req.content,
                    on_log=lambda il: add_log(
                        stage=il.get("stage", "image"),
                        level=il.get("level", "info"),
                        title=il.get("title", "配图进度"),
                        message=il.get("message", "")
                    )
                )
            except Exception as e:
                add_log(
                    stage="image",
                    level="warning",
                    title="[步骤 6/6] 配图步骤异常",
                    message=f"配图引擎未成功执行: {e}。如需使用 AI 生图，请在右上角设置中点击【测试生图】排查 API 权限。"
                )
        else:
            add_log(
                stage="image",
                level="info",
                title="[步骤 6/6] 跳过配图",
                message="微头条按短动态交付，不自动配图。" if req.content_type == "micro_headline" else "用户未开启配图，文章将以清爽排版直接交付。"
            )

        if final_audit.success:
            final_audit.first_publish_advice = evaluate_first_publish_advice(
                stage="post_audit",
                scene=req.scene,
                content_type=req.content_type,
                source_url=req.source_url or "",
                source_title=req.source_title or req.title,
                source_content=req.source_content or req.content,
                rewritten_content=content,
                include_source_note=req.include_source_note,
                quality_tier=req.quality_tier,
                similarity_res=sim_res,
                audit_passed_gate=final_audit.passed_gate,
                audit_total_score=final_audit.total_score,
                violation_count=len(final_audit.violations),
                quote_integrity=final_audit.quote_integrity,
                no_binary_opposition=final_audit.no_binary_opposition,
                generated_images=generated_images,
            )

        word_count = len(content.replace(" ", "").replace("\n", ""))
        read_time = max(1, word_count // 450)
        fp_advice = final_audit.first_publish_advice
        fp_summary = f"；首发判定：【{fp_advice.label}】" if fp_advice else ""

        add_log(
            stage="complete",
            level="success",
            title=f"{action_word}全链路执行完毕",
            message=f"成文交付：字数 {word_count} 字，配图 {len(generated_images)} 张，质检得分 {final_audit.total_score} 分（{'门禁达成 ✅' if final_audit.passed_gate else '待优化 ⚠️'}）{fp_summary}。"
        )

        return RewriteResponse(
            success=True,
            titles=titles,
            selected_title=selected_title,
            content_type=req.content_type,
            content=content,
            summary=summary,
            tags=tags,
            source_note=source_note,
            commentary_kit=commentary_kit,
            images=generated_images,
            word_count=word_count,
            read_time_minutes=read_time,
            audit_result=final_audit,
            logs=logs
        )
    except Exception as e:
        add_log(
            stage="complete",
            level="error",
            title="转写任务异常中断",
            message=str(e)
        )
        return RewriteResponse(
            success=False,
            logs=logs,
            error=str(e)
        )


@app.post("/api/rewrite", response_model=RewriteResponse)
async def rewrite_article(req: RewriteRequest):
    return await execute_rewrite_pipeline(req)


@app.post("/api/rewrite-stream")
async def rewrite_article_stream(req: RewriteRequest):
    async def sse_event_stream():
        queue = asyncio.Queue()

        def log_listener(log_item: ExecutionLogItem):
            queue.put_nowait({"type": "log", "item": log_item.dict()})

        async def worker():
            try:
                res = await execute_rewrite_pipeline(req, on_log=log_listener)
                await queue.put({"type": "done", "data": res.dict()})
            except Exception as e:
                await queue.put({"type": "error", "error": str(e)})
            finally:
                await queue.put(None)

        asyncio.create_task(worker())

        while True:
            msg = await queue.get()
            if msg is None:
                break
            yield f"data: {json.dumps(msg, ensure_ascii=False)}\n\n"

    return StreamingResponse(sse_event_stream(), media_type="text/event-stream")


# 4. 双维度质检接口（读者 90 分门禁 + 平台合规 + 严格首发建议）
@app.post("/api/audit", response_model=AuditResponse)
async def audit_article(req: RewriteRequest):
    try:
        audit_task = auditor.audit(
            req.title,
            req.content,
            req.scene,
            source_title=req.source_title or "",
            source_content=req.source_content or "",
            content_type=req.content_type,
            commentary_platform=req.commentary_platform,
            include_source_note=req.include_source_note,
            quality_tier=req.quality_tier,
            source_url=req.source_url or "",
        )
        sim_task = check_platform_similarity(
            title=req.source_title or req.title,
            content=req.source_content or req.content,
            source_url=req.source_url or "",
            scene=req.scene,
            content_type=req.content_type,
        )
        res, sim_res = await asyncio.gather(audit_task, sim_task, return_exceptions=True)
        if isinstance(res, Exception):
            raise res
        sim_dict = sim_res if isinstance(sim_res, dict) else None
        if res.success:
            res.first_publish_advice = evaluate_first_publish_advice(
                stage="post_audit",
                scene=req.scene,
                content_type=req.content_type,
                source_url=req.source_url or "",
                source_title=req.source_title or req.title,
                source_content=req.source_content or req.content,
                rewritten_content=req.content,
                include_source_note=req.include_source_note,
                quality_tier=req.quality_tier,
                similarity_res=sim_dict,
                audit_passed_gate=res.passed_gate,
                audit_total_score=res.total_score,
                violation_count=len(res.violations),
                quote_integrity=res.quote_integrity,
                no_binary_opposition=res.no_binary_opposition,
            )
        return res
    except Exception as e:
        return AuditResponse(
            success=False,
            total_score=0,
            passed_gate=False,
            error=str(e)
        )


# 5. 一键定向修复与提分接口
@app.post("/api/fix", response_model=FixResponse)
async def fix_and_boost_article(req: FixRequest):
    try:
        try:
            sim_res = await asyncio.wait_for(
                check_platform_similarity(
                    title=req.source_title or req.title,
                    content=req.source_content or req.content,
                    source_url=req.source_url or "",
                    scene=req.scene,
                    content_type=req.content_type,
                ),
                timeout=6.0,
            )
        except Exception:
            sim_res = None
        res = await auditor.fix_and_boost(
            title=req.title,
            content=req.content,
            scene=req.scene,
            content_type=req.content_type,
            commentary_angle=req.commentary_angle,
            commentary_stance=req.commentary_stance,
            commentary_platform=req.commentary_platform,
            fix_type=req.fix_type,
            violations=req.violations,
            diagnosis=req.diagnosis,
            source_title=req.source_title or "",
            source_content=req.source_content or "",
            similarity_res=sim_res if isinstance(sim_res, dict) else None,
            quality_tier=req.quality_tier,
            source_url=req.source_url or "",
            account_persona=req.account_persona,
        )
        return res
    except Exception as e:
        return FixResponse(
            success=False,
            title=req.title,
            content=req.content,
            error=str(e)
        )


@app.post("/api/insert-images", response_model=InsertImagesResponse)
async def insert_images_for_article(req: InsertImagesRequest):
    """为当前已有成文单独执行搜图/生图与图文混排，不重写正文内容"""
    import re
    logs: list[ExecutionLogItem] = []

    def add_log(stage: str, level: str, title: str, message: str):
        logs.append(ExecutionLogItem(
            timestamp=datetime.datetime.now().strftime("%H:%M:%S"),
            stage=stage,
            level=level,
            title=title,
            message=message,
        ))

    base_content = req.content or ""
    if req.replace_existing:
        # Strip prior Markdown image blocks cleanly before inserting fresh illustrations.
        base_content = re.sub(
            r"\n{0,2}!\[[^\]]*\]\((?:https?://[^\s\)]+|/storage/images/[^\s\)]+)\)(?:\s*\n+\*[^*\n]{0,120}\*)?\n{0,2}",
            "\n\n",
            base_content,
        ).strip()
        base_content = re.sub(r"\n{3,}", "\n\n", base_content)

    try:
        updated_content, generated_images, _ = await image_synth.generate_and_insert_images(
            content=base_content,
            image_mode=req.image_mode,
            image_style=req.image_style,
            fallback_images=req.fallback_cached_images,
            image_source_preference=req.image_source_preference,
            convert_source_to_comic=req.convert_source_to_comic,
            scene=req.scene,
            article_title=req.title,
            source_title=req.source_title or req.title,
            source_content=req.source_content or base_content,
            on_log=lambda il: add_log(
                stage=il.get("stage", "image"),
                level=il.get("level", "info"),
                title=il.get("title", "配图进度"),
                message=il.get("message", ""),
            ),
        )
        return InsertImagesResponse(
            success=True,
            content=updated_content,
            images=generated_images,
            logs=logs,
        )
    except Exception as e:
        return InsertImagesResponse(
            success=False,
            content=req.content,
            logs=logs,
            error=str(e),
        )


# 6. 全网多平台热点雷达与定时推送接口 (参考今日热榜 TopHub 聚合，支持纯长图文文章过滤)
@app.get("/api/hotspots", response_model=HotspotListResponse)
async def get_hotspots(
    platform: str = "all",
    filter_type: str = "all",
    kw: str = "",
    only_articles: bool = True,
    kind: str = ""
):
    try:
        return await hotspot_svc.get_hotspots(
            platform=platform,
            filter_type=filter_type,
            kw=kw,
            only_articles=only_articles,
            kind=kind
        )
    except Exception as e:
        return HotspotListResponse(success=False, total=0, updated_at="", only_articles=only_articles, platforms=[], categories=[], items=[], error=str(e))


@app.post("/api/hotspots/refresh", response_model=HotspotListResponse)
async def refresh_hotspots(only_articles: bool = True, kind: str = ""):
    try:
        await hotspot_svc.refresh_all_hotspots()
        return await hotspot_svc.get_hotspots(only_articles=only_articles, kind=kind)
    except Exception as e:
        return HotspotListResponse(success=False, total=0, updated_at="", only_articles=only_articles, categories=[], items=[], error=str(e))


@app.get("/api/hotspots/config", response_model=HotspotConfig)
async def get_hotspot_config():
    return hotspot_svc.load_config()


@app.post("/api/hotspots/config", response_model=HotspotConfig)
async def update_hotspot_config(cfg: HotspotConfig):
    return hotspot_svc.save_config(cfg)


@app.post("/api/hotspots/resolve-topic", response_model=TopicResolveResponse)
async def resolve_hotspot_topic(req: TopicResolveRequest):
    return await hotspot_svc.resolve_topic_context(
        title=req.title,
        platform_name=req.platform_name,
        rank=req.rank,
        hot_value=req.hot_value,
        abstract=req.abstract,
    )


@app.post("/api/hotspots/push-now")
async def trigger_push_now():
    return await hotspot_svc.trigger_daily_push(is_manual=True)


@app.get("/api/hotspots/push-logs")
async def get_push_logs():
    return hotspot_svc.get_push_logs()


# 7. AI 对话找料与工作台联动接口
@app.get("/api/chat/sessions", response_model=List[ChatSessionSummary])
async def list_chat_sessions():
    return await chat_svc.list_sessions()


@app.post("/api/chat/sessions", response_model=ChatSessionDetail)
async def create_chat_session(req: CreateChatSessionRequest):
    return await chat_svc.create_session(title=req.title, persona=req.persona)


@app.get("/api/chat/sessions/{session_id}", response_model=ChatSessionDetail)
async def get_chat_session(session_id: str):
    sess = await chat_svc.get_session(session_id)
    if not sess:
        raise HTTPException(status_code=404, detail="对话会话不存在")
    return sess


@app.patch("/api/chat/sessions/{session_id}", response_model=ChatSessionSummary)
async def update_chat_session(session_id: str, req: UpdateChatSessionRequest):
    updated = await chat_svc.update_session(
        session_id=session_id,
        title=req.title,
        persona=req.persona,
        pinned=req.pinned,
    )
    if not updated:
        raise HTTPException(status_code=404, detail="对话会话不存在")
    return updated


@app.post("/api/chat/sessions/{session_id}/clear", response_model=ChatSessionDetail)
async def clear_chat_session(session_id: str):
    cleared = await chat_svc.clear_session_messages(session_id)
    if not cleared:
        raise HTTPException(status_code=404, detail="对话会话不存在")
    return cleared


@app.delete("/api/chat/sessions/{session_id}")
async def delete_chat_session(session_id: str):
    ok = await chat_svc.delete_session(session_id)
    if not ok:
        raise HTTPException(status_code=404, detail="对话会话不存在")
    return {"success": True}


@app.post("/api/chat/sessions/{session_id}/messages", response_model=ChatSendResponse)
async def send_chat_message(session_id: str, req: ChatSendRequest):
    return await chat_svc.send_message(session_id, req)


@app.post("/api/chat/sessions/{session_id}/messages/stream")
async def stream_chat_message(session_id: str, req: ChatSendRequest):
    return StreamingResponse(
        chat_svc.stream_message(session_id, req),
        media_type="text/event-stream",
        headers={
            "Cache-Control": "no-cache",
            "Connection": "keep-alive",
            "X-Accel-Buffering": "no",
        },
    )


@app.post("/api/chat/sessions/{session_id}/quick-search")
async def quick_search_in_chat_session(session_id: str, req: ChatSearchLinksRequest):
    detail, links = await chat_svc.quick_search_in_session(session_id, req.query, limit=req.limit)
    if not detail:
        raise HTTPException(status_code=404, detail="对话会话不存在")
    return {"success": True, "session": detail, "links": links}


@app.post("/api/chat/search-links", response_model=List[ChatLinkItem])
async def search_chat_links(req: ChatSearchLinksRequest):
    return await chat_svc.search_candidate_links(req.query, limit=req.limit)


# 静态资源挂载
app.mount("/storage/images", StaticFiles(directory=str(IMAGES_DIR)), name="images")


@app.get("/favicon.ico")
async def serve_favicon():
    fav_file = FRONTEND_DIR / "favicon.svg"
    if fav_file.exists():
        return FileResponse(fav_file, media_type="image/svg+xml")
    return {}


@app.get("/official-watch")
async def official_watch_page():
    page = FRONTEND_DIR / "official_watch.html"
    if page.exists():
        return FileResponse(page, headers={"Cache-Control": "no-cache, no-store, must-revalidate"})
    raise HTTPException(status_code=404, detail="页面不存在")


@app.get("/chat")
async def ai_chat_page():
    page = FRONTEND_DIR / "chat.html"
    if page.exists():
        return FileResponse(page, headers={"Cache-Control": "no-cache, no-store, must-revalidate"})
    raise HTTPException(status_code=404, detail="页面不存在")


@app.get("/")
async def serve_index():
    index_file = FRONTEND_DIR / "index.html"
    if index_file.exists():
        return FileResponse(
            index_file, 
            headers={
                "Cache-Control": "no-cache, no-store, must-revalidate",
                "Pragma": "no-cache",
                "Expires": "0"
            }
        )
    return {"message": "智写头条后端 API 服务运行中"}
