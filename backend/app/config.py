import json
import os
from pathlib import Path
from pydantic import BaseModel, Field
from typing import Optional

# 存储目录
BASE_DIR = Path(__file__).resolve().parent.parent.parent
STORAGE_DIR = BASE_DIR / "storage"
CONFIG_FILE = STORAGE_DIR / "config.json"
IMAGES_DIR = STORAGE_DIR / "images"

STORAGE_DIR.mkdir(parents=True, exist_ok=True)
IMAGES_DIR.mkdir(parents=True, exist_ok=True)


class AppConfig(BaseModel):
    # 文本与主中转站配置
    base_url: str = Field(default="https://api.openai.com/v1", description="文本/主中转站 Base URL")
    api_key: str = Field(default="", description="文本/主 API Key")
    text_model: str = Field(default="deepseek-chat", description="文本推理模型")

    # 生图独立配置（可选，留空则自动复用主配置）
    use_separate_image_config: bool = Field(default=False, description="是否使用独立的生图Key与地址")
    image_base_url: Optional[str] = Field(default="", description="生图独立 Base URL")
    image_api_key: Optional[str] = Field(default="", description="生图独立 API Key")
    image_model: str = Field(default="dall-e-3", description="生图模型")

    # 创作策略偏好
    account_persona: str = Field(default="yunbian_hardtech", description="账号人设赛道: yunbian_hardtech(云边拾字·硬核科技基建), general(通用平衡)")
    quality_tier: str = Field(default="master", description="转写质量档位: speed, deep, master")
    ai_image_enabled: bool = Field(default=True, description="是否开启AI生图")
    image_mode: str = Field(default="3", description="配图模式: 1, 3, inline")
    image_style: str = Field(default="photo", description="生图画风: photo, real, illustration, comic")
    image_source_preference: str = Field(default="web_first", description="配图来源偏好: web_first, web_only, ai_only")
    convert_source_to_comic: bool = Field(default=False, description="是否将原文配图转为漫画图")


def load_config() -> AppConfig:
    if CONFIG_FILE.exists():
        try:
            with open(CONFIG_FILE, "r", encoding="utf-8") as f:
                data = json.load(f)
                return AppConfig(**data)
        except Exception as e:
            print(f"Error loading config, using defaults: {e}")
    return AppConfig()


def save_config(cfg: AppConfig) -> AppConfig:
    with open(CONFIG_FILE, "w", encoding="utf-8") as f:
        json.dump(cfg.model_dump(), f, ensure_ascii=False, indent=2)
    return cfg
