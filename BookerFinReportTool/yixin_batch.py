"""子命令 yixin-batch：多线程批量下载亿信（FinQa）研报。

读取含研报 ID 的 txt（每行一个，来自 `yixin-fetch`），用线程池并行调用
`yixin`（`dl_yixin.dl_yixin`）子命令的下载函数，线程数由 `-th/--threads` 指定。
"""
import logging
from concurrent.futures import ThreadPoolExecutor
from .util import read_text
from .dl_yixin import dl_yixin

logging.basicConfig(
    level=logging.INFO,
    format='[%(asctime)s][%(name)s][%(levelname)s] %(message)s'
)
logger = logging.getLogger(__name__)


def yixin_batch(args):
    """批量多线程下载 txt 中的亿信研报 ID。"""
    ids = [
        l.strip()
        for l in read_text(args.fname).splitlines()
        if l.strip()
    ]
    logger.info(f'[*] 共 {len(ids)} 个研报 ID，线程数 {args.threads}')
    if not ids:
        logger.fatal('txt 文件中没有研报 ID')
        return

    def dl(rid):
        try:
            dl_yixin(args, rid)
            return True
        except KeyboardInterrupt:
            raise
        except Exception as ex:
            logger.warning(f'研报 {rid} 下载失败：{ex}')
            return False

    ok = 0
    with ThreadPoolExecutor(args.threads) as pool:
        futs = [pool.submit(dl, rid) for rid in ids]
        for f in futs:
            if f.result():
                ok += 1
    logger.info(f'[*] 完成：成功 {ok}/{len(ids)}')


def reg_subparser(subparsers):
    p = subparsers.add_parser('yixin-batch', help='批量多线程下载亿信研报 PDF')
    p.add_argument('fname', help='含研报 ID 的 txt 文件（每行一个，来自 yixin-fetch）')
    p.add_argument('-o', '--out-dir', default='.', help='输出目录')
    p.add_argument('-th', '--threads', type=int, default=4, help='线程数')
    p.add_argument('-tk', '--token', default='', help='亿信 X-Auth-Token（fs1. 形式）')
    p.add_argument('-b', '--browser', default='firefox', help='读取 token 的浏览器（当前仅 firefox）')
    p.add_argument('-nf', '--no-filename', action='store_true',
                   help='不使用友好文件名，仅以 mongo_id 命名')
    p.set_defaults(func=yixin_batch)
