# 智写头条 · AI 文章转写与质检工作台

一款专为自媒体创作者量身定制的爆款图文转写、AI智能插图与双维度门禁质检工具。

部署说明见 [DEPLOYMENT.md](DEPLOYMENT.md)，包含 Windows、Linux systemd 和 Docker Compose 启动方式。

---

## 🌟 核心特性

1. **多源多平台文章解析**：
   - 支持粘贴微信公众号、知乎、网易、百家号等主流平台文章 URL。
   - 内置防盗链图片自动下载与本地转存，彻底解决外部图片裂开问题。
   - 支持纯文本与 Markdown 手动导入兜底。
2. **三档转写质量策略**：
   - **极速轻修**：快速降重，保留原意，适合短讯。
   - **深度重塑**：重构大纲，口语化短段落，适合大众热点。
   - **爆款大师**：深度强化矛盾冲突、黄金前三句悬念开头、情绪价值拉满、结尾设立争议性投票站队。
3. **AI 智能生图与上下文自适应插图**：
   - 解决纯文字文章在头条缺乏推流的痛点。
   - 支持 1 图封面、3 图标准模式与画风设置（新闻纪实摄影、现代写实等）。
   - AI 自动阅读文章冲突高潮，在对应段落后生成并插入图片。
4. **双维度质检看板（核心 90 分门禁）**：
   - **平台合规审查**：广告法极限词（最、第一等）、虚假断言、敏感词自动标红与改写建议。
   - **读者体验 4 维打分**：黄金前三句吸睛度 (30分)、通俗口语与短段节奏 (25分)、情绪价值与矛盾张力 (25分)、结尾评论互动激发 (20分)。
   - **门禁机制**：读者总分必须达到 **90 分以上** 且无违规项方可通关。
5. **一键智能定向修复与自动提分**：
   - **一键改写违规词**：自动将违规词替换为合规地道表述。
   - **一键优化提分至 90+ 分**：将扣分诊断喂给 AI，定向重写弱项段落，重新打分直达爆款标准。
6. **一键复制头条带图富文本**：
   - 包含排版样式和配图，直接在今日头条发文框 `Ctrl + V` 粘贴即可。

---

## 🚀 快速启动

### 方式一：Windows 双击启动（最简便）
直接双击项目根目录下的 **`start.bat`** 即可自动运行并打开浏览器！

### 方式二：命令行启动
```bash
# 1. 进入项目目录
cd D:\AiProject\article-rewriter

# 2. 运行 Python 启动脚本
venv\Scripts\python run.py
```
启动后在浏览器打开：`http://127.0.0.1:8000`

---

## ⚙️ 中转站与 API 配置

首次使用请在页面右上角点击 **【API / 中转站配置】**：
- **Base URL**：填入您的中转站地址（例如 `https://api.openai-proxy.com/v1` 或 OneAPI/NewAPI 地址）。
- **API Key**：填入您的 API 密钥（`sk-...`）。
- **文本模型**：例如 `deepseek-chat`, `gpt-4o`, `claude-3-5-sonnet` 等。
- **生图模型**：例如 `dall-e-3`, `flux-schnell` 等。
- 点击“保存配置”，配置将持久化保存在 `storage/config.json` 中。

---

## 📁 目录结构

```
article-rewriter/
├── run.py                    # Windows 一键启动程序
├── start.bat                 # Windows 双击启动批处理
├── requirements.txt          # Python 依赖清单
├── Dockerfile                # 容器镜像构建文件
├── compose.yaml              # Docker Compose 编排配置
├── DEPLOYMENT.md             # Windows / systemd / Docker 部署指南
├── frontend/
│   ├── index.html            # 创作工作台主界面 (/)
│   ├── official_watch.html   # 官网文章转写与队列管理 (/official-watch)
│   └── favicon.svg           # 站点兜底图标
├── backend/
│   └── app/
│       ├── main.py           # FastAPI 接口、静态挂载与后台定时任务
│       ├── config.py         # 应用配置与持久化 (storage/config.json)
│       ├── schemas.py        # Pydantic 请求/响应模型定义
│       └── services/
│           ├── llm_client.py         # OpenAI 兼容文本与生图客户端
│           ├── scraper.py            # 多源抓取、头条直连、防盗链转存与官媒识别
│           ├── similarity_checker.py # 转写前同题/首发时效与历史查重预检
│           ├── rewriter.py           # 时政转写 / 资讯科普 / 话题点评 / 微头条引擎
│           ├── auditor.py            # 合规审查 + 4 维 90 分门禁 + 一键提分修复
│           ├── image_generator.py    # 官媒/全网实拍搜图、视觉核验与 AI 补齐插图
│           ├── title_utils.py        # 标题清理与字数规范化工具
│           ├── hotspot.py            # 多平台热榜/热文聚合与定时早报推送
│           └── official_watch.py     # 官网快讯巡检、热榜语义匹配与自动队列
└── storage/                  # 运行时数据目录（不纳入 Git）
    ├── config.json           # API 配置与策略偏好
    └── images/               # 本地缓存与 AI 生成配图
```
