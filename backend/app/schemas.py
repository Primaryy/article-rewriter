from pydantic import BaseModel, Field
from typing import List, Optional, Dict, Any, Literal


class TopicResolveRequest(BaseModel):
    title: str
    platform_name: str = ""
    rank: int = 0
    hot_value: str = ""
    abstract: str = ""


class TopicResolveResponse(BaseModel):
    success: bool
    title: str
    content: str
    images: List[str] = []
    evidence_sources: List[Dict[str, str]] = []
    official_hits: int = 0
    news_hits: int = 0
    has_rich_facts: bool = False
    error: Optional[str] = None


class ParseRequest(BaseModel):
    url: Optional[str] = Field(None, description="要解析的文章链接")
    raw_title: Optional[str] = Field(None, description="手动输入的标题")
    raw_content: Optional[str] = Field(None, description="手动输入的正文")


class ParseResponse(BaseModel):
    success: bool
    title: str
    content: str
    word_count: int
    image_count: int
    images: List[str] = []
    source_url: Optional[str] = None
    is_official: bool = False  # 是否自动识别为官方/时政权威文稿
    detected_source: Optional[str] = None  # 自动识别的官方信源（如新华社、人民日报）
    official_reason: Optional[str] = None  # 识别依据说明
    error: Optional[str] = None


class ExecutionLogItem(BaseModel):
    timestamp: str = ""
    stage: str = "general"  # parse, scene, rewrite, audit, gate, image, complete
    level: str = "info"     # info, success, warning, error
    title: str = ""
    message: str = ""
    details: Optional[str] = None


class RewriteRequest(BaseModel):
    title: str
    content: str
    source_title: Optional[str] = None
    source_content: Optional[str] = None
    source_url: Optional[str] = None
    content_type: Literal["article", "micro_headline"] = Field("article", description="发布内容类型：article 或 micro_headline")
    # 场景分类：political_authoritative（时政权威文稿）/ general_info（普通资讯/科技科普）/ topic_commentary（话题点评与时评观点）
    scene: str = Field("political_authoritative", description="场景：political_authoritative, general_info 或 topic_commentary")
    commentary_angle: Literal["balanced", "livelihood", "industry", "constructive"] = Field("balanced", description="话题点评视角：balanced, livelihood, industry, constructive")
    commentary_stance: Literal["neutral", "mild_critique", "constructive_appeal", "supportive"] = Field("neutral", description="点评立场倾向：neutral, mild_critique, constructive_appeal, supportive")
    target_audience: Literal["general", "office_workers", "families", "students", "industry_pros"] = Field("general", description="受众定位")
    commentary_platform: Literal["auto", "toutiao", "wechat", "weibo", "xiaohongshu", "douyin", "zhihu"] = Field("auto", description="点评目标平台风格")
    # 标题模式：steady（稳妥权威陈述）/ moderate（温和信息流设问）/ traffic（流量悬念，附风险提示）
    title_mode: str = Field("steady", description="标题模式：steady, moderate, traffic")
    quality_tier: str = Field("master", description="speed, deep, master")
    account_persona: Literal["yunbian_hardtech", "general"] = Field("yunbian_hardtech", description="账号人设赛道")
    source_name: Optional[str] = Field(None, description="已验证的信源媒体名称，如新华社、人民日报")
    include_source_note: bool = Field(False, description="是否在文末附带信源声明与改写提示")
    safe_interaction: bool = True  # 是否使用温和开放式互动，禁用二元对立站队
    generate_images: bool = Field(True, description="是否需要AI生图")
    image_mode: str = Field("3", description="1, 3, inline")
    image_style: str = Field("photo", description="photo, real, illustration, comic")
    image_source_preference: str = Field("web_first", description="web_first (优先全网/原文找图，不足AI补齐), web_only (仅全网/原文真实图，0消耗Token), ai_only (纯AI生图)")
    convert_source_to_comic: bool = Field(False, description="是否将原文配图转为漫画图")
    fallback_cached_images: List[str] = Field(default=[], description="原文已缓存的本地图片，生图异常时智能保底插图")
    abort_on_duplicate: bool = Field(False, description="转写前若发现头条平台已有高重复或过时稿件，是否自动中止以节省 Token")


class SimilarityCheckRequest(BaseModel):
    title: str
    content: str = ""
    source_url: Optional[str] = None
    scene: str = "general_info"
    content_type: Literal["article", "micro_headline"] = "article"


class PlatformMatchItem(BaseModel):
    title: str
    source: str = ""
    datetime: str = ""
    read_count: int = 0
    comment_count: int = 0
    similarity: float = 0.0
    url: str = ""
    is_official: bool = False
    match_origin: str = "toutiao_platform"  # toutiao_platform | external_news | local_history


