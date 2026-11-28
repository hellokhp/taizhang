# -*- coding: utf-8 -*-
"""「完善项目信息」的上传文件即时解析。

文件归属策略：**一次性的，解析完就弃**。
  · 上传内容只写进系统临时目录（TemporaryDirectory 退出即整目录删除）；
  · 单文件解析完立刻 unlink；
  · 不进文件存储、不进数据库、不生成可下载链接；
  · 只把抽出来的纯文本返回给解析函数，再由用户决定是否回填字段。

刻意不依赖 bidsummary.parsers：那套需要 tenacity / python-docx / openpyxl /
pdfplumber 等一长串包，而 API 进程未必装齐。这里只用标准库 + 环境里已有的
pypdf / openai，保证「上传即解析」在 API 进程里真的跑得起来。
"""
from __future__ import annotations

import base64
import csv
import os
import re
import subprocess
import tempfile
import xml.etree.ElementTree as ET
import zipfile
from pathlib import Path

from . import llm_config

ALLOWED_EXT = {'.pdf', '.doc', '.docx', '.xls', '.xlsx', '.xlsm',
               '.csv', '.txt', '.md', '.png', '.jpg', '.jpeg'}
MAX_FILE_BYTES = 20 * 1024 * 1024
MAX_TOTAL_BYTES = 60 * 1024 * 1024
MAX_FILES = 10
W_NS = {'w': 'http://schemas.openxmlformats.org/wordprocessingml/2006/main'}
X_NS = {'m': 'http://schemas.openxmlformats.org/spreadsheetml/2006/main'}


def _safe_error(e) -> str:
    """模型异常可能带 Key；脱敏清单统一由 llm_config 维护。"""
    return llm_config.mask_secrets(e, limit=200)


def _plain_text(path: Path) -> str:
    for enc in ('utf-8-sig', 'gbk', 'utf-16', 'latin-1'):
        try:
            return path.read_text(encoding=enc)
        except Exception:
            continue
    return ''


def _csv_text(path: Path) -> str:
    for enc in ('utf-8-sig', 'gbk', 'utf-8'):
        try:
            with path.open('r', encoding=enc, errors='ignore', newline='') as f:
                rows = [r for r in csv.reader(f)]
            break
        except Exception:
            rows = []
    return '\n'.join(' | '.join(str(c or '').strip() for c in row)
                     for row in rows[:300] if any(c for c in row))


def _docx_text(path: Path) -> str:
    """Word 正文/表格 → 纯文本；用标准库解 OOXML，零第三方依赖。"""
    with zipfile.ZipFile(path) as z:
        root = ET.fromstring(z.read('word/document.xml'))
    out = []
    for p in root.findall('.//w:p', W_NS):
        s = ''.join(t.text or '' for t in p.findall('.//w:t', W_NS)).strip()
        if s:
            out.append(s)
    return '\n'.join(out)


def _xlsx_text(path: Path) -> str:
    """Excel → 管道分隔表格（合并单元格值只取原始单元格，够字段抽取用）。"""
    with zipfile.ZipFile(path) as z:
        names = z.namelist()
        shared = []
        if 'xl/sharedStrings.xml' in names:
            root = ET.fromstring(z.read('xl/sharedStrings.xml'))
            for si in root.findall('m:si', X_NS):
                shared.append(''.join(t.text or '' for t in si.findall('.//m:t', X_NS)))
        out = []
        for sh in [n for n in names if re.match(r'xl/worksheets/sheet\d+\.xml$', n)][:10]:
            root = ET.fromstring(z.read(sh))
            for row in root.findall('.//m:row', X_NS):
                cells = []
                for c in row.findall('m:c', X_NS):
                    typ = c.get('t') or ''
                    v = c.find('m:v', X_NS)
                    val = '' if v is None else (v.text or '')
                    if typ == 's' and val.isdigit():
                        i = int(val)
                        val = shared[i] if i < len(shared) else ''
                    elif typ == 'inlineStr':
                        val = ''.join(t.text or '' for t in c.findall('.//m:t', X_NS))
                    cells.append(val.strip())
                if any(cells):
                    out.append(' | '.join(cells))
            if len(out) > 300:
                break
    return '\n'.join(out)


def _pdf_text(path: Path) -> str:
    """文字层 PDF：pypdf 逐页取文本；扫描件没有文字层时给出可操作提示。"""
    from pypdf import PdfReader
    reader = PdfReader(str(path))
    pages = []
    for p in reader.pages[:80]:
        try:
            pages.append(p.extract_text() or '')
        except Exception:
            continue
    text = '\n\n'.join(x for x in pages if x.strip())
    if len(text.strip()) < 20:
        raise RuntimeError('这份 PDF 没有可提取的文字（疑似扫描件），请截图后以图片上传或粘贴正文')
    return text


