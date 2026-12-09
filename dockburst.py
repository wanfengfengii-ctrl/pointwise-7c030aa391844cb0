"""dockburst - 在固定 64 个 64KiB 页的 arena 上实现卷式收件箱。

卷线格式（小端）：
    魔数 b"DB02" | u8 段数 N(1..64) | 段页标志位(每段 1 位, 低位先, 补零到字节界)
    | 各段原样正文(每段占连续 1 或 2 个物理页) | u32 CRC32(覆盖此前全部字节)

公开接口：
    Inbox(arena).feed(bytes)   分片喂入，单片不超过 64KiB
    Inbox(arena).end()         结卷，返回从 1 起的连续卷号；坏卷 "bad"，排不下 "full"
    Inbox(arena).next()        按卷号、正文偏移领待领段，返回 (票, 卷号, 偏移, 只读视图)
    Inbox(arena).done(票, ok)  有效票 True/失败重领/旧票 False 无变化
"""

import zlib

PAGE_SIZE = 1 << 16          # 64KiB
PAGE_COUNT = 64
ARENA_SIZE = PAGE_SIZE * PAGE_COUNT
MAGIC = b"DB02"
CRC_LEN = 4

# 收卷状态机阶段
_PHASE_HEADER = 0
_PHASE_BODY = 1
_PHASE_CRC = 2
_PHASE_DONE = 3      # 完整收讫，只允许结卷
_PHASE_DRAIN = 4     # 已判定坏卷，排空到 end()

# 段记录状态
_PENDING = 0
_BORROWED = 1


