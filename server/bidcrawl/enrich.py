# -*- coding: utf-8 -*-
"""公告正文 / 招标文件文本 → 投标管理台账字段（「完善项目信息」用）。

与采集报名共用的两件事：
  1. detail_ai 的 LLM 抽取 + 正则兜底（配置中心别名也在其中）；
  2. enroll.to_project 的 51 字段映射（金额、时间、省份/行业/招标方式推断）。

差别在于：报名允许写几个「公告里不一定有」的默认值（待开标 / 未缴等），
而「完善项目信息」是往**已有项目**里回填，绝不能凭空把人工填过的值冲掉。
所以这里只返回「原文里确实抽到了依据」的字段，交给前端/接口按勾选覆盖。
"""
from __future__ import annotations

import re

from . import detail_ai, enroll

# 台账字段 ← 抽取字段。只有右侧来源在正文里抽到了非空值，才允许回填左侧。
# 未在表里的字段（我方报价、保证金、人员分工、标书进度、开销等）一律不自动填。
FIELD_SOURCES = {
    'projectName': ('project_name',),
    'bidNo':       ('bid_no',),
    'agency':      ('agency',),
    'owner':       ('buyer',),
    'region':      ('region',),
    'province':    ('region', 'buyer'),
    'method':      ('notice_type',),
    'projType':    ('scope',),
    'industry':    ('buyer',),
    'winnerCount': ('bidder_limit',),
    'deadline':    ('deadline', 'doc_get_end', 'open_at'),
    'openTime':    ('open_at', 'deadline'),
    'openAddr':    ('bid_place',),
    'budget':      ('budget',),
    'remark':      ('scope', 'fee_note', 'project_period', 'contact'),
}

MAX_TEXT = 40000

#  detail_ai 的内置正则只覆盖金额/时间/编号等；下面几个是「完善项目信息」特有的
#  高频字段，模型不可用时也能靠它们填出来（writable 字段仍由用户勾选决定）。
LOCAL_REGEX = {
    'project_name': r'(?:项目名称|项目全称)[：:]\s*([^\n，。；]{4,80})',
    'buyer': r'(?:采购人|招标人|采购单位|建设单位|需求单位)[：:]\s*([^\n，。；]{2,40})',
    'agency': r'(?:招标代理机构|采购代理机构|代理机构)[：:]\s*([^\n，。；]{2,40})',
    'bid_place': r'(?:开标地点|递交地点|开标及递交地点)[：:]\s*([^\n，。；]{2,60})',
    'notice_type': r'(公开招标|邀请招标|竞争性磋商|竞争性谈判|单一来源|框架入围|询价)',
    'region': r'(?:项目所在地|项目地点|建设地点|项目实施地点)[：:]\s*([^\n，。；]{2,30})',
}


def _source_value(parsed: dict, title: str, keys) -> str:
    for k in keys or ():
        v = parsed.get(k)
        if k == 'project_name' and not v:
            v = title
        if isinstance(v, str) and v.strip():
            return v.strip()
    return ''


def _extract(title: str, text: str, platform_id: str) -> tuple[dict, str, str, str, list]:
    """返回 (parsed, source, model, error, regex_filled)。绝不抛异常。"""
    source, model, error, parsed = 'llm', detail_ai._model_name(), '', {}
    try:
        parsed, model = detail_ai.call_llm(title, text, fields=list(detail_ai.ALL_FIELDS))
    except Exception as e:
        error = '%s: %s' % (type(e).__name__, detail_ai._safe_error(e))
        parsed = {}
        source = 'fallback'
    try:
        regex = detail_ai.regex_fallback(text, None, platform_id)
    except Exception:
        regex = {}
    # LLM 偶发漏字段时用正则补齐；已有结果不被正则覆盖（LLM 语义更准）
    filled = []
    for k, v in regex.items():
        if v and not parsed.get(k):
            parsed[k] = v
            filled.append(k)
    for k, pat in LOCAL_REGEX.items():
        try:
            m = re.search(pat, text, re.M)
        except re.error:
            continue
        v = (m.group(1) if m and m.lastindex else (m.group(0) if m else '')).strip()
        if v and not parsed.get(k):
            parsed[k] = v[:600]
            filled.append(k)
    if not parsed and regex:
        source = 'fallback'
    return parsed, source, model, error, filled


def parse_notice_text(text: str, *, title: str = '', platform_id: str = '') -> dict:
    """把一段公告正文解析成台账字段。

    返回 ``{'fields': {台账key: 值}, 'meta': {...}}``。
    fields 只包含有原文依据且非空的值；调用方按勾选决定实际覆盖哪些字段。
    """
    raw = re.sub(r'[ \t]+\n', '\n', str(text or ''))[:MAX_TEXT]
    ttl = str(title or '').strip()[:200]
    if not raw.strip():
        return {'fields': {}, 'meta': {'source': 'empty', 'chars': 0,
                                       'error': '没有可解析的正文'}}

    parsed, source, model, error, filled = _extract(ttl, raw, platform_id)
    # 中文「09点30分」先归一，否则 enroll._dt 会把时分丢掉
    parsed = {k: (detail_ai.cn_dt_to_iso(v) if k in
                  ('deadline', 'doc_get_start', 'doc_get_end', 'open_at') else v)
              for k, v in parsed.items()}

    detail = {}
    for k in detail_ai.EXTRA_FIELDS:
        if parsed.get(k):
            detail[k] = parsed[k]
    # to_project 的 pick() 会依次查 detail 顶层 → detail.ai；
    # 标准字段（budget/buyer/region/open_at…）必须放进 ai 才能被取到。
    detail['ai'] = dict(parsed)
    item = {
        'title': ttl or str(parsed.get('project_name') or ''),
        'detail': detail,
        'platform_id': platform_id,
    }
    for k in detail_ai.STANDARD_FIELDS:
        if parsed.get(k):
            item[k] = parsed[k]
    projected = enroll.to_project(item)

    fields = {}
    for fk, srcs in FIELD_SOURCES.items():
        if not _source_value(parsed, item['title'], srcs):
            continue
        v = projected.get(fk)
        if v is None or str(v).strip() == '':
            continue
        if fk == 'winnerCount':
            m = re.search(r'\d+', str(v))
            v = m.group(0) if m else ''
        if str(v).strip():
            fields[fk] = str(v).strip()

    return {
        'fields': fields,
        'meta': {
            'source': source,
            'model': model,
            'error': error,
            'regex_filled': filled,
            'chars': len(raw),
            'hit_fields': len(fields),
        },
    }
