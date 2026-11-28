# -*- coding: utf-8 -*-
"""LLM 配置唯一入口（文本 / 视觉共用同一份密钥）。

唯一配置来源：``server/ai_worker/.env``（或由 supervisor / 进程环境注入同名变量）。
业务模块一律不要再 ``os.getenv('DASHSCOPE_API_KEY')``，也不要硬编码 dashscope 的
base_url / 默认模型——换供应商、换 Key 只改这一处。

对外接口（签名稳定，供 server / worker / bidcrawl 共用）：
  text_config() / vision_config()  -> dict(provider, base_url, api_key, model, has_key)
  has_text_key() / has_vision_key()-> bool
  resolve(provider=None, vision=False) -> (base_url, api_key, model)
  mask_secrets(text, extra=(), limit=None) -> str
"""
from __future__ import annotations

import os
from dataclasses import dataclass
from pathlib import Path

try:
    from dotenv import load_dotenv
except ImportError:                                  # pragma: no cover
    load_dotenv = None

# 全项目唯一 .env 路径；进程环境（supervisor / KMS）优先于文件。
ENV_PATH = Path(__file__).resolve().parent / 'ai_worker' / '.env'
if load_dotenv is not None and ENV_PATH.exists():
    load_dotenv(ENV_PATH, override=False)

# 所有可能的密钥变量名只在本模块登记一次；脱敏清单也只从此处取。
SECRET_ENVS = ('LLM_API_KEY', 'DASHSCOPE_API_KEY', 'DEEPSEEK_API_KEY',
               'OPENAI_API_KEY', 'WORKBUDDY_API_KEY', 'LLM_VISION_API_KEY')


@dataclass(frozen=True)
class ProviderSpec:
    label: str
    base_url: str
    api_key_env: str
    default_text_model: str
    default_vision_model: str | None
    supports_vision: bool
    note: str = ''


PROVIDERS = {
    'dashscope': ProviderSpec(
        '阿里云百炼 / 通义千问',
        'https://dashscope.aliyuncs.com/compatible-mode/v1',
        'DASHSCOPE_API_KEY', 'qwen-plus', 'qwen3-vl-plus', True),
    'deepseek': ProviderSpec(
        'DeepSeek（纯文本，无视觉）',
        'https://api.deepseek.com/v1',
        'DEEPSEEK_API_KEY', 'deepseek-chat', None, False,
        'DeepSeek 无视觉模型；视觉需另设 LLM_VISION_PROVIDER=dashscope'),
    'openai': ProviderSpec(
        'OpenAI', 'https://api.openai.com/v1',
        'OPENAI_API_KEY', 'gpt-4o', 'gpt-4o', True),
    'workbuddy': ProviderSpec(
        'WorkBuddy / 自定义 OpenAI 兼容网关', '',
        'WORKBUDDY_API_KEY', '', None, False,
        '需显式设置 LLM_BASE_URL / LLM_TEXT_MODEL'),
}


def provider(kind: str = 'text') -> str:
    if kind == 'vision':
        return os.getenv('LLM_VISION_PROVIDER') or os.getenv('LLM_PROVIDER', 'dashscope')
    return os.getenv('LLM_PROVIDER', 'dashscope')


def _spec(name: str | None) -> ProviderSpec:
    key = (name or 'dashscope').strip().lower()
    if key in PROVIDERS:
        return PROVIDERS[key]
    # 未知名称视为 custom：全部从显式 env 读取
    return ProviderSpec(key or 'custom', '', 'LLM_API_KEY', '', None, False)


def resolve(provider_name: str | None = None, *, vision: bool = False) -> tuple[str, str, str]:
    """统一解析 (base_url, api_key, model)；显式 *_BASE_URL/*_API_KEY/*_MODEL 优先。"""
    spec = _spec(provider_name or provider('vision' if vision else 'text'))
    if vision:
        base = os.getenv('LLM_VISION_BASE_URL') or spec.base_url
        key = os.getenv('LLM_VISION_API_KEY') or os.getenv(spec.api_key_env) or ''
        model = os.getenv('LLM_VISION_MODEL') or spec.default_vision_model or ''
    else:
        # DASHSCOPE_BASE_URL 是历史兼容变量：只在 dashscope 供应商下生效。
        # 否则切到 deepseek 时会拿 deepseek 的 Key 去请求 dashscope 地址。
        legacy_base = os.getenv('DASHSCOPE_BASE_URL') if spec is PROVIDERS['dashscope'] else ''
        base = os.getenv('LLM_BASE_URL') or legacy_base or spec.base_url
        key = os.getenv('LLM_API_KEY') or os.getenv(spec.api_key_env) or ''
        model = os.getenv('LLM_TEXT_MODEL') or spec.default_text_model or ''
    return base, key, model


def text_config() -> dict:
    base, key, model = resolve(vision=False)
    return {'provider': provider('text'), 'base_url': base,
            'api_key': key, 'model': model, 'has_key': bool(key)}


def vision_config() -> dict:
    base, key, model = resolve(vision=True)
    return {'provider': provider('vision'), 'base_url': base,
            'api_key': key, 'model': model,
            'has_key': bool(key) and bool(model)}


def has_text_key() -> bool:
    return bool(text_config()['api_key'])


def has_vision_key() -> bool:
    return vision_config()['has_key']


def secret_values(extra=()) -> tuple:
    """所有需要打码的密钥值；extra 可带 PG 密码、Redis 密码等非 LLM 密钥。"""
    vals = [os.environ.get(k, '') for k in SECRET_ENVS] + list(extra or ())
    return tuple(v for v in vals if v and len(v) > 4)


def mask_secrets(msg, extra=(), limit=None) -> str:
    """日志/前端提示统一脱敏，避免各模块各自维护一份密钥清单。"""
    s = str(msg or '')
    for val in secret_values(extra):
        s = s.replace(val, '***')
    return s[:limit] if limit else s
