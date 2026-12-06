import re
from datetime import datetime
from typing import Any, Dict, List, Literal, Optional, Tuple
from urllib.parse import urlparse

from ..schemas import FirstPublishAdvice

_IMG_MD_RE = re.compile(r"!\[[^\]]*\]\([^\)\s]+\)")
_SOURCE_NOTE_RE = re.compile(r">?\s*【本文改写自：[^】\n]+】")
_QUOTE_RE = re.compile(r"“[^”]{4,}”|「[^」]{4,}」|『[^』]{4,}』")
_CLEAN_TEXT_RE = re.compile(r"[^\u4e00-\u9fffA-Za-z0-9]+")


def _strip_markup(text: str, strip_quotes: bool = False) -> str:
    cleaned = _IMG_MD_RE.sub("", text or "")
    cleaned = _SOURCE_NOTE_RE.sub("", cleaned)
    if strip_quotes:
        cleaned = _QUOTE_RE.sub("", cleaned)
    return _CLEAN_TEXT_RE.sub("", cleaned).lower()


def compute_non_quote_overlap(source_content: str, rewritten_content: str) -> Tuple[float, int]:
    """
    计算正文（剔除直接引语、图注链接与信源尾注后）与原文的字面 6-gram 重合率。
    返回 (overlap_ratio, longest_shared_chunks_count)。
    """
    src_compact = _strip_markup(source_content, strip_quotes=True)
    cand_compact = _strip_markup(rewritten_content, strip_quotes=True)
    if len(src_compact) < 24 or len(cand_compact) < 24:
        return 0.0, 0

    gram_size = 6 if min(len(src_compact), len(cand_compact)) >= 60 else 4
    src_grams = {src_compact[i:i + gram_size] for i in range(len(src_compact) - gram_size + 1)}
    cand_grams = [cand_compact[i:i + gram_size] for i in range(len(cand_compact) - gram_size + 1)]
    if not cand_grams:
        return 0.0, 0

    matched = sum(1 for g in cand_grams if g in src_grams)
    overlap_ratio = round(matched / len(cand_grams), 3)

    long_spans = 0
    step = 14
    for idx in range(0, max(0, len(cand_compact) - step + 1), step):
        if cand_compact[idx:idx + step] in src_compact:
            long_spans += 1
    return overlap_ratio, long_spans


def _parse_earliest_age_hours(earliest_pub_time: str) -> Optional[float]:
    raw = (earliest_pub_time or "").strip()
    if not raw:
        return None
    m = re.search(r"(20\d{2})-(\d{1,2})-(\d{1,2})(?:\s+(\d{1,2}):(\d{1,2}))?", raw)
    if not m:
        return None
    try:
        dt = datetime(
            int(m.group(1)),
            int(m.group(2)),
            int(m.group(3)),
            int(m.group(4) or 0),
            int(m.group(5) or 0),
        )
        return max(0.0, (datetime.now() - dt).total_seconds() / 3600.0)
    except ValueError:
        return None


def _extract_source_header_age_hours(source_content: str) -> Optional[float]:
    """检测原文开头附近是否带有较早的日期印记（仅限近期 14 天内的明确日期，避免历史年份误判）。"""
    snippet = (source_content or "")[:360]
    m = re.search(r"(20\d{2})[-年/](\d{1,2})[-月/](\d{1,2})", snippet)
    if not m:
        return None
    try:
        dt = datetime(int(m.group(1)), int(m.group(2)), int(m.group(3)))
        age_h = (datetime.now() - dt).total_seconds() / 3600.0
        if 14.0 <= age_h <= 24.0 * 14:
            return round(age_h, 1)
    except ValueError:
        pass
    return None