class FirstPublishAdvice(BaseModel):
    verdict: Literal[
        "manual_rewrite_required",
        "caution_followup",
        "forbid_first_publish",
        "unverified",
        "allow_commentary_first",
    ] = "forbid_first_publish"
    label: str = "❌ 严禁勾选「头条首发」（易扣5分信用分）"
    allow_first_publish: bool = False
    risk_level: Literal["low", "medium", "high", "unknown"] = "high"
    headline: str = ""
    reasons: List[str] = []
    action_tips: List[str] = []
    source_overlap_ratio: Optional[float] = None
    check_scope: str = ""


class SimilarityCheckResponse(BaseModel):
    success: bool
    status: Literal["fresh", "crowded", "stale", "uncertain"] = "fresh"
    risk_label: str = ""
    summary: str = ""
    recommendation: str = ""
    total_hits: int = 0
    high_sim_count: int = 0
    self_media_high_sim_count: int = 0
    local_duplicate_count: int = 0
    external_hits: int = 0
    earliest_pub_time: str = ""
    matches: List[PlatformMatchItem] = []
    first_publish_advice: Optional[FirstPublishAdvice] = None
    error: Optional[str] = None


class GeneratedImage(BaseModel):
    paragraph_index: int
    image_url: str
    caption: str
    prompt: str


class ScoreDimension(BaseModel):
    name: str
    score: int
    max_score: int
    advice: str


class ViolationItem(BaseModel):
    type: str  # 广告法极限词 / 时政夸大词 / 虚假承诺 / 敏感词
    word: str
    paragraph_index: Optional[int] = None
    reason: str
    replacement_suggestion: str


class AuditResponse(BaseModel):
    success: bool
    total_score: int
    passed_gate: bool  # 是否 >= 90 且 0 违规
    # 专项合规指示器
    quote_integrity: bool = True  # 直接引语是否原样保留无篡改
    no_binary_opposition: bool = True  # 是否无制造对立与带节奏站队
    political_risk_free: bool = True  # 是否无时政高危夸大词（如变天、洗牌等）
    source_note_attached: bool = True  # 是否已标注官方信源
    dimensions: List[ScoreDimension] = []
    diagnosis: List[str] = []
    violations: List[ViolationItem] = []
    first_publish_advice: Optional[FirstPublishAdvice] = None
    error: Optional[str] = None


class RewriteResponse(BaseModel):
    success: bool
    titles: List[str] = []
    selected_title: str = ""
    content_type: Literal["article", "micro_headline"] = "article"
    content: str = ""
    summary: str = ""  # 头条发文摘要 (50-100字)
    tags: List[str] = []  # 头条推荐中性标签 (3-5个)
    source_note: str = ""  # 官方信源尾注声明
    commentary_kit: Optional[Dict[str, Any]] = None  # 话题点评策划锦囊（选题分析/金句备选/风险提示）
    images: List[GeneratedImage] = []
    word_count: int = 0
    read_time_minutes: int = 0
    audit_result: Optional[AuditResponse] = None  # 内部质检闭环打分与诊断
    logs: List[ExecutionLogItem] = []  # 全流程可溯源执行步骤日志
    error: Optional[str] = None


class FixRequest(BaseModel):
    title: str
    content: str
    source_title: Optional[str] = None
    source_content: Optional[str] = None
    source_url: Optional[str] = None
    scene: str = "political_authoritative"
    quality_tier: str = Field("master", description="speed, deep, master")
    account_persona: Literal["yunbian_hardtech", "general"] = Field("yunbian_hardtech", description="账号人设赛道")
    include_source_note: bool = False
    commentary_angle: Literal["balanced", "livelihood", "industry", "constructive"] = "balanced"
    commentary_stance: Literal["neutral", "mild_critique", "constructive_appeal", "supportive"] = "neutral"
    target_audience: Literal["general", "office_workers", "families", "students", "industry_pros"] = "general"
    commentary_platform: Literal["auto", "toutiao", "wechat", "weibo", "xiaohongshu", "douyin", "zhihu"] = "auto"
    content_type: Literal["article", "micro_headline"] = "article"
    fix_type: str = Field("all", description="violations, boost, or all")
    violations: Optional[List[ViolationItem]] = None
    diagnosis: Optional[List[str]] = None


class FixResponse(BaseModel):
    success: bool
    title: str
    content: str
    summary: str = ""
    tags: List[str] = []
    audit_result: Optional[AuditResponse] = None
    logs: List[ExecutionLogItem] = []
    error: Optional[str] = None


