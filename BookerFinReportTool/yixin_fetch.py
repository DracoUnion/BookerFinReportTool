"""子命令 yixin-fetch：按日期区间抓取亿信（FinQa）研报 ID。

搜索接口（doc_type=report）：
  1. POST /overseas/searchReport
     body {query, search_type:'title', sort_type, keywords:[],
           filter_params:{time_range:{start_time,end_time}}, doc_type:'report'}
     → {code:200, data:{page_key:'search_report_prod:<hash>', size:N, result:[...]}}
     （服务端签发 page_key，固定返回 20 条首屏）
  2. POST /overseas/getPageData
     body {start_index, size, page_key, doc_type:'report'}
     → 按 page_key 翻页。

研报 ID 取 `mongo_id`，按 b64url 编码（与前端 /research/reports/<id> 一致），
可直接作为 `yixin` 子命令的入参。

鉴权头（缺一不可，漏传会被网关判为 5032 overseas_dependency_unavailable）：
  `X-Auth-Token`（`fs1.` 形式，取自浏览器 localStorage，可用 --token /
  YIXIN_TOKEN 或 -b firefox 自动读取）+ `X-Client-Platform: web` + `X-Request-Id`。
"""
import os
import re
import uuid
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


def _b64url_encode(text: str) -> str:
    """将 `mongo_id` 编码为前端 /research/reports/<id> 使用的 b64url（无 padding）。"""
    s = base64.urlsafe_b64encode(text.encode('utf-8')).decode('ascii')
    return s.replace('+', '-').replace('/', '_').rstrip('=')


def _headers(token: str, user_agent: str) -> dict:
    """亿信 API 请求头（token + 客户端平台 + 随机请求 ID）。"""
    return {
        'X-Auth-Token': token,
        'X-Client-Platform': 'web',
        'X-Request-Id': 'req_' + uuid.uuid4().hex,
        'Content-Type': 'application/json',
        'Origin': CHAT_HOST,
        'Referer': CHAT_HOST + '/',
        'User-Agent': user_agent,
    }


def _post_json(session, headers, url, body, retry=5, wait=3.0):
    """POST 并解析 {code,data} 信封；对 429/5xx 做指数退避重试。

    `retry` 为退避重试次数，`wait` 为初始退避秒数（按 1, 2, 4… 递增）。
    """
    delay = wait
    for attempt in range(retry + 1):
        r = session.post(url, json=body, headers=headers, timeout=60)
        if r.status_code == 429 or r.status_code >= 500:
            if attempt < retry:
                retry_after = r.headers.get('Retry-After')
                d = float(retry_after) if retry_after else delay
                logger.warning(f'{url} 限流/服务端错误（HTTP {r.status_code}），{d:.0f}s 后重试（{attempt + 1}/{retry}）')
                time.sleep(d)
                delay = min(delay * 2, 30)
                continue
            raise RuntimeError(f'{url} 限流/服务端错误（HTTP {r.status_code}）重试 {retry} 次后仍失败')
        r.raise_for_status()
        data = r.json()
        code = data.get('code')
        if code != 200:
            raise RuntimeError(f'{url} 失败：code={code} msg={data.get("msg")}')
        return data.get('data') or {}


def _id_of(item) -> str:
    """取研报项的 `mongo_id`（或回退字段）并 b64url 编码；无则返回空串。"""
    mid = item.get('mongo_id') or item.get('source_id') or item.get('id')
    return _b64url_encode(str(mid)) if mid else ''


def _fetch_ids(headers, keyword, date_start, date_end, page_size, limit,
               search_type='title', sort_type='hotspot'):
    """抓取研报 ID：searchReport 取首屏 + page_key，getPageData 翻页。"""
    session = requests.Session()
    body = {
        'query': keyword,
        'search_type': search_type,
        'sort_type': sort_type,
        'keywords': [],
        'filter_params': {
            'time_range': {'start_time': date_start, 'end_time': date_end},
        },
        'doc_type': 'report',
    }
    first = _post_json(session, headers, f'{API_BASE}/overseas/searchReport', body)
    page_key = first.get('page_key')
    total = first.get('size')
    ids = [_id_of(x) for x in (first.get('result') or []) if _id_of(x)]
    logger.info(f'searchReport 命中 {total} 条（首屏 {len(first.get("result") or [])}）')

    start = len(first.get('result') or [])
    while page_key and (not limit or len(ids) < limit) and (total is None or start < total):
        time.sleep(0.5)  # 翻页间隔，避免触发限流
        pg = _post_json(session, headers, f'{API_BASE}/overseas/getPageData', {
            'start_index': start,
            'size': page_size,
            'page_key': page_key,
            'doc_type': 'report',
        })
        result = pg.get('result') or []
        total = pg.get('size', total)
        for item in result:
            mid = _id_of(item)
            if not mid:
                continue
            if limit and len(ids) >= limit:
                break
            ids.append(mid)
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
    headers = _headers(token, args.user_agent)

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
    p.add_argument('-q', '--keyword', default='', help='搜索关键词（可选，对应 query）')
    p.add_argument('-s', '--page-size', type=int, default=50, help='每页条数（getPageData）')
    p.add_argument('-l', '--limit', type=int, default=0, help='最多抓取条数，0 表示不限')
    p.add_argument('-tk', '--token', default='', help='亿信 X-Auth-Token（fs1. 形式）')
    p.add_argument('-b', '--browser', default='firefox', help='读取 token 的浏览器（当前仅 firefox）')
    p.set_defaults(func=yixin_fetch)
