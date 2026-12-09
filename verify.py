#!/usr/bin/env python3
"""verify - 对 dockburst.Inbox 的完整自检，失败以非零退出码报告。"""

import gc
import os
import random
import sys
import tracemalloc

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

from dockburst import ARENA_SIZE, PAGE_COUNT, PAGE_SIZE, Inbox
from scenario import (RNG_SEED, build_volume, feed_streamed, feed_volume,
                      gen_page, make_rng, physical_page_pattern)

MEM_BUDGET = 256 * 1024


class CheckFailure(AssertionError):
    pass


def check(cond, msg):
    if not cond:
        raise CheckFailure(msg)


def expect(actual, wanted, msg):
    if actual != wanted:
        raise CheckFailure("%s：期望 %r，实际 %r" % (msg, wanted, actual))


# ---------------------------------------------------------------- 额定场景
def run_rated():
    # arena 在 tracemalloc 启动前备好，不计入峰值增量
    arena = bytearray(ARENA_SIZE)
    rng = make_rng()

    tracemalloc.start()
    try:
        inbox = Inbox(arena)

        # 1) 一个含 64 个单页段的卷，逐页流式喂入，占满全部物理页
        result = feed_streamed(inbox, rng, [1] * PAGE_COUNT)
        expect(result, 1, "64 段卷应为卷号 1")
        check(inbox._used == (1 << PAGE_COUNT) - 1, "64 段应占满 64 页")

        # 2) 领满 64 段；物理页按每 5 页 0/3 成功、1 失败、其余及末 4 页在读
        borrowed = []   # (ticket, physical_page, seg_index)
        for seg_i in range(PAGE_COUNT):
            got = inbox.next()
            check(got is not None, "应能领取全部 64 段")
            ticket, vol, off, view = got
            expect(vol, 1, "64 段同属卷 1")
            expect(off, seg_i * PAGE_SIZE, "正文偏移应零起连续")
            check(len(view) == PAGE_SIZE, "单页段视图长 64KiB")
            check(view.readonly, "视图必须只读")
            physical = seg_i   # 首适配下单页段按物理顺序摆放
            borrowed.append((ticket, physical))
        check(inbox.next() is None, "领满后 next() 应为 None")
        expect(len(borrowed), PAGE_COUNT, "在借段数为 64")

        ok_pages, fail_pages, read_pages = [], [], []
        for ticket, physical in borrowed:
            kind = physical_page_pattern(physical)
            if kind == "ok":
                check(inbox.done(ticket, True) is True, "有效票 done 应 True")
                ok_pages.append(physical)
            elif kind == "fail":
                check(inbox.done(ticket, False) is True, "失败 done 应 True")
                fail_pages.append(physical)
            else:
                read_pages.append(physical)
        expect(len(ok_pages), 24, "成功页计数")
        expect(len(fail_pages), 12, "失败页计数")
        expect(len(read_pages), 28, "在读页计数")
        # 旧票一律无效且无变化
        old_ticket = borrowed[0][0]
        check(inbox.done(old_ticket, True) is False, "旧票应 False")
        check(inbox.done(old_ticket, False) is False, "旧票失败也应 False")

        # 失败段以新票重领（内容此刻不重取 RNG，保持流同步）
        retickets = []
        for _ in fail_pages:
            got = inbox.next()
            check(got is not None, "失败段应可重领")
            ticket, vol, off, view = got
            check(view.readonly, "重领视图仍只读")
            retickets.append((ticket, view))
        check(inbox.next() is None, "重领后其余段仍在读，无待领")

        # 3) 重领段成功还页，腾出 12 组相邻双页
        for ticket, _view in retickets:
            check(inbox.done(ticket, True) is True, "重领后成功应 True")
        # 此时空闲页为 24 张成功页 + 12 张原失败页，恰好 12 组相邻对
        free_bits = ~inbox._used & ((1 << PAGE_COUNT) - 1)
        pairs = [p for p in range(PAGE_COUNT - 1)
                 if free_bits & (3 << p) == (3 << p)]
        expect(len(pairs), 12, "应腾出 12 组相邻双页")

        # 4) 续收 12 个双页段：同文先错 CRC（bad、不占号）再正确；逐段核原样
        rng_verify = random.Random(RNG_SEED)
        # 先消耗掉前 64 页的随机流，使校验 RNG 与生成 RNG 对齐
        for _ in range(PAGE_COUNT):
            rng_verify.randbytes(PAGE_SIZE)

        first_vol = 2
        held = []   # 续收期间全部在借，模拟 12 卷并存
        for k in range(12):
            # 同文错 CRC 用独立重放 RNG：内容与好卷完全相同，主 RNG 只推进一次
            replay = random.Random()
            replay.setstate(rng.getstate())
            expect(feed_streamed(inbox, replay, [2], bad_crc=True), "bad",
                   "错 CRC 应判 bad")
            # 正确 -> 收下，卷号连续
            expect(feed_streamed(inbox, rng, [2]), first_vol + k,
                   "正确双页段应连续占号")

            got = inbox.next()
            check(got is not None, "双页段应立即可领")
            ticket, vol, off, view = got
            expect(vol, first_vol + k, "双页段卷号")
            expect(off, 0, "单段卷正文偏移为 0")
            check(len(view) == 2 * PAGE_SIZE, "双页段视图长 128KiB")
            check(view.readonly, "双页段视图只读")
            # 用 memoryview 零拷贝比较，避免把整页物化成 bytes 叠高峰值
            check(view[:PAGE_SIZE] == memoryview(rng_verify.randbytes(PAGE_SIZE)),
                  "双页段前半页原样")
            check(view[PAGE_SIZE:] == memoryview(rng_verify.randbytes(PAGE_SIZE)),
                  "双页段后半页原样")
            held.append(ticket)
            del view, got
            gc.collect()
        # 12 双页全部在借，占 24 页：36 - 24 = 12
        check(bin(~inbox._used & ((1 << PAGE_COUNT) - 1)).count("1") == 12,
              "12 双页并存后应剩 12 张空闲页（在借期）")
        for ticket in held:
            check(inbox.done(ticket, True) is True, "双页段成功还页")

        # 12 双页还页后，回到 36 张空闲页（24 成功页 + 12 原失败页）
        free_bits = ~inbox._used & ((1 << PAGE_COUNT) - 1)
        check(bin(free_bits).count("1") == 36, "还页后应恢复 36 张空闲页")

        # 排不下的好卷 -> full：此时只有 12 个独立 2 页连续块（各被在读页隔开），
        # 13 个双页段的卷无处安放，不占号不留页
        expect(feed_streamed(inbox, rng, [2] * 13), "full",
               "13 双页段卷应 full")
        check(bin(~inbox._used & ((1 << PAGE_COUNT) - 1)).count("1") == 36,
              "full 后空闲页数不变")
        # 双页好卷仍可收下（存在 2 页连续块），卷号继续连续
        expect(feed_streamed(inbox, rng, [2]), 14, "双页好卷应占下一卷号")
        # 单页好卷也可收下
        expect(feed_streamed(inbox, rng, [1]), 15, "单页好卷应占下一卷号")
        check(bin(~inbox._used & ((1 << PAGE_COUNT) - 1)).count("1") == 33,
              "续收两卷在借时应剩 33 张空闲页")
        while True:
            got = inbox.next()
            if got is None:
                break
            check(got[1] in (14, 15) and got[2] == 0, "续收卷可领且偏移为 0")
            check(inbox.done(got[0], True) is True, "续收卷可还页")
        check(bin(~inbox._used & ((1 << PAGE_COUNT) - 1)).count("1") == 36,
              "续收卷还页后应恢复 36 张空闲页")

        _, peak = tracemalloc.get_traced_memory()
    finally:
        tracemalloc.stop()
    return peak


