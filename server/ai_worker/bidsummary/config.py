"""开标汇总配置：业务参数集中在这里。

模型密钥 / 供应商 / base_url / 默认模型统一由 ``server/llm_config.py`` 提供；
本文件不再自带一份 provider 表，也不再单独 load_dotenv，避免两处配置互相打架。
"""
from __future__ import annotations

import os
import sys
from dataclasses import dataclass, field
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent

# bidsummary 既可作为 server.ai_worker.bidsummary 导入，也可能被直接加进 sys.path
# 当顶层包使用；两种情况都要能找到项目根下的统一配置模块。
_PROJECT_ROOT = Path(__file__).resolve().parents[3]
if str(_PROJECT_ROOT) not in sys.path:
    sys.path.append(str(_PROJECT_ROOT))
from server import llm_config                                   # noqa: E402

ProviderSpec = llm_config.ProviderSpec
PROVIDERS = llm_config.PROVIDERS
_resolve = llm_config.resolve


def _i(name: str, default: int) -> int:
    try:
        return int(os.getenv(name, default))
    except ValueError:
        return default


def _f(name: str, default: float) -> float:
    try:
        return float(os.getenv(name, default))
    except ValueError:
        return default


@dataclass
class Config:
    # ---- 模型供应商（切换只需改这两个 env）----
    text_provider: str = field(default_factory=lambda: llm_config.provider('text'))
    vision_provider: str | None = field(default_factory=lambda: os.getenv("LLM_VISION_PROVIDER"))

    # 解析后的连接参数（__post_init__ 填充）
    text_base_url: str = ""
    text_api_key: str = ""
    text_model: str = "qwen-plus"
    vision_base_url: str = ""
    vision_api_key: str = ""
    vision_model: str = ""
    vision_available: bool = False

    # ---- 扫描限制 ----
    max_depth: int = 5              # 目录递归深度
    max_files: int = 500            # 单任务文件数上限
    max_file_mb: int = 200          # 单文件大小上限
    archive_depth: int = 2          # 压缩包递归解压层数

    # ---- 抽取 ----
    snippet_window: int = 1200      # 关键词命中点前后各取多少字符
    max_chars_per_bidder: int = 24000   # 单个投标人喂给模型的最大字符数
    max_chars_project: int = 24000      # 项目级上下文最大字符数
    max_pages_scan: int = 40        # 单份 PDF 最多走视觉模型的页数（防烧钱）
    scan_page_dpi: int = 200        # 扫描页渲染 DPI（parsers.py 视觉识别用）
    scan_concurrency: int = 4       # 扫描页视觉识别并发数（逐页串行会把任务拖成假死）
    concurrency: int = 6            # 投标人并发数
    temperature: float = 0.0
    request_timeout: int = 180

    # ---- 置信度阈值 ----
    green: float = 0.85
    yellow: float = 0.60

    # ---- 输出 ----
    output_dir: Path = ROOT / "output"
    temp_dir: Path = ROOT / ".cache" / "extracted"

    def __post_init__(self):
        tb, tk, tm = _resolve(self.text_provider, vision=False)
        self.text_base_url, self.text_api_key, self.text_model = tb, tk, tm
        vb, vk, vm = _resolve(self.vision_provider or self.text_provider, vision=True)
        self.vision_base_url, self.vision_api_key, self.vision_model = vb, vk, vm
        self.vision_available = bool(vm)

    def model_info(self) -> dict:
        return {
            "text_provider": self.text_provider,
            "text_model": self.text_model,
            "vision_provider": self.vision_provider or self.text_provider,
            "vision_model": self.vision_model or None,
            "vision_available": self.vision_available,
        }

    def ensure_dirs(self) -> None:
        self.output_dir.mkdir(parents=True, exist_ok=True)
        self.temp_dir.mkdir(parents=True, exist_ok=True)


CONFIG = Config()
