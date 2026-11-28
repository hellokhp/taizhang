# -*- coding: utf-8 -*-
"""标讯条目内容指纹：按招标编号 / 标题去重（同平台内）。

为什么需要：入库唯一键是 ``(platform_id, url_hash)``，365trade 这类站点每次
返回不同短码 URL（897632.jhtml → 8kzF4Nkj6K3.jhtml），同一条公告会被当成
新条目反复插入。本模块给每条公告算一个**内容指纹**：

  招标编号（规范化后）优先 → 没有编号才用规范化标题。
  指纹只在同一平台内比较，跨平台不合并（不同来源的公告允许各自保留）。

指纹列 ``bid_item.dedupe_hash`` 与清理入口都在这里；入库侧 runner 会先按它
查已有行，命中就更新，未命中才插入。
"""
from __future__ import annotations

import hashlib
import json
import re
import time
import unicodedata
from collections import defaultdict
from pathlib import Path

from . import db

BID_NO_KEYS = ('bid_no', 'bidNo', 'bidCode', 'bidCodeNo', 'projectNo', 'projectCode',
               'tenderNo', 'noticeNo', '采购编号', '招标编号', '项目编号')
BACKUP_DIR = Path(__file__).resolve().parents[2] / 'storage' / 'ai_tmp'


def _as_dict(v) -> dict:
    if isinstance(v, dict):
        return v
    if isinstance(v, str) and v.strip().startswith('{'):
        try:
            return json.loads(v)
        except Exception:
            return {}
    return {}


def pick_bid_no(item: dict) -> str:
    """从 detail / raw / 顶层里找招标编号；detail 的 AI 结果优先。"""
    item = item or {}
    for src in (_as_dict(item.get('detail')), _as_dict(item.get('raw')), item):
        for k in BID_NO_KEYS:
            v = src.get(k)
            if isinstance(v, (str, int, float)) and str(v).strip():
                return str(v).strip()
        # raw 里编号常埋一层（如 raw.raw.bidNo）
        for v in _as_dict(src.get('raw')).values():
            if isinstance(v, dict):
                for k in BID_NO_KEYS:
                    x = v.get(k)
                    if isinstance(x, (str, int, float)) and str(x).strip():
                        return str(x).strip()
    return ''


def norm_bid_no(v) -> str:
    s = unicodedata.normalize('NFKC', str(v or '')).upper()
    s = re.sub(r'[^A-Z0-9\-_]', '', s)      # 【HXZB】20261279 → HXZB20261279
    return s


def norm_title(v) -> str:
    s = unicodedata.normalize('NFKC', str(v or '')).upper()
    s = re.sub(r'\s+', '', s)                # 「采购项目 -公告」与「采购项目-公告」归一
    s = re.sub(r'[^\w\u4e00-\u9fff]+', '', s)
    return s


def item_key(title: str, bid_no: str = '') -> str:
    """编号（≥6 位才算可信）优先，退化到标题。"""
    no = norm_bid_no(bid_no)
    if len(no) >= 6:
        return 'no:' + no
    t = norm_title(title)
    return 'title:' + t if t else ''


def item_hash(title: str, bid_no: str = '') -> str:
    key = item_key(title, bid_no)
    return hashlib.sha1(key.encode('utf-8')).hexdigest() if key else ''


def dedupe_hash_of(item: dict) -> str:
    return item_hash(item.get('title') or '', pick_bid_no(item))


def _jsonable(v):
    if isinstance(v, (dict, list)):
        return json.loads(json.dumps(v, ensure_ascii=False, default=str))
    if hasattr(v, 'isoformat'):
        return v.isoformat()
    return v