def _image_text(path: Path, max_seconds: int) -> str:
    """图片 → 视觉模型转写。走 OpenAI 兼容 chat/completions，无需额外 SDK 版本约束。"""
    import openai

    cfg = llm_config.vision_config()
    if not cfg['has_key']:
        raise RuntimeError('未配置视觉模型（server/ai_worker/.env 的 DASHSCOPE_API_KEY / '
                           'LLM_VISION_MODEL），无法识别图片')
    client = openai.OpenAI(base_url=cfg['base_url'].rstrip('/'), api_key=cfg['api_key'],
                           timeout=max(10, min(120, max_seconds)), max_retries=0)
    b64 = base64.b64encode(path.read_bytes()).decode()
    resp = client.chat.completions.create(
        model=cfg['model'],
        messages=[{'role': 'user', 'content': [
            {'type': 'text', 'text':
             '请把这张招投标文件中的文字完整转写为纯文本，保留段落、编号和表格内容，'
             '数字逐位照抄；看不清的字用 □ 占位，不要总结、不要添加说明。'},
            {'type': 'image_url', 'image_url': {'url': 'data:image/png;base64,' + b64}},
        ]}],
        temperature=0)
    return (resp.choices[0].message.content or '').strip()


def _doc_text(path: Path) -> str:
    """旧版 .doc：本机有 LibreOffice 就临时转换，否则给出明确指引。"""
    out_dir = path.parent / 'converted'
    out_dir.mkdir(exist_ok=True)
    for cmd in ('soffice', 'libreoffice'):
        try:
            subprocess.run([cmd, '--headless', '--convert-to', 'docx',
                            '--outdir', str(out_dir), str(path)],
                           timeout=90, capture_output=True, check=False)
            target = out_dir / (path.stem + '.docx')
            if target.exists():
                try:
                    return _docx_text(target)
                finally:
                    target.unlink(missing_ok=True)
        except (FileNotFoundError, subprocess.TimeoutExpired):
            continue
    raise RuntimeError('旧版 .doc 需要 LibreOffice 转换，请另存为 .docx 后重试')


def _parse_one(path: Path, ext: str, max_seconds: int) -> tuple[str, bool]:
    """返回 (文本, 是否视觉识别)。"""
    if ext in ('.txt', '.md'):
        return _plain_text(path), False
    if ext == '.csv':
        return _csv_text(path), False
    if ext == '.docx':
        return _docx_text(path), False
    if ext == '.doc':
        return _doc_text(path), False
    if ext in ('.xlsx', '.xlsm'):
        return _xlsx_text(path), False
    if ext == '.xls':
        raise RuntimeError('旧版 .xls 暂不支持，请另存为 .xlsx 后重试')
    if ext == '.pdf':
        return _pdf_text(path), False
    if ext in ('.png', '.jpg', '.jpeg'):
        return _image_text(path, max_seconds), True
    raise RuntimeError('暂不支持的格式：' + ext)


def parse_uploads(items, *, max_seconds: int = 90) -> dict:
    """items: [(filename, bytes)] → {'text','files','errors'}。

    单个文件失败不影响其它文件；全部文件都在 with 块结束时被物理删除。
    """
    texts, ok_names, errors = [], [], []
    items = list(items or [])[:MAX_FILES]
    total = sum(len(data or b'') for _n, data in items)
    if total > MAX_TOTAL_BYTES:
        raise ValueError('上传内容合计超过 60 MB，请精简后重试')

    with tempfile.TemporaryDirectory(prefix='bid_enrich_') as td:
        root = Path(td)
        for idx, (name, data) in enumerate(items):
            fname = str(name or ('file%d' % (idx + 1)))
            ext = Path(fname).suffix.lower()
            if ext not in ALLOWED_EXT:
                errors.append(fname + '：不支持的格式（' + (ext or '无扩展名') + '）')
                continue
            if not data or len(data) > MAX_FILE_BYTES:
                errors.append(fname + '：文件为空或超过 20 MB')
                continue
            safe = re.sub(r'[^A-Za-z0-9._-]', '_', Path(fname).name)[:80]
            path = root / ('%02d_%s' % (idx, safe))
            path.write_bytes(data)
            try:
                text, scanned = _parse_one(path, ext, max_seconds)
                text = (text or '').strip()
                if not text:
                    errors.append(fname + '：未提取到文字内容')
                    continue
                texts.append('--- 文件：%s%s ---\n%s' % (
                    fname, '（视觉转写）' if scanned else '', text))
                ok_names.append(fname)
            except Exception as e:
                errors.append(fname + '：' + _safe_error(e))
            finally:
                try:
                    path.unlink(missing_ok=True)
                except Exception:
                    pass
    return {'text': '\n\n'.join(texts), 'files': ok_names, 'errors': errors}