class InsertImagesRequest(BaseModel):
    title: str
    content: str
    source_title: Optional[str] = None
    source_content: Optional[str] = None
    scene: str = "political_authoritative"
    image_mode: str = Field("3", description="1, 3, inline")
    image_style: str = Field("photo", description="photo, real, illustration, comic")
    image_source_preference: str = Field("web_first", description="web_first, web_only, ai_only")
    convert_source_to_comic: bool = Field(False, description="是否将原文配图转为漫画图")
    fallback_cached_images: List[str] = Field(default=[])
    replace_existing: bool = True


class InsertImagesResponse(BaseModel):
    success: bool
    content: str
    images: List[GeneratedImage] = []
    logs: List[ExecutionLogItem] = []
    error: Optional[str] = None


class PlatformOption(BaseModel):
    id: str
    name: str
    icon: str
    count: int = 0


class HotspotItem(BaseModel):
    id: str
    title: str
    source: str = "今日头条"
    platform: str = "toutiao"  # toutiao, zhihu, weibo, baidu, weixin, 36kr, huxiu, qqnews, bilibili, douyin
    platform_name: str = "今日头条"
    platform_icon: str = "🔴"
    rank: int = 1
    category: str = "news_hot"
    category_label: str = "热门"
    hot_value: str = ""
    comments_count: int = 0
    likes_count: int = 0
    read_count_est: str = ""
    abstract: str = ""
    article_url: str = ""
    cover_image: Optional[str] = None
    is_official: bool = False
    official_reason: Optional[str] = None
    badge_type: str = "hot"
    content_type: str = "article"  # "article" (长图文文章) or "video" (视频/视频事件)
    is_video: bool = False  # 是否为视频或视频话题
    created_at: str = ""
    published_at: str = ""
    published_ts: int = 0


class HotspotListResponse(BaseModel):
    success: bool
    total: int
    updated_at: str
    only_articles: bool = True
    platforms: List[PlatformOption] = []
    categories: List[str] = []
    items: List[HotspotItem] = []
    error: Optional[str] = None


class HotspotConfig(BaseModel):
    enabled: bool = True
    daily_time: str = "08:30"
    only_articles: bool = True  # 严格仅推图文文章，杜绝视频
    auto_push_webhook: bool = False
    webhook_url: str = ""
    min_comments: int = 10
    categories: List[str] = ["news_hot", "news_tech", "news_finance", "news_entertainment"]
    last_push_date: Optional[str] = None


class PushLogItem(BaseModel):
    id: str
    pushed_at: str
    title: str
    item_count: int
    summary: str
    top_titles: List[str] = []


class ChatLinkItem(BaseModel):
    title: str
    url: str
    source: str = ""
    published_at: str = ""
    snippet: str = ""
    is_official: bool = False


ThinkingDepth = Literal["off", "balanced", "deep"]


class ChatMessage(BaseModel):
    id: str
    role: Literal["user", "assistant"]
    content: str
    reasoning: str = ""
    thinking_depth: ThinkingDepth = "balanced"
    thinking_duration_ms: int = 0
    model_used: str = ""
    created_at: str
    links: List[ChatLinkItem] = []
    search_query: str = ""


class ChatSessionSummary(BaseModel):
    id: str
    title: str = "新对话"
    persona: Literal["yunbian_hardtech", "general"] = "yunbian_hardtech"
    pinned: bool = False
    created_at: str = ""
    updated_at: str = ""
    message_count: int = 0
    last_message_preview: str = ""


class ChatSessionDetail(ChatSessionSummary):
    messages: List[ChatMessage] = []


class CreateChatSessionRequest(BaseModel):
    title: Optional[str] = None
    persona: Literal["yunbian_hardtech", "general"] = "yunbian_hardtech"


class UpdateChatSessionRequest(BaseModel):
    title: Optional[str] = None
    persona: Optional[Literal["yunbian_hardtech", "general"]] = None
    pinned: Optional[bool] = None


class ChatWorkbenchContext(BaseModel):
    title: str = ""
    content: str = ""
    source_url: str = ""
    rewritten_title: str = ""
    rewritten_content: str = ""
    scene: str = ""
    is_official: bool = False


class ChatSendRequest(BaseModel):
    message: str
    enable_web_search: Optional[bool] = None
    search_query: Optional[str] = None
    thinking_depth: ThinkingDepth = "balanced"
    model: Optional[str] = None
    truncate_from_index: Optional[int] = Field(default=None, ge=0)
    workbench_context: Optional[ChatWorkbenchContext] = None


class ChatSearchLinksRequest(BaseModel):
    query: str
    limit: int = Field(8, ge=1, le=20)


class ChatSendResponse(BaseModel):
    success: bool
    session: Optional[ChatSessionDetail] = None
    reply_message: Optional[ChatMessage] = None
    searched_links: List[ChatLinkItem] = []
    error: Optional[str] = None

