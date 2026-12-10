"""子命令 yixin：下载亿信（FinQa）研报。

亿信研报预览接口：
  1. 研报 ID 是 base64 编码的 `mongo_id`，解码得到 `mongo_id`（如 `tonglianrecn_xxx`）。
  2. `POST /overseas/getReport` 返回研报元数据，含 S3 桶内 PDF 的 `us3_path`。
  3. `GET /translate/private_bucket_to_download_url?file_key=<us3_path>`
     返回带签名的 S3 下载地址（自包含，无需鉴权头）。
  4. 下载该地址即得 PDF。

鉴权：API 使用 `X-Auth-Token`（`fs1.` 形式的 token），来自浏览器 localStorage，
而非 cookie。token 可通过 `--token` 参数、`YIXIN_TOKEN` 环境变量或
`--browser`（默认 firefox，读取本地浏览器 localStorage）提供。
"""
import os
import re
import json
import uuid
import base64
import logging
import sqlite3
import glob
from os import path
import requests

logging.basicConfig(
    level=logging.INFO,
    format='[%(asctime)s][%(name)s][%(levelname)s] %(message)s'
)
logger = logging.getLogger(__name__)

API_BASE = 'https://api.billionsintelligence.com/api/v1'
CHAT_HOST = 'https://chat.billionsintelligence.com'

# 亿信前端在浏览器 localStorage 中保存的 token 键名
_TOKEN_KEY = 'token'
# token 形如 `fs1.` + 43 位 base64url 字符串
_TOKEN_RE = re.compile(r'fs1\.[A-Za-z0-9_\-]{40,64}')


def _b64decode_report_id(report_id: str) -> str:
    """将 base64 研报 ID 解码为 `mongo_id`。

    若入参本身已是 `mongo_id`（如 `tonglianrecn_xxx`，非 base64）则原样返回。
    """
    text = report_id.strip()
    try:
        padded = text + '=' * (-len(text) % 4)
        decoded = base64.b64decode(padded).decode('utf-8')
        # 仅当解码结果像一个 mongo_id（含下划线前缀或 uuid）时采用
        if decoded and not decoded.startswith(' ') and '=' not in decoded:
            return decoded
    except Exception:
        pass
    return text


def _firefox_localstorage_file(browser: str = 'firefox') -> str:
    """返回 Firefox 默认配置下 `chat.billionsintelligence.com` 的 localStorage sqlite。

    遍历所有 profile 的 origin 存储目录，返回最近修改的 `data.sqlite`。
    """
    if browser.lower() != 'firefox':
        raise ValueError(f'暂仅支持 firefox，收到 browser={browser}')
    profile_root = path.join(
        os.environ.get('HOME') or os.environ.get('USERPROFILE') or '',
        'AppData', 'Roaming', 'Mozilla', 'Firefox', 'Profiles'
    )
    pats = glob.glob(
        path.join(profile_root, '*', 'storage', 'default',
                  'https+++chat.billionsintelligence.com', 'ls', 'data.sqlite')
    )
    if not pats:
        # 兼容不同 Firefox 版本：直接在 profiles 下找任意 billions 来源的 localStorage
        pats = glob.glob(
            path.join(profile_root, '*', 'storage', 'default',
                      'https+++*.billionsintelligence.com', 'ls', 'data.sqlite')
        )
    if not pats:
        raise FileNotFoundError(f'未找到 Firefox 中亿信的 localStorage，请确认已登录并尝试 -b firefox')
    # 取最近修改的
    return max(pats, key=path.getmtime)


def _read_token_from_file(fpath: str) -> str:
    """从 Firefox localStorage sqlite 文件中读取 `token` 键的值。"""
    con = sqlite3.connect(fpath)
    try:
        cur = con.cursor()
        cur.execute("SELECT value FROM data WHERE key=?", (_TOKEN_KEY,))
        row = cur.fetchone()
    finally:
        con.close()
    if not row:
        raise KeyError(f'localStorage 中未找到 `{_TOKEN_KEY}`（{fpath}），请确认已登录亿信')
    raw = row[0]
    if isinstance(raw, bytes):
        raw = raw.decode('utf-8', errors='ignore')
    m = _TOKEN_RE.search(raw)
    if not m:
        raise ValueError(f'未能从 localStorage 解析出 `fs1.` token：{raw[:40]}...')
    return m.group(0)


def _resolve_token(args) -> str:
    """按优先级解析 `X-Auth-Token`：--token > 环境变量 > 浏览器 localStorage。"""
    tok = getattr(args, 'token', '')
    if not tok:
        tok = os.environ.get('YIXIN_TOKEN', '').strip()
    if tok:
        m = _TOKEN_RE.search(tok)
        return (m.group(0) if m else tok.strip())
    src = _firefox_localstorage_file(getattr(args, 'browser', 'firefox'))
    logger.info(f'从浏览器 localStorage 读取 token：{src}')
    return _read_token_from_file(src)