# ---------------------------------------------------------------- 拒收等杂项
def run_rejections():
    arena = bytearray(ARENA_SIZE)
    inbox = Inbox(arena)
    rng = make_rng()
    expect(feed_volume(inbox, build_volume([gen_page(rng)])), 1,
           "对照卷 1 应收下")

    def raw_reject(data, msg, chunk=PAGE_SIZE):
        ib = Inbox(bytearray(ARENA_SIZE))
        for i in range(0, len(data), chunk):
            ib.feed(data[i:i + chunk])
        expect(ib.end(), "bad", msg)
        check(ib._used == 0, msg + "：拒收不得留页")
        check(ib.next() is None, msg + "：拒收不得产生段")

    page = gen_page(rng)
    good = build_volume([page])

    raw_reject(b"XX02" + good[4:], "坏魔数")
    raw_reject(good[:4] + b"\x00" + good[5:], "段数为 0")
    raw_reject(good[:4] + b"\x41" + good[5:], "段数超 64")
    # 标志位补零区非零（n=1 时首标志字节高位有值）
    bad_pad = bytearray(good)
    bad_pad[5] = 0x80
    raw_reject(bytes(bad_pad), "非零补位")
    raw_reject(good[:-1], "截断 CRC")
    raw_reject(good[:-PAGE_SIZE], "截断正文")
    raw_reject(good + b"\x00", "尾随字节")
    corrupt = bytearray(good)
    corrupt[-1] ^= 0xFF
    raw_reject(bytes(corrupt), "错 CRC")
    # 分片再小也必须定界正确
    raw_reject(b"XX02" + good[4:], "坏魔数（16 字节分片）", chunk=16)
    # 好卷用小分片不应误判
    ib = Inbox(bytearray(ARENA_SIZE))
    expect(feed_volume(ib, good, chunk=16), 1, "16 字节分片好卷应收下")

    # 头部分片喂入
    ib = Inbox(bytearray(ARENA_SIZE))
    for b in good[:13]:
        ib.feed(bytes([b]))
    ib.feed(good[13:])
    expect(ib.end(), 1, "逐字节头部喂入应收下")

    # 双段卷的坏 CRC 与 full 行为
    two = build_volume([page, gen_page(rng)])
    ib2 = Inbox(bytearray(ARENA_SIZE))
    corrupt_two = bytearray(two)
    corrupt_two[-1] ^= 0x01
    expect(feed_volume(ib2, bytes(corrupt_two)), "bad", "双段错 CRC")
    expect(feed_volume(ib2, two), 1, "坏卷不占号，后到好卷仍为卷 1")
    # 占满后：坏卷 bad、好卷 full，均不占号
    rng2 = make_rng()
    ib3 = Inbox(bytearray(ARENA_SIZE))
    for i in range(PAGE_COUNT):
        expect(feed_streamed(ib3, rng2, [1]), i + 1, "占满用卷号")
    expect(feed_streamed(ib3, rng2, [1], bad_crc=True), "bad", "满时坏卷 bad")
    expect(feed_streamed(ib3, rng2, [1]), "full", "满时好卷 full")
    expect(feed_streamed(ib3, rng2, [2]), "full", "满时双页卷 full")
    check(ib3.next() is not None and ib3._next_vol == PAGE_COUNT + 1,
          "拒收/full 不得占号")

    # 空 inbox 行为
    ib4 = Inbox(bytearray(ARENA_SIZE))
    check(ib4.end() is None, "无卷时 end() 为 None")
    check(ib4.next() is None, "空 inbox next() 为 None")
    check(ib4.done(999, True) is False, "无票时 done 为 False")
    ib4.feed(b"")
    check(ib4.end() is None, "空 feed 不产生卷")

    # 构造校验
    for bad_arena in (b"x" * ARENA_SIZE, bytearray(ARENA_SIZE - 1), None):
        try:
            Inbox(bad_arena)
        except (ValueError, TypeError):
            pass
        else:
            raise CheckFailure("非法 arena 应拒绝")

    # 只读视图不可写
    ib5 = Inbox(bytearray(ARENA_SIZE))
    expect(feed_volume(ib5, build_volume([gen_page(rng)])), 1, "只读视图用卷")
    _ticket, _vol, _off, view = ib5.next()
    try:
        view[0] = 0
    except TypeError:
        pass
    else:
        raise CheckFailure("只读 memoryview 必须拒绝写入")


def main():
    peak = run_rated()
    if peak > MEM_BUDGET:
        raise CheckFailure(
            "tracemalloc 峰值增量 %d 字节超过预算 %d 字节" % (peak, MEM_BUDGET))
    run_rejections()
    print("OK: 全部检查通过")
    print("  额定场景 tracemalloc 峰值增量: %d 字节 (预算 %d)" %
          (peak, MEM_BUDGET))
    return 0


if __name__ == "__main__":
    try:
        sys.exit(main())
    except CheckFailure as exc:
        print("FAIL:", exc, file=sys.stderr)
        sys.exit(1)