def scan(platform_id: str = '') -> dict:
    """扫库：回填缺失指纹、分组重复，返回计划（默认不写库）。"""
    where = 'WHERE platform_id=%s' if platform_id else ''
    args = (platform_id,) if platform_id else ()
    rows = [dict(r) for r in db.q('SELECT * FROM bid_item ' + where +
                                  ' ORDER BY id', args)]
    to_fill, groups = [], defaultdict(list)
    for r in rows:
        h = dedupe_hash_of(r)
        if not h:
            continue
        if (r.get('dedupe_hash') or '').strip() != h:
            to_fill.append((h, r['id']))
        groups[(r['platform_id'], h)].append(r)
    dups = []
    for (pid, h), items in groups.items():
        if len(items) < 2:
            continue
        dups.append({
            'platform_id': pid, 'dedupe_hash': h,
            'count': len(items),
            'ids': [int(r['id']) for r in items],
            'titles': [r.get('title') or '' for r in items],
            'bid_no': pick_bid_no(items[0]),
        })
    dups.sort(key=lambda g: (-g['count'], g['ids'][0]))
    return {'scanned': len(rows), 'fill': to_fill, 'groups': dups,
            'dup_rows': sum(g['count'] - 1 for g in dups), 'rows': rows}


def backfill(apply: bool = False, platform_id: str = '') -> dict:
    """清理存量重复：先备份待删行，再合并到最早一条，删除其余。

    apply=False 只返回计划（供 CLI dry-run / API 预览）。
    """
    plan = scan(platform_id)
    out = {'scanned': plan['scanned'], 'hash_filled': len(plan['fill']),
           'dup_groups': len(plan['groups']), 'dup_rows': plan['dup_rows'],
           'deleted': 0, 'backup': '', 'applied': False}
    if not apply:
        return out

    backup = None
    if plan['groups']:
        BACKUP_DIR.mkdir(parents=True, exist_ok=True)
        backup = BACKUP_DIR / ('dedupe_backup_%s.json' % time.strftime('%Y%m%d_%H%M%S'))
        by_id = {int(r['id']): r for r in plan['rows']}
        payload = []
        for g in plan['groups']:
            keep = g['ids'][0]
            payload.append({'keep': keep, 'platform_id': g['platform_id'],
                            'dedupe_hash': g['dedupe_hash'],
                            'removed': [_jsonable(by_id[i]) for i in g['ids'] if i != keep]})
        backup.write_text(json.dumps(payload, ensure_ascii=False, indent=2),
                          encoding='utf-8')
        out['backup'] = str(backup)

    for h, rid in plan['fill']:
        db.x('UPDATE bid_item SET dedupe_hash=%s WHERE id=%s', (h, rid))
    db.commit()

    fields = ('url', 'url_hash', 'external_id', 'title', 'buyer', 'budget_yuan',
              'fee_note', 'scope', 'doc_get_start', 'doc_get_end', 'open_at',
              'publish_at', 'region', 'source_name', 'status', 'raw', 'detail')
    for g in plan['groups']:
        ids = g['ids']
        rows = [r for r in plan['rows'] if int(r['id']) in ids]
        rows.sort(key=lambda r: (str(r.get('first_seen_at') or ''), int(r['id'])))
        keep = int(rows[0]['id'])
        latest = max(rows, key=lambda r: (str(r.get('last_seen_at') or ''), int(r['id'])))
        drop = [i for i in ids if i != keep]
        if drop:
            # 变更记录迁到保留行，避免删除时级联丢失审计轨迹
            db.x('UPDATE bid_item_change SET item_id=%s WHERE item_id = ANY(%s)',
                 (keep, drop))
            # 先删旧行，再把最新 URL / 详情写回保留行，避开 url_hash 唯一键冲突
            db.x('DELETE FROM bid_item WHERE id = ANY(%s)', (drop,))
        sets = ', '.join(('%s=%%s::jsonb' % k) if k in ('raw', 'detail')
                         else ('%s=%%s' % k) for k in fields)
        args = []
        for k in fields:
            v = latest.get(k)
            if k in ('raw', 'detail') and v is not None:
                v = json.dumps(v, ensure_ascii=False, default=str)
            args.append(v)
        args += [min(str(r.get('first_seen_at') or '') for r in rows) or None,
                 max(str(r.get('last_seen_at') or '') for r in rows) or None,
                 g['dedupe_hash'], keep]
        db.x('UPDATE bid_item SET ' + sets +
             ', first_seen_at=COALESCE(%s::timestamptz, first_seen_at)'
             ', last_seen_at=COALESCE(%s::timestamptz, last_seen_at)'
             ', dedupe_hash=%s WHERE id=%s', tuple(args))
        out['deleted'] += len(drop)
    db.commit()
    out['applied'] = True
    return out