def _safe_name(text: str) -> str:
    text = re.sub(r'[\\/:*?"<>\\|]', '', text or '')
    return (text or '').replace('\x20', '-')


def _report_us3_path(session, headers, mongo_id: str, doc_type: str = 'report') -> str:
    """调用 `getReport` 预览接口，返回 S3 桶内 PDF 路径（`us3_path`）。"""
    r = session.post(
        f'{API_BASE}/overseas/getReport',
        params={'doc_type': doc_type},
        json={'mongo_id': mongo_id, 'doc_type': doc_type},
        headers=headers,
        timeout=60,
    )
    r.raise_for_status()
    data = r.json()
    if not data.get('success'):
        raise RuntimeError(f'getReport 失败：code={data.get("code")} msg={data.get("msg")}')
    result = data.get('data', {}).get('result', {})
    us3 = result.get('us3_path') or result.get('trans_us3_path') or ''
    if not us3:
        raise RuntimeError(f'研报 {mongo_id} 未返回 PDF 路径（us3_path）')
    return us3


def _download_url(session, headers, file_key: str) -> str:
    """调用 `private_bucket_to_download_url` 预览接口，返回带签名的 S3 下载 URL。"""
    r = session.get(
        f'{API_BASE}/translate/private_bucket_to_download_url',
        params={'file_key': file_key},
        headers=headers,
        timeout=60,
    )
    r.raise_for_status()
    data = r.json()
    url = data.get('download_url')
    if not url:
        raise RuntimeError(f'未能获取下载链接：{data}')
    return url


def dl_yixin(args, report_id=None):
    """下载亿信研报 PDF，文件名格式 `【日期】【机构】标题.pdf`。

    `report_id` 缺省用 `args.report_id`；供 `yixin-batch` 复用时逐条传入。
    返回输出文件路径（失败时抛出异常）。
    """
    mongo_id = _b64decode_report_id(report_id or args.report_id)
    logger.info(f'研报 ID → mongo_id：{mongo_id}')

    token = _resolve_token(args)
    session = requests.Session()
    headers = {
        'X-Auth-Token': token,
        'X-Client-Platform': 'web',
        'X-Request-Id': 'req_' + uuid.uuid4().hex,
        'User-Agent': args.user_agent,
        'Referer': CHAT_HOST + '/',
        'Origin': CHAT_HOST,
        'Content-Type': 'application/json',
    }

    us3 = _report_us3_path(session, headers, mongo_id)
    logger.info(f'PDF 桶内路径（us3_path）：{us3}')
    url = _download_url(session, headers, us3)
    logger.info(f'S3 下载地址：{url}')

    # 下载 PDF（签名 URL 自包含，无需鉴权头）
    r = requests.get(url, headers={'User-Agent': args.user_agent}, timeout=180)
    r.raise_for_status()
    if not r.content.startswith(b'%PDF'):
        logger.warning(f'下载内容不是 PDF（首 8 字节：{r.content[:8]!r}），仍按原样保存')

    out_dir = getattr(args, 'out_dir', '.')
    base = f'【亿信】【{mongo_id}】研报.pdf'
    if getattr(args, 'no_filename', False):
        fname = path.join(out_dir, base)
    else:
        # 尽力从 getReport 元数据生成友好文件名
        try:
            d = session.post(
                f'{API_BASE}/overseas/getReport',
                params={'doc_type': 'report'},
                json={'mongo_id': mongo_id, 'doc_type': 'report'},
                headers=headers,
                timeout=60,
            ).json().get('data', {}).get('result', {})
            title = _safe_name(d.get('title', ''))
            org = _safe_name(d.get('institution', ''))
            pdate = (d.get('publish_date') or '')[:10]
            base = f'【{pdate}】【{org}】{title}.pdf' if title else base
        except Exception:
            pass
        fname = path.join(out_dir, base)

    os.makedirs(out_dir, exist_ok=True)
    with open(fname, 'wb') as f:
        f.write(r.content)
    logger.info(f'[done] 已下载 {fname}（{len(r.content)} bytes）')
    return fname


def reg_subparser(subparsers):
    p = subparsers.add_parser('yixin', help='下载亿信（FinQa）研报 PDF')
    p.add_argument('report_id', help='研报 ID（base64 或 mongo_id）')
    p.add_argument('-o', '--out-dir', default='.', help='输出目录')
    p.add_argument('-tk', '--token', default='', help='亿信 X-Auth-Token（fs1. 形式）')
    p.add_argument('-b', '--browser', default='firefox',
                   help='读取 token 的浏览器（当前仅 firefox）')
    p.add_argument('-nf', '--no-filename', action='store_true',
                   help='不使用友好文件名，仅以 mongo_id 命名')
    p.set_defaults(func=dl_yixin)
