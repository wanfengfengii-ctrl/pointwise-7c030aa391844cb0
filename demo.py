#!/usr/bin/env python3
"""demo - 实演 dockburst.Inbox 的受控拒收、续收与原样读回。"""

import gc
import os
import random
import sys
import tracemalloc

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

from dockburst import ARENA_SIZE, PAGE_COUNT, Inbox
from scenario import (RNG_SEED, build_volume, feed_streamed, gen_page,
                      make_rng, physical_page_pattern)


def line(msg):
    print("  " + msg)


def main():
    print("== dockburst 收件箱演示 ==")
    arena = bytearray(ARENA_SIZE)
    rng = make_rng()
    tracemalloc.start()
    inbox = Inbox(arena)

    print("[1] 额定收卷：1 个含 64 单页段的卷（Random(%d).randbytes 逐页造原样）" % RNG_SEED)
    got = feed_streamed(inbox, rng, [1] * PAGE_COUNT)
    assert got == 1
    line("卷 1 收下（64 段）；arena 64 页全占")

    print("[2] 领满 64 段并按物理页模式归还")
    borrowed = []
    while True:
        got = inbox.next()
        if got is None:
            break
        ticket, vol, off, view = got
        assert view.readonly and len(view) == 65536
        borrowed.append((ticket, len(borrowed)))
    n_ok = n_fail = n_read = 0
    for ticket, physical in borrowed:
        kind = physical_page_pattern(physical)
        if kind == "ok":
            assert inbox.done(ticket, True)
            n_ok += 1
        elif kind == "fail":
            assert inbox.done(ticket, False)
            n_fail += 1
        else:
            n_read += 1
    line("成功 %d 页、失败 %d 页（新票重领）、保持在读 %d 页（含末 4 页）"
         % (n_ok, n_fail, n_read))
    old = borrowed[0][0]
    line("旧票 done(%d, True) -> %r" % (old, inbox.done(old, True)))
    redone = 0
    while True:
        got = inbox.next()
        if got is None:
            break
        ticket, vol, off, view = got
        assert inbox.done(ticket, True)
        redone += 1
    line("失败段重领 %d 张并成功还页，腾出 12 组相邻双页" % redone)

    print("[3] 续收 12 个双页段：同文先错 CRC 再正确，逐段核原样")
    rng_verify = random.Random(RNG_SEED)
    for _ in range(PAGE_COUNT):
        rng_verify.randbytes(65536)
    held = []
    for k in range(12):
        replay = random.Random()
        replay.setstate(rng.getstate())
        bad = feed_streamed(inbox, replay, [2], bad_crc=True)
        vol = feed_streamed(inbox, rng, [2])
        ticket, vno, off, view = inbox.next()
        expect_a = (view[:65536] ==
                    memoryview(rng_verify.randbytes(65536)))
        expect_b = (view[65536:] ==
                    memoryview(rng_verify.randbytes(65536)))
        assert expect_a and expect_b
        held.append(ticket)
        del view
        gc.collect()
        line("段 %2d：错CRC->%r，正确->卷号 %d，原样读回一致，票 %d 在借"
             % (k + 1, bad, vol, ticket))
    free_now = bin(~inbox._used & ((1 << PAGE_COUNT) - 1)).count("1")
    line("12 双页全部在借，占 24 页，剩余空闲 %d 页" % free_now)
    for ticket in held:
        assert inbox.done(ticket, True)
    line("12 双页逐一还页完成")

    print("[3b] 排不下的好卷 -> full（拒收无新件、不占号）")
    line("含 13 个双页段的卷 end()=%r（只有 12 个独立 2 页连续块）"
         % feed_streamed(inbox, rng, [2] * 13))
    double_vol = feed_streamed(inbox, rng, [2])
    line("双页好卷仍可收下，end()=卷号 %r" % double_vol)
    single_vol = feed_streamed(inbox, rng, [1])
    line("单页好卷仍可收下，end()=卷号 %r" % single_vol)
    while True:
        got = inbox.next()
        if got is None:
            break
        assert inbox.done(got[0], True)

    # 预算只约束额定场景（arena 与备料在启动前完成）；到此停止追踪，
    # 拒收实演里整卷构造的瞬时大对象不计入峰值增量。
    _, peak = tracemalloc.get_traced_memory()
    tracemalloc.stop()
    print("[4] 内存预算：额定场景 tracemalloc 峰值增量 %d 字节（预算 262144）"
          % peak)
    assert peak <= 256 * 1024

    print("[5] 受控拒收实演（独立 inbox）")
    ib = Inbox(bytearray(ARENA_SIZE))
    page = gen_page(make_rng())
    good = build_volume([page])
    cases = {
        "坏魔数": b"XX02" + good[4:],
        "段数为0": good[:4] + b"\x00" + good[5:],
        "非零补位": bytes(good[:5] + b"\x80" + good[6:]),
        "截断CRC": good[:-1],
        "尾随字节": good + b"\x00",
        "错CRC": bytes(good[:-1] + bytes([good[-1] ^ 0xFF])),
    }
    for name, data in cases.items():
        ib2 = Inbox(bytearray(ARENA_SIZE))
        ib2.feed(data)
        line("%-6s -> end()=%r，不占号、不留页" % (name, ib2.end()))
    ib.feed(good)
    line("同实例续收合法卷 -> end()=%r（拒收不影响后续收卷）" % ib.end())

    print("== 演示完成 ==")
    return 0


if __name__ == "__main__":
    sys.exit(main())