def evaluate_first_publish_advice(
    *,
    stage: Literal["pre_check", "post_audit"] = "pre_check",
    scene: str = "general_info",
    content_type: str = "article",
    source_url: str = "",
    source_title: str = "",
    source_content: str = "",
    rewritten_content: str = "",
    include_source_note: bool = False,
    quality_tier: str = "master",
    similarity_res: Optional[Dict[str, Any]] = None,
    audit_passed_gate: Optional[bool] = None,
    audit_total_score: Optional[int] = None,
    violation_count: int = 0,
    quote_integrity: Optional[bool] = None,
    no_binary_opposition: Optional[bool] = None,
    generated_images: Optional[List[Any]] = None,
) -> FirstPublishAdvice:
    """
    严格评估成文或待转写素材是否适合在头条/内容平台勾选「平台首发」。
    以风控保守为原则：二手通稿、联网失败未验证、站内已铺开、高字面重合度或未过质检门禁，一律禁止建议首发。
    """
    sim = similarity_res or {}
    sim_status = str(sim.get("status") or ("uncertain" if not sim else "fresh"))
    sim_error = str(sim.get("error") or "").strip()
    high_sim = int(sim.get("high_sim_count") or 0)
    self_high = int(sim.get("self_media_high_sim_count") or 0)
    total_hits = int(sim.get("total_hits") or 0)
    local_dup = int(sim.get("local_duplicate_count") or 0)
    ext_hits = int(sim.get("external_hits") or 0)
    earliest_pub = str(sim.get("earliest_pub_time") or "")
    earliest_age = sim.get("earliest_age_hours")
    if earliest_age is None:
        earliest_age = _parse_earliest_age_hours(earliest_pub)

    overlap_ratio: Optional[float] = None
    long_verbatim_spans = 0
    if stage == "post_audit" and source_content and rewritten_content:
        overlap_ratio, long_verbatim_spans = compute_non_quote_overlap(source_content, rewritten_content)

    header_age_h = _extract_source_header_age_hours(source_content)
    is_trending_card = (
        "当前材料不足以作为事实稿" in (source_content or "")
        or ("【待核实清单】" in (source_content or "") and len(source_content or "") < 700)
    )
    has_external_url = bool((source_url or "").strip().startswith(("http://", "https://")))
    src_host = urlparse(source_url.strip()).netloc if has_external_url else ""

    reasons: List[str] = []
    action_tips: List[str] = []
    hard_veto = False
    caution_needed = False

    # 1. 本地与全网同题时间窗检验
    if local_dup > 0:
        hard_veto = True
        reasons.append(f"本地工作台已处理过 {local_dup} 篇同源或高相似稿件，重复发文/申首发将直接撞车。")

    if sim_status == "stale" or high_sim >= 2 or self_high >= 1:
        hard_veto = True
        reasons.append(
            f"头条站内已检索到 {high_sim} 篇高相似稿件（其中自媒体/非官媒 {self_high} 篇），平台内已非首发，强行勾选首发易触同质限流。"
        )
    elif high_sim == 1 or total_hits >= 3:
        caution_needed = True
        reasons.append(
            f"头条站内已有 {high_sim} 篇高相似 / {total_hits} 篇同题内容，资讯首发红利已显著收窄。"
        )

    if ext_hits >= 2:
        hard_veto = True
        reasons.append(f"全网新闻检索已有至少 {ext_hits} 家外部媒体报道，不属于全网一手首发信源。")
    elif ext_hits == 1:
        caution_needed = True
        reasons.append("全网新闻已有外部媒体先行报道，不可声明「全网独家/一手资讯首发」。")

    if earliest_age is not None and earliest_age >= 3.0:
        hard_veto = True
        reasons.append(f"站内或全网最早同题报道发布距今约 {earliest_age:.1f} 小时，已错过首发黄金窗口。")
    elif header_age_h is not None and header_age_h >= 18.0:
        hard_veto = True
        reasons.append(f"原文首部标注日期距今约 {header_age_h:.0f} 小时，时效性已明显滞后。")

    # 2. 素材来源与体裁红线检验
    if is_trending_card:
        hard_veto = True
        reasons.append("当前输入仅为热榜元数据选题卡（含待核实清单），缺少一手报道事实依据，严禁作为核实新闻首发。")

    if content_type == "micro_headline":
        hard_veto = True
        reasons.append("微头条属于短动态交互体裁，基于二手材料改写时不适用且不建议申报平台长图文首发。")

    if scene == "political_authoritative" or include_source_note:
        hard_veto = True
        reasons.append("时政权威/官媒通稿转写必须保留官方口径与直引原文，属于公共权威消息二手解读，严禁勾选「平台首发」。")
    elif scene == "general_info" and (has_external_url or len(source_content or "") >= 180):
        caution_needed = True
        host_hint = f"（来源：{src_host}）" if src_host else ""
        reasons.append(f"当前为基于已有公开文章{host_hint}的资讯转写整合，非本人一线独占采访，不可直接声明「新闻一手首发」。")

    # 3. 成文质量、查重率与配图合规（post_audit 阶段）
    if stage == "post_audit":
        if violation_count > 0 or quote_integrity is False or no_binary_opposition is False:
            hard_veto = True
            reasons.append(f"质检存在红线隐患（违规 {violation_count} 处 / 引语完整={quote_integrity} / 无对立={no_binary_opposition}），需先修复过检。")
        if audit_total_score is not None and audit_total_score < 90:
            hard_veto = True
            reasons.append(f"成文综合体验分 {audit_total_score} 分未达 90 分门禁线，不具备优质首发竞争力。")

        if overlap_ratio is not None:
            pct = int(round(overlap_ratio * 100))
            if overlap_ratio >= 0.35 or long_verbatim_spans >= 4:
                hard_veto = True
                reasons.append(
                    f"非引语正文与原文 6-gram 字面重合率达 {pct}%（连续相似片段 {long_verbatim_spans} 处），易被平台指纹算法判定为浅层洗稿/搬运，严禁勾选首发。"
                )
            elif overlap_ratio >= 0.18:
                caution_needed = True
                reasons.append(f"非引语正文仍有 {pct}% 与原文结构/句式重合，建议作为普通解读分发或切换「话题点评」重构。")

        if quality_tier == "speed":
            caution_needed = True
            reasons.append("当前采用「极速轻修」档位（偏校对润色，保留原结构），原创重构度不足，不建议申报平台首发。")

    # 配图与 AI 声明提示（通用风控）
    img_urls = []
    for img in (generated_images or []):
        url_val = img.get("image_url", "") if isinstance(img, dict) else getattr(img, "image_url", "")
        if url_val:
            img_urls.append(str(url_val))
    has_ai_or_comic_imgs = any("/ai_gen_" in u or "/comic_" in u for u in img_urls)
    has_web_imgs = any("/web_" in u or "/sibling_" in u for u in img_urls)

    if has_ai_or_comic_imgs:
        action_tips.append("成文含 AI 生成或原图转漫配图：发文时务必开启平台「AI 辅助生成/含 AI 制作内容」声明，漫图仅作观点示意图使用。")
    elif has_web_imgs:
        action_tips.append("成文含全网检索配图：禁止勾选「独家实拍图片首发」，并留意图片来源规范标注。")
    else:
        action_tips.append("如本文经 AI 辅助改写生成，建议同步勾选平台「AI 辅助创作」标识以符合规范。")

    search_uncertain = (not sim) or sim_status == "uncertain" or bool(sim_error and total_hits == 0 and ext_hits == 0)

    # 严格分级决策
    if hard_veto:
        action_tips.insert(0, "保号建议：发文时务必取消勾选「头条首发 / 声明原创」（直接勾选极易触发“不满足原创要求”扣5分信用分），仅按常规资讯/解读发布。")
        return FirstPublishAdvice(
            verdict="forbid_first_publish",
            label="❌ 严禁勾选「头条首发」（易被判非原创扣5分）",
            allow_first_publish=False,
            risk_level="high",
            headline="不符合头条《首发激励计划》原创+首发双重要求，强行勾选首发大概率扣 5 分信用分。",
            reasons=reasons,
            action_tips=action_tips,
            source_overlap_ratio=overlap_ratio,
            check_scope="头条站内 + 全网新闻 + 本地库 + 原文6-gram重合度与质检门禁" if stage == "post_audit" else "头条站内 + 全网新闻 + 本地库 + 信源属性",
        )

    if search_uncertain:
        reasons.append(f"联网查重未能确认站内/全网先发记录（{sim_error[:60] if sim_error else '检索未就绪'}），无法排除已有先发报道。")
        action_tips.insert(0, "保号建议：未核实全网唯一性且文章经 AI 生成，严禁盲目勾选「头条首发」（防扣 5 分信用分）。")
        return FirstPublishAdvice(
            verdict="unverified",
            label="❓ 查重未闭环 · 严禁勾选首发",
            allow_first_publish=False,
            risk_level="unknown",
            headline="当前联网检索未确认全网唯一性，且 AIGC 成文默认不满足「原创首发」，不建议勾选首发。",
            reasons=reasons,
            action_tips=action_tips,
            source_overlap_ratio=overlap_ratio,
            check_scope="联网查重未完成 + 本地库校验",
        )

    if caution_needed or scene != "topic_commentary":
        if not reasons:
            reasons.append("非独立原创文章或全网已存在同题信息曝光，直接勾选「头条首发」易被系统判定非原创扣分。")
        action_tips.insert(0, "保号建议：不要勾选「头条首发 / 声明原创」，正常发文仍可享基础阅读分成；切勿因一时激励赌 5 分信用分。")
        return FirstPublishAdvice(
            verdict="caution_followup",
            label="⚠️ 不建议勾选首发（仅作常规推荐发文）",
            allow_first_publish=False,
            risk_level="medium",
            headline="基于已有资讯转写整合或站内已有同题，不满足头条「原创首发」标准，建议取消勾选首发。",
            reasons=reasons,
            action_tips=action_tips,
            source_overlap_ratio=overlap_ratio,
            check_scope="头条站内 + 全网新闻 + 本地库 + 原文重合度" if stage == "post_audit" else "头条站内 + 全网新闻 + 本地库",
        )

    # 即使满足低重合度 + 话题点评 + 0 撞车，仍属于 AI 辅助生成的公开热点再评论；直接勾选头条首发仍极易触发“不满足原创要求”扣 5 分！
    reasons.append("头条站内与全网暂未命中高密同题，且属于「话题点评」架构（具备选题差异化窗口）。")
    if overlap_ratio is not None:
        reasons.append(f"正文与输入背景 6-gram 字面重合率仅 {int(round(overlap_ratio * 100))}%（表面未洗稿）。")
    if stage == "post_audit" and audit_passed_gate:
        reasons.append(f"已通过 90 分可读性门禁（{audit_total_score} 分），无违禁词与群体对立风险。")
    reasons.append("【头条原创红线预警】：纯 AI 生成/辅助成文与二手新闻点评汇编，在《首发激励计划》抽查中常被判定“内容不满足原创要求”，直接勾选「头条首发」极易扣 5 分信用分。")

    action_tips.insert(0, "稳妥保号方案（强烈推荐）：不勾选「头条首发」与「声明原创」直接发文拿基础流量分成；勾选「AI 辅助创作」标识零扣分风险。")
    action_tips.append("若确需冲击「头条首发」：请务必先人工大比例重写脱 AI 腔、加入本人实测/亲历故事或一手调研证据，并确认 72 小时内未发其他平台！")
    return FirstPublishAdvice(
        verdict="manual_rewrite_required",
        label="🛡️ 选题未撞车 · 须人工深度改写后才可申首发" if stage == "post_audit" else "🟡 选题窗口尚可 · 成文后勿直接申首发",
        allow_first_publish=False,
        risk_level="medium",
        headline="该选题目前撞车度低，但 AI 生成直出稿件直接勾选「头条首发」仍高概率因“不满足原创”被扣 5 分信用分，须先人工深度原创化重写！",
        reasons=reasons,
        action_tips=action_tips,
        source_overlap_ratio=overlap_ratio,
        check_scope="头条站内 + 全网新闻 + 本地库 + 原文6-gram重合度与原创红线校验" if stage == "post_audit" else "头条站内 + 全网新闻 + 本地库 + 原创红线校验",
    )
