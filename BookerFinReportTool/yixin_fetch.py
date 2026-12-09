"""子命令 yixin-fetch：按日期区间抓取亿信（FinQa）研报 ID。

搜索接口（doc_type=report）：
  1. POST /overseas/searchReport {keyword, date_start, date_end, size, ...}
     返回 {code:200, data:{page_key, size, result:[...]}}，result 项含 `mongo_id`，
     并签发一个 `page_key`（注册本次搜索会话）。
  2. POST /overseas/getPageData {page_key, start_index, size, doc_type:'report'}
     按 `page_key` 翻页，返回后续页的 result。

研报 ID 取 `mongo_id`，按 b64url 编码（与前端 /research/reports/<id> 一致），
可直接作为 `yixin` 子命令的入参。

鉴权：`X-Auth-Token`（`fs1.` 形式，取自浏览器 localStorage，可用 --token /
YIXIN_TOKEN 或 -b firefox 自动读取），同 `yixin` 子命令。

说明：亿信 `overseas` 搜索依赖服务偶发 5032（overseas_dependency_unavailable），
本命令对该可重试错误做退避重试。
"""
import os
import re
import base64
import time
import logging
from os import path
import requests

from .dl_yixin import _resolve_token, API_BASE, CHAT_HOST

logging.basicConfig(
    level=logging.INFO,
    format='[%(asctime)s][%(name)s][%(levelname)s] %(message)s'
)
logger = logging.getLogger(__name__)

# 亿信 `overseas` 搜索子服务的瞬时不可用错误码（可重试）
_RETRYABLE_CODES = {5032}


def _b64url_encode(text: str) -> str:
    """将 `mongo_id` 编码为前端 /research/reports/<id> 使用的 b64url（无 padding）。"""
    s = base64.urlsafe_b64encode(text.encode('utf-8')).decode('ascii')
    return s.replace('+', '-').replace('/', '_').rstrip('=')


def _post(session, headers, url, body, retry=10, wait=5):
    """POST 到亿信 API，命中可重试错误时退避重试，成功时返回 `data`。"""
    last = None
    for attempt in range(retry):
        r = session.post(url, json=body, headers=headers, timeout=60)
        try:
            data = r.json()
        except Exception:
            raise RuntimeError(f'{url} 返回非 JSON（HTTP {r.status_code}）')
        code = data.get('code')
        if code == 200:
            return data.get('data') or {}
        last = f'code={code} msg={data.get("msg")}'
        if code in _RETRYABLE_CODES:
            logger.warning(f'亿信搜索服务暂不可用（{last}），{wait}s 后重试（{attempt + 1}/{retry}）')
            time.sleep(wait)
            continue
        break
    raise RuntimeError(f'{url} 失败：{last}')


def _id_of(item) -> str:
    """取研报项的 `mongo_id`（或回退字段）并 b64url 编码；无则返回空串。"""
    mid = item.get('mongo_id') or item.get('_id') or item.get('id')
    return _b64url_encode(str(mid)) if mid else ''


def _fetch_ids(headers, keyword, date_start, date_end, page_size, limit,
               retry=10, wait=5):
    """抓取研报 ID：searchReport 取首屏 + page_key，getPageData 翻页。"""
    session = requests.Session()
    first = _post(
        session, headers, f'{API_BASE}/overseas/searchReport',
        {'keyword': keyword, 'date_start': date_start, 'date_end': date_end,
         'size': page_size, 'doc_type': 'report'},
        retry, wait,
    )
    page_key = first.get('page_key')
    total = first.get('size')
    ids = [_id_of(x) for x in (first.get('result') or []) if _id_of(x)]
    logger.info(f'searchReport 命中 {total} 条（首屏 {len(first.get("result") or [])}）')

    start = len(first.get('result') or [])
    while page_key and (not limit or len(ids) < limit) and (total is None or start < total):
        pg = _post(
            session, headers, f'{API_BASE}/overseas/getPageData',
            {'page_key': page_key, 'start_index': start, 'size': page_size,
             'doc_type': 'report'},
            retry, wait,
        )
        result = pg.get('result') or []
        total = pg.get('size', total)
        got = 0
        for item in result:
            mid = _id_of(item)
            if not mid:
                continue
            if limit and len(ids) >= limit:
                break
            ids.append(mid)
            got += 1
        start += len(result)
        if not result:
            break

    if limit:
        ids = ids[:limit]
    return ids


def yixin_fetch(args):
    """抓取指定日期区间的亿信研报 ID，每行一个写入文件。"""
    date_start = (args.start_date or '').strip()
    date_end = (args.end_date or '').strip()
    if not re.match(r'^\d{4}-\d{2}-\d{2}$', date_start) or not re.match(r'^\d{4}-\d{2}-\d{2}$', date_end):
        logger.fatal('起止日期需为 YYYY-MM-DD 格式')
        return
    if date_start > date_end:
        logger.fatal(f'起始日期 {date_start} 晚于终止日期 {date_end}')
        return

    token = _resolve_token(args)
    headers = {
        'X-Auth-Token': token,
        'User-Agent': args.user_agent,
        'Referer': CHAT_HOST + '/',
        'Origin': CHAT_HOST,
        'Content-Type': 'application/json',
    }

    keyword = (getattr(args, 'keyword', '') or '').strip()
    ids = _fetch_ids(
        headers, keyword, date_start, date_end,
        getattr(args, 'page_size', 50), getattr(args, 'limit', 0),
    )

    fname = args.fname or f'yixin_{date_start}_{date_end}.txt'
    os.makedirs(path.dirname(path.abspath(fname)), exist_ok=True)
    with open(fname, 'w', encoding='utf-8') as f:
        for i in ids:
            f.write(i + '\n')
    logger.info(f'[done] 共 {len(ids)} 个研报 ID，已写入 {fname}')


def reg_subparser(subparsers):
    p = subparsers.add_parser('yixin-fetch', help='按日期区间抓取亿信研报 ID')
    p.add_argument('start_date', help='起始日期 YYYY-MM-DD')
    p.add_argument('end_date', help='终止日期 YYYY-MM-DD')
    p.add_argument('-o', '--fname', default='',
                   help='输出 txt（每行一个研报 ID），默认 yixin_{起始日期}_{终止日期}.txt')
    p.add_argument('-q', '--keyword', default='', help='搜索关键词（可选）')
    p.add_argument('-s', '--page-size', type=int, default=50, help='每页条数')
    p.add_argument('-l', '--limit', type=int, default=0, help='最多抓取条数，0 表示不限')
    p.add_argument('-tk', '--token', default='', help='亿信 X-Auth-Token（fs1. 形式）')
    p.add_argument('-b', '--browser', default='firefox', help='读取 token 的浏览器（当前仅 firefox）')
    p.set_defaults(func=yixin_fetch)
