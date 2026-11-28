# -*- coding: utf-8 -*-
"""投标管理 · 完善项目信息（/api/taizhang/enrich/*）。

两段式，避免「AI 说了算」：
  parse —— 上传文件/粘贴网页内容 → 临时目录解析 → LLM+正则抽取 → 返回候选字段；
  apply —— 用户按勾选把候选字段写回指定标段，仍走字段权限 + 审计 + 数据范围。

文件是一次性的：见 enrich_files.py，parse 结束即被物理删除，这里不留任何副本。
SQL 用 `?`（main.PgDB）；只有日志表走 bidcrawl 自己的 `%s` 连接。
"""
from __future__ import annotations

import base64
import json
import time

from fastapi import APIRouter, Depends, HTTPException
from starlette.concurrency import run_in_threadpool

from . import enrich_files
from .bidcrawl import db as bdb
from .bidcrawl import enrich as enrich_mod
from .common.catalog import FIELD_CATALOG

_FIELD_ORDER = {f[0]: i for i, f in enumerate(FIELD_CATALOG)}
_FIELD_META = {f[0]: (f[1], f[2]) for f in FIELD_CATALOG}


def init_tables():
    """幂等建表（bid_enrich_log 与采集库同 schema.sql，单一事实源）。"""
    try:
        bdb.init_schema()
    except Exception:
        # 表建失败不能挡住接口本身；apply 写日志另有 try/except 兜底
        pass


def build_router(current_user, ctx):
    need = ctx['need']
    db = ctx['db']
    lock = ctx['lock']
    old_payload = ctx['old_payload']
    guard_in = ctx['guard_in']
    perm_of = ctx['perm_of']
    audit_write = ctx['audit_write']
    audit_diff = ctx['audit_diff']
    pack = ctx['pack']
    row_in_scope = ctx['row_in_scope']
    self_names = ctx['self_names']
    FIELD_LABELS = ctx.get('FIELD_LABELS', {})

    router = APIRouter(prefix='/api/taizhang', tags=['enrich'])

    @router.post('/enrich/parse')
    async def enrich_parse(body: dict, username: str = Depends(current_user)):
        """解析候选字段；只返回建议，不写台账、不留文件。

        文件走 base64 JSON 而不是 multipart：运行环境未必装 python-multipart，
        且与现有 api() 客户端完全兼容（不需要另起一条上传通道）。
        """
        need(username, 'bid.enrich', '无「完善项目信息」权限')
        title = str(body.get('title') or '').strip()
        text = str(body.get('text') or '').strip()
        rid = str(body.get('rid') or '').strip()
        platform_id = str(body.get('platform_id') or '').strip() or 'manual'
        uploads = []
        for f in (body.get('files') or [])[:10]:
            if not isinstance(f, dict):
                continue
            name = str(f.get('name') or '').strip()
            data = str(f.get('data') or '')
            if data.startswith('data:') and ',' in data:
                data = data.split(',', 1)[1]
            try:
                uploads.append((name, base64.b64decode(data)))
            except Exception:
                continue

        file_info = {'text': '', 'files': [], 'errors': []}
        if uploads:
            try:
                file_info = await run_in_threadpool(enrich_files.parse_uploads, uploads)
            except ValueError as e:
                raise HTTPException(400, str(e))
            except Exception as e:
                file_info['errors'].append('文件解析失败：%s' % str(e)[:160])
        full_text = '\n\n'.join(x for x in (text, file_info.get('text') or '') if x.strip())
        if not full_text:
            raise HTTPException(400, '请粘贴公告/网页内容，或上传招标文件、图片')

        result = await run_in_threadpool(
            enrich_mod.parse_notice_text, full_text,
            title=title, platform_id=platform_id)
        old = (old_payload(rid) if rid else None) or {}

        fields = []
        for k, v in sorted(result.get('fields', {}).items(),
                           key=lambda kv: _FIELD_ORDER.get(kv[0], 999)):
            val = str(v).strip()
            if not val:
                continue
            label, group = _FIELD_META.get(k, (k, ''))
            ov = '' if old.get(k) is None else str(old.get(k)).strip()
            fields.append({'k': k, 'l': label, 'g': group, 'v': val,
                           'old': ov, 'changed': ov != val})
        meta = dict(result.get('meta') or {})
        meta['files'] = file_info.get('files') or []
        meta['file_errors'] = file_info.get('errors') or []
        return {'fields': fields, 'meta': meta}

    @router.post('/enrich/apply')
    def enrich_apply(body: dict, username: str = Depends(current_user)):
        """把勾选字段写回标段；只覆盖勾选键，其余字段原样保留。"""
        need(username, 'bid.enrich', '无「完善项目信息」权限')
        need(username, 'bid.edit', '无台账编辑权限，无法回填')
        rid = str(body.get('rid') or '').strip()
        values = body.get('values') or {}
        if not rid or not isinstance(values, dict) or not values:
            raise HTTPException(400, '缺少标段 id 或待回填字段')
        clean = {k: str(v).strip() for k, v in values.items()
                 if k in _FIELD_META and v is not None and str(v).strip()}
        if not clean:
            raise HTTPException(400, '没有可回填的字段')

        p = perm_of(username)
        with lock:
            old = old_payload(rid) or {}
            merged = dict(old)
            merged.update(clean)
            if p['dataScope'] == 'SELF' and not row_in_scope(merged, 'SELF', self_names(username)):
                raise HTTPException(403, '无权操作该数据（数据范围：仅本人相关）')
            payload, rejects = guard_in(rid, merged, p['fieldPerms'])
            if rejects:
                audit_write([(username, rid, 'reject', k, ov, nv, False)
                             for k, ov, nv, _lv in rejects])
                db.commit()
                labels = '、'.join(FIELD_LABELS.get(k, k) for k, _o, _n, _l in rejects)
                raise HTTPException(403, '无权限写入字段：' + labels)
            db.execute(
                'INSERT INTO rows(rid, payload, updated_by, updated_at) VALUES(?,?,?,?) '
                'ON CONFLICT(rid) DO UPDATE SET payload=excluded.payload, '
                'updated_by=excluded.updated_by, updated_at=excluded.updated_at',
                (rid, json.dumps(payload, ensure_ascii=False), username, time.time()))
            audit_write(audit_diff(username, rid, old, payload, 'update'))
            try:
                bdb.x('INSERT INTO bid_enrich_log(rid, username, source, fields) '
                      'VALUES(%s,%s,%s,%s::jsonb)',
                      (rid, username, str(body.get('source') or '')[:40],
                       json.dumps(clean, ensure_ascii=False)))
                bdb.commit()
            except Exception:
                try:
                    bdb.rollback()
                except Exception:
                    pass
            db.commit()
            row = db.execute('SELECT * FROM rows WHERE rid=?', (rid,)).fetchone()
        return {'ok': True, 'rid': rid, 'applied': sorted(clean),
                'project': pack(row, p['fieldPerms'])}

    return router
