"""额定场景与构造辅助：造卷、喂卷、随机原文生成。"""

import gc
import random
import zlib

from dockburst import PAGE_SIZE, PAGE_COUNT

RNG_SEED = 9173


def make_rng():
    return random.Random(RNG_SEED)


def build_volume(segments, bad_crc=False):
    """segments: 每页 64KiB 原始内容的列表（1 或 2 个元素对应单页/双页段）。

    返回完整卷字节（头 + 正文 + CRC32，小端）。
    """
    n = len(segments)
    flags = 0
    for i, seg in enumerate(segments):
        if len(seg) == 2 * PAGE_SIZE:
            flags |= 1 << i
        elif len(seg) != PAGE_SIZE:
            raise ValueError("段大小必须是 1 或 2 个物理页")
    hlen = 5 + (n + 7) // 8
    header = bytearray(hlen)
    header[0:4] = b"DB02"
    header[4] = n
    header[5:hlen] = flags.to_bytes(hlen - 5, "little")
    body = b"".join(segments)
    head = bytes(header) + body
    crc = zlib.crc32(head)
    if bad_crc:
        crc ^= 0xDEADBEEF
    return head + (crc & 0xFFFFFFFF).to_bytes(4, "little")


def feed_volume(inbox, volume, chunk=PAGE_SIZE):
    """以不超过 64KiB 的分片喂入一整卷并结卷，返回 end() 结果。"""
    for i in range(0, len(volume), chunk):
        inbox.feed(volume[i:i + chunk])
    return inbox.end()


def gen_page(rng):
    """额定用 Random(9173).randbytes 逐页造原样。"""
    return rng.randbytes(PAGE_SIZE)


def make_header(npages):
    """按每段页数列表（1 或 2）构造卷头字节。"""
    n = len(npages)
    hlen = 5 + (n + 7) // 8
    header = bytearray(hlen)
    header[0:4] = b"DB02"
    header[4] = n
    flags = 0
    for i, page_count in enumerate(npages):
        if page_count == 2:
            flags |= 1 << i
        elif page_count != 1:
            raise ValueError("每段只占 1 或 2 页")
    header[5:hlen] = flags.to_bytes(hlen - 5, "little")
    return bytes(header)


def feed_streamed(inbox, rng, npages, chunk=PAGE_SIZE, bad_crc=False):
    """流式喂入一卷：逐页 randbytes 生成，内存中同时只留一页。

    bad_crc=True 时写入被破坏的 CRC。返回 end() 的结果。
    每页喂完立即解除引用，保证 64KiB 瞬时页不跨迭代叠加（配合调用方的
    tracemalloc 预算）。
    """
    header = make_header(npages)
    crc = zlib.crc32(header)
    inbox.feed(header)
    total = sum(npages)
    for _ in range(total):
        page = rng.randbytes(PAGE_SIZE)
        crc = zlib.crc32(page, crc)
        if chunk == PAGE_SIZE:
            inbox.feed(page)
        else:
            for i in range(0, len(page), chunk):
                inbox.feed(page[i:i + chunk])
        del page
        # 64KiB 瞬时页立即归还，避免跨迭代叠高 tracemalloc 峰值
        gc.collect()
    if bad_crc:
        crc ^= 0xDEADBEEF
    inbox.feed((crc & 0xFFFFFFFF).to_bytes(4, "little"))
    return inbox.end()


def physical_page_pattern(physical_page):
    """物理页每 5 页：0、3 成功，1 失败，2、4 在读；末 4 页在读。"""
    if physical_page >= PAGE_COUNT - 4:
        return "read"
    r = physical_page % 5
    if r in (0, 3):
        return "ok"
    if r == 1:
        return "fail"
    return "read"
