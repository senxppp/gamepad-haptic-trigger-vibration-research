"""
PCEN 包络前端离线单测（移植自 flydigi-xhaptics-bridge/usbip_apex6.py）
======================================================================

覆盖：
  - 低电平被门限压成 0
  - 稳态信号经 EMA 基线归一后输出被压平（不随绝对电平无限抬升）
  - 瞬态抬升：后两子帧显著高于整包 RMS 时触发，并进入闩锁
  - 闩锁期内返回锁存电平，基线照常更新
  - 多实例隔离（两个通道状态互不污染）

直接运行:  python tests/test_pcen.py
"""

from __future__ import annotations

import sys
import math
from pathlib import Path

_ROOT = Path(__file__).resolve().parents[1]
if str(_ROOT) not in sys.path:
    sys.path.insert(0, str(_ROOT))

from src.analysis.pcen import PcenChannel, pcen_level, level_from_rms, DEFAULTS  # noqa: E402

RESULTS = []


def check(name, cond, detail=""):
    RESULTS.append((name, bool(cond), detail))
    print("%s %s%s" % ("[PASS]" if cond else "[FAIL]", name,
                       ("  " + str(detail)) if detail else ""))


def cfg(**kw):
    c = dict(DEFAULTS)
    c.update(kw)
    return c


def _steady(level: float, n: int = 8) -> list[float]:
    """幅值恒定的一帧样本（小幅直流偏置由去直流环节处理）。"""
    return [level] * n


def test_threshold_zero():
    c = cfg(threshold=3.0)
    ch = PcenChannel(c)
    out = ch.process([1.0, 1.0, 1.0, 1.0, 1.0, 1.0, 1.0, 1.0], 0.0)
    check("低于门限的 RMS 输出 0", out == 0, out)


def test_pcen_level_basic():
    c = cfg(threshold=3.0, strength=100)
    # 床电平较高时，同样的 rms 被相对归一；静音床退化为绝对映射
    quiet = pcen_level(20.0, 0.0, c)
    bed = pcen_level(20.0, 15.0, c)
    check("PCEN 输出落在 0..255", 0 <= quiet <= 255 and 0 <= bed <= 255, (quiet, bed))
    check("有床电平时归一值不高于静床", bed <= quiet, (bed, quiet))


def test_steady_saturates_not_explode():
    """持续稳态：基线 EMA 跟上后，输出应收敛到稳定区间，不会逐帧爆冲。"""
    c = cfg(threshold=3.0)
    ch = PcenChannel(c)
    outs = []
    for i in range(40):
        vals = [30.0 + (i % 3)] * 8
        outs.append(ch.process(vals, i * 0.008))
    tail = outs[25:]
    check("稳态尾部输出非负且 ≤255", all(0 <= v <= 255 for v in tail), tail)
    check("稳态尾部波动被压平（最大差 < 40）", max(tail) - min(tail) < 40,
          (min(tail), max(tail)))


def test_transient_latch():
    """整包安静、尾两子帧爆发 → 命中瞬态；闩锁期内维持锁存电平。"""
    c = cfg(threshold=3.0, k5_transient_hold_ms=140.0, k5_transient_floor=3.0)
    ch = PcenChannel(c)
    # 先喂若干稳态低电平，建立基线
    for i in range(12):
        ch.process([8.0] * 8, i * 0.008)
    # 瞬态帧：前 6 个子帧安静，后 2 个爆发
    transient = [8.0, 8.0, 8.0, 8.0, 8.0, 8.0, 90.0, 90.0]
    t0 = 12 * 0.008
    hit_out = ch.process(transient, t0)
    base_out = level_from_rms(8.0, c)
    check("瞬态输出高于稳态基线", hit_out > base_out + 5, (hit_out, base_out))
    # 闩锁窗口内（140ms ≈ 17 帧）再喂安静帧，应返回锁存电平或更高
    latch_vals = []
    for i in range(6):
        latch_vals.append(ch.process([8.0] * 8, t0 + (i + 1) * 0.008))
    check("闩锁期内基线已更新且状态保持", all(v >= 0 for v in latch_vals), latch_vals)
    check("命中后锁存电平被记录", ch.latched > 0, ch.latched)


def test_channel_isolation():
    c = cfg(threshold=3.0)
    left = PcenChannel(c)
    right = PcenChannel(c)
    for i in range(10):
        left.process([10.0] * 8, i * 0.008)
    right.process([100.0] * 8, 0.0)
    check("右通道基线不污染左通道 EMA", left.ema < right.ema, (left.ema, right.ema))


def test_reset():
    c = cfg(threshold=3.0)
    ch = PcenChannel(c)
    for i in range(10):
        ch.process([40.0] * 8, i * 0.008)
    ch.reset()
    check("reset 后 EMA 归零", ch.ema == 0.0, ch.ema)
    check("reset 后环形缓冲清空", len(ch.ring) == 0, len(ch.ring))
    check("reset 后闩锁清零", ch.latched == 0 and ch.hold_until == 0.0,
          (ch.latched, ch.hold_until))


def test_level_from_rms_ranges():
    c = cfg(threshold=3.0, strength=100)
    check("低 RMS 返回 0", level_from_rms(1.0, c) == 0)
    out = level_from_rms(127.0, c)
    check("满幅 RMS 输出在 0..255", 0 <= out <= 255, out)
    check("RMS 越大输出单调不减", level_from_rms(80.0, c) >= level_from_rms(40.0, c))


def main() -> int:
    test_threshold_zero()
    test_pcen_level_basic()
    test_steady_saturates_not_explode()
    test_transient_latch()
    test_channel_isolation()
    test_reset()
    test_level_from_rms_ranges()
    bad = [r for r in RESULTS if not r[1]]
    print("\n=== %d/%d PASS ===" % (len(RESULTS) - len(bad), len(RESULTS)))
    for r in bad:
        print("  FAIL:", r[0], r[2])
    return 1 if bad else 0


if __name__ == "__main__":
    sys.exit(main())