class Inbox:
    def __init__(self, arena):
        if not isinstance(arena, bytearray) or len(arena) != ARENA_SIZE:
            raise ValueError("arena 必须是恰好 %d 字节的 bytearray" % ARENA_SIZE)
        self._arena = arena
        self._used = 0                 # 已占物理页位图
        self._segs = []                # 待领/在借段记录，按卷号与正文偏移有序
        self._next_vol = 1
        self._ticket_seq = 0
        self._active = None            # 当前在收卷

    # ------------------------------------------------------------------ 页位
    def _alloc_pages(self, n):
        """首次适配分配 n 个连续页，返回起始物理页号；排不下返回 -1。"""
        used = self._used
        for start in range(PAGE_COUNT - n + 1):
            mask = ((1 << n) - 1) << start
            if not (used & mask):
                self._used = used | mask
                return start
        return -1

    def _free_pages(self, page, n):
        self._used &= ~(((1 << n) - 1) << page)

    # ------------------------------------------------------------------ 收卷
    def feed(self, data):
        """喂入一片 bytes-like（调用方保证单片 <= 64KiB）。"""
        if not data:
            return
        if self._active is None:
            self._active = {"phase": _PHASE_HEADER, "hdr": bytearray(),
                            "bad": False}
        a = self._active
        mv = memoryview(data)
        pos, length = 0, len(mv)

        while pos < length:
            phase = a["phase"]

            if phase == _PHASE_DRAIN:
                # 坏卷无法再定界，丢弃本卷剩余全部字节
                pos = length
                continue

            if phase == _PHASE_HEADER:
                hdr = a["hdr"]
                if len(hdr) < 5:
                    take = min(5 - len(hdr), length - pos)
                    hdr.extend(mv[pos:pos + take])
                    pos += take
                    if len(hdr) < 5:
                        continue
                n = hdr[4]
                if not 1 <= n <= PAGE_COUNT:
                    self._fail_header(a)
                    continue
                hlen = 5 + (n + 7) // 8
                if len(hdr) < hlen:
                    take = min(hlen - len(hdr), length - pos)
                    hdr.extend(mv[pos:pos + take])
                    pos += take
                    if len(hdr) < hlen:
                        continue
                self._parse_header(a, hlen)
                continue

            if phase == _PHASE_BODY:
                i = a["seg_i"]
                take = min(length - pos, a["seg_left"])
                chunk = mv[pos:pos + take]
                # CRC 随收随算，覆盖头与全部正文（不含尾部 CRC 字段）
                a["crc"] = zlib.crc32(chunk, a["crc"])
                page = a["pages"][i]
                if page >= 0:
                    off = page * PAGE_SIZE + (a["sizes"][i] - a["seg_left"])
                    self._arena[off:off + take] = chunk
                a["seg_left"] -= take
                pos += take
                if a["seg_left"] == 0:
                    i += 1
                    a["seg_i"] = i
                    if i < a["n"]:
                        a["seg_left"] = a["sizes"][i]
                    else:
                        a["phase"] = _PHASE_CRC
                        a["crc_buf"] = bytearray()
                continue

            if phase == _PHASE_CRC:
                buf = a["crc_buf"]
                take = min(CRC_LEN - len(buf), length - pos)
                buf.extend(mv[pos:pos + take])
                pos += take
                if len(buf) == CRC_LEN:
                    a["crc_field"] = int.from_bytes(buf, "little")
                    a["phase"] = _PHASE_DONE
                continue

            # _PHASE_DONE：完整卷之后又出现尾随字节
            a["bad"] = True
            a["phase"] = _PHASE_DRAIN
            pos = length

    def _parse_header(self, a, hlen):
        hdr = a["hdr"]
        if hdr[0:4] != MAGIC:
            self._fail_header(a)
            return
        n = hdr[4]
        if not 1 <= n <= PAGE_COUNT:
            self._fail_header(a)
            return
        flags = hdr[5:hlen]
        if n & 7 and flags[-1] & (0xFF << (n & 7)):
            # 标志位补零区出现非零位
            self._fail_header(a)
            return
        flag_int = int.from_bytes(flags, "little")

        sizes, pages, offs, npages = [], [], [], []
        body_off = 0
        full = False
        for i in range(n):
            page_count = 1 + ((flag_int >> i) & 1)
            npages.append(page_count)
            sizes.append(page_count * PAGE_SIZE)
            offs.append(body_off)
            body_off += page_count * PAGE_SIZE
            if full:
                pages.append(-1)
            else:
                page = self._alloc_pages(page_count)
                if page < 0:
                    full = True
                    pages.append(-1)
                else:
                    pages.append(page)

        a.update(n=n, hlen=hlen, sizes=sizes, npages=npages, pages=pages,
                 offs=offs, full=full, phase=_PHASE_BODY, seg_i=0,
                 seg_left=sizes[0], crc=zlib.crc32(hdr))

    @staticmethod
    def _fail_header(a):
        a["bad"] = True
        a["phase"] = _PHASE_DRAIN

    def end(self):
        """结卷。无在收卷返回 None；坏卷 'bad'；好卷但排不下 'full'；否则卷号。"""
        a = self._active
        if a is None:
            return None
        self._active = None

        if a["bad"] or a["phase"] != _PHASE_DONE:
            # 截断（头/正文/CRC 未齐）或已标记的坏卷
            self._release(a)
            return "bad"
        if (a["crc"] & 0xFFFFFFFF) != a["crc_field"]:
            self._release(a)
            return "bad"
        if a["full"]:
            self._release(a)
            return "full"

        vol = self._next_vol
        self._next_vol += 1
        for i in range(a["n"]):
            self._segs.append({
                "vol": vol,
                "off": a["offs"][i],
                "page": a["pages"][i],
                "npages": a["npages"][i],
                "state": _PENDING,
                "ticket": 0,
            })
        return vol

    def _release(self, a):
        """拒收时归还本卷已预留的全部物理页。"""
        pages = a.get("pages")
        if not pages:
            return
        for page, size in zip(pages, a["sizes"]):
            if page >= 0:
                self._free_pages(page, size // PAGE_SIZE)

    # ------------------------------------------------------------------ 领还
    def next(self):
        """按卷号、正文零起偏移领取最早的待领段；无则 None。"""
        for rec in self._segs:
            if rec["state"] == _PENDING:
                self._ticket_seq += 1
                ticket = self._ticket_seq
                rec["state"] = _BORROWED
                rec["ticket"] = ticket
                start = rec["page"] * PAGE_SIZE
                view = memoryview(self._arena)[
                    start:start + rec["npages"] * PAGE_SIZE].toreadonly()
                return ticket, rec["vol"], rec["off"], view
        return None

    def done(self, ticket, ok):
        """有效票返回 True：ok 成功还页；ok=False 原段以新票重领。旧票 False 无变化。"""
        for idx, rec in enumerate(self._segs):
            if rec["state"] == _BORROWED and rec["ticket"] == ticket:
                if ok:
                    self._free_pages(rec["page"], rec["npages"])
                    del self._segs[idx]
                else:
                    rec["state"] = _PENDING
                    rec["ticket"] = 0
                return True
        return False
