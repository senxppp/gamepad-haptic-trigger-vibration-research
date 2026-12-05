"""
PCEN 包络前端（从 flydigi-xhaptics-bridge/usbip_apex6.py 移植）
================================================================

本模块把新桥接仓内联在 0x57 解码里的“去直流 → 低通 → 包络 RMS → PCEN 自适应
增益 → 瞬态自适应基线 + 闩锁”算法抽成独立、可离线测试的纯计算模块，不依赖
usbip、HID、线程或时间戳；帧时间由调用方传入（``now`` 秒），便于假时钟回归。

算法对应源仓：
- ``_level_from_rms`` → :func:`level_from_rms`
- ``_pcen_level`` → :func:`pcen_level`
- ``_pcen_channel`` / ``_57_STATE`` → :class:`PcenChannel`
- ``_57_reset`` → :meth:`PcenChannel.reset`

输入约定：每通道一帧的样本序列（int8 有符号电平，0x57 子帧解码后的值），
长度与源仓一致为 8；模块内部按样本做直流跟踪和一阶低通。输出为 0..255 马达
电平。配置 ``cfg_get`` 可以是 dict，也可以是返回 dict 的 callable（与源仓接口
保持一致，便于热加载）。
"""

from __future__ import annotations

import math
from collections import deque
from typing import Callable, Dict, List, Optional, Sequence, Union

CfgSource = Union[Dict[str, object], Callable[[], Dict[str, object]]]

DEFAULTS: Dict[str, object] = {
    "threshold": 3.0,          # int8 单位 RMS 门限
    "strength": 100,           # %，全局强度
    "pcm_gain": 150,           # 100..200，旧固定曲线增益（非 PCEN 路径用）
    "k5_rotor_gain": 0,        # 1=合并单级转子曲线，0=旧两级增益
    "k5_floor": 60,            # 转子起转高度 0..254
    "k5_gamma": 0.6,           # 幂曲线指数
    "k5_knee": 215,            # 软限幅起点
    # ---- PCEN 前端 ----
    "k5_lpf_hz": 100.0,        # 一阶低通截止（样本率按 1kHz 计）
    "k5_dc_g": 0.005,          # 直流跟踪系数
    "k5_pcen_alpha": 0.9,      # 床电平归一指数
    "k5_pcen_alpha_hit": 0.5,  # 瞬态归一指数（打击对比度）
    "k5_pcen_nmax": 6.0,       # 归一化刻度：norm 几倍床电平到 tanh(1) 半饱和
    "k5_pcen_eps": 1.0,         # 分母地板
    # ---- 瞬态自适应基线 ----
    "k5_transient_adaptive": 1,
    "k5_transient_k": 2.5,
    "k5_transient_floor": 3.0,
    "k5_ema_alpha": 0.04,
    "k5_transient_hold_ms": 140.0,
}

_WIN = 16  # 与源仓 _57_WIN 一致：基线环形缓冲长度


def _cfg_value(cfg_get: CfgSource, key: str, default: object) -> object:
    c = cfg_get() if callable(cfg_get) else cfg_get
    return c.get(key, default)


def level_from_rms(rms: float, cfg_get: CfgSource, rotor: bool = False) -> int:
    """RMS(0..127) → 马达电平 0..255（源仓 ``_level_from_rms`` 移植）。

    rotor=False（扳机通道 / 回滚模式）：门限 → 压缩曲线 → 强度缩放。
    rotor=True 且 ``k5_rotor_gain=1``：单级转子曲线，floor..255 幂曲线 + tanh
    软限幅。
    """
    threshold = float(_cfg_value(cfg_get, "threshold", DEFAULTS["threshold"]))
    if rms < threshold:
        return 0

    strength = float(_cfg_value(cfg_get, "strength", DEFAULTS["strength"]))
    if rotor and int(_cfg_value(cfg_get, "k5_rotor_gain", DEFAULTS["k5_rotor_gain"])):
        thr = threshold
        x = min(1.0, (rms - thr) / max(1.0, 127.0 - thr))
        floor = min(254.0, max(0.0, float(_cfg_value(cfg_get, "k5_floor", DEFAULTS["k5_floor"]))))
        gamma = min(2.0, max(0.1, float(_cfg_value(cfg_get, "k5_gamma", DEFAULTS["k5_gamma"]))))
        out = (floor + (255.0 - floor) * x ** gamma) * strength / 100.0
        knee = min(254.0, max(1.0, float(_cfg_value(cfg_get, "k5_knee", DEFAULTS["k5_knee"]))))
        if out > knee:
            out = knee + (255.0 - knee) * math.tanh(
                (out - knee) / max(1.0, 255.0 - knee))
        return max(0, min(255, int(round(out))))

    x = rms / 127.0
    g = min(200, max(100, float(_cfg_value(cfg_get, "pcm_gain", DEFAULTS["pcm_gain"]))))
    # scaleApex6Pcm 归一化：满幅 x=1 → 127
    out127 = 127.0 * g * x / (100.0 + (g - 100) * x)
    out127 = min(127.0, out127 * strength / 100.0)
    return min(255, int(round(out127 * 255.0 / 127.0)))


def pcen_level(rms_f: float, ema_slow: float, cfg_get: CfgSource,
               alpha: Optional[float] = None) -> int:
    """PCEN 自适应增益映射：滤波 RMS + 通道慢均值 → 0..255（源仓 ``_pcen_level``）。

    双指数：床用 ``k5_pcen_alpha``（平滑自适应），瞬态用 ``k5_pcen_alpha_hit``
    （保留绝对对比度）。输出 floor..255 的 tanh 软压缩，重打击渐近 255 不硬裁。
    """
    threshold = float(_cfg_value(cfg_get, "threshold", DEFAULTS["threshold"]))
    if rms_f < threshold:
        return 0

    a = alpha if alpha is not None else float(
        _cfg_value(cfg_get, "k5_pcen_alpha", DEFAULTS["k5_pcen_alpha"]))
    a = min(1.0, max(0.3, a))
    nmax = max(0.5, float(_cfg_value(cfg_get, "k5_pcen_nmax", DEFAULTS["k5_pcen_nmax"])))
    eps = max(0.1, float(_cfg_value(cfg_get, "k5_pcen_eps", DEFAULTS["k5_pcen_eps"])))
    norm = rms_f / (eps + max(0.0, ema_slow)) ** a

    floor = min(254.0, max(0.0, float(_cfg_value(cfg_get, "k5_floor", DEFAULTS["k5_floor"]))))
    strength = float(_cfg_value(cfg_get, "strength", DEFAULTS["strength"]))
    out = floor + (255.0 - floor) * math.tanh(max(0.0, norm) / nmax)
    out *= strength / 100.0
    knee = min(254.0, max(1.0, float(_cfg_value(cfg_get, "k5_knee", DEFAULTS["k5_knee"]))))
    if out > knee:
        out = knee + (255.0 - knee) * math.tanh(
            (out - knee) / max(1.0, 255.0 - knee))
    return max(0, min(255, int(round(out))))


class PcenChannel:
    """单通道 PCEN 前端状态机（源仓 ``_pcen_channel`` + ``_57_STATE`` 移植）。

    每帧调用 :meth:`process`，传入该通道样本序列和当前时间（秒，假时钟可自增）。
    通道状态（直流/低通、EMA 基线、环形缓冲、闩锁）全部保存在实例上，多通道
    各自 new 一个实例即可；``reset`` 归零基线，用于测试隔离。
    """

    def __init__(self, cfg_get: CfgSource):
        self._cfg = cfg_get
        self.reset()

    def reset(self) -> None:
        self.ring: deque[float] = deque(maxlen=_WIN)
        self.ema: float = 0.0
        self.hold_until: float = 0.0
        self.latched: int = 0
        self.dc: float = 0.0
        self.lp: float = 0.0

    def _get(self, key: str, default: object) -> object:
        return _cfg_value(self._cfg, key, default)

    def process(self, vals: Sequence[float], now: float) -> int:
        """一帧样本 → 0..255 电平。

        vals：本帧样本（源仓为 8 个子帧电平）；now：当前时间（秒）。
        """
        dc = self.dc
        lp = self.lp
        sample_rate = 1000.0  # 源仓通道采样率 1kHz（0x57 子帧 1ms 切片）
        a_lp = 1.0 - math.exp(-2.0 * math.pi *
                              float(self._get("k5_lpf_hz", DEFAULTS["k5_lpf_hz"])) / sample_rate)
        g_dc = float(self._get("k5_dc_g", DEFAULTS["k5_dc_g"]))

        filt: List[float] = []
        for x in vals:
            dc += g_dc * (x - dc)            # 直流跟踪（去直流 = 减去慢均值）
            lp += a_lp * ((x - dc) - lp)     # 一阶低通
            filt.append(lp)
        self.dc, self.lp = dc, lp

        rms8 = (sum(v * v for v in filt) / max(1, len(filt))) ** 0.5
        rms2 = ((filt[-1] ** 2 + filt[-2] ** 2) / 2.0) ** 0.5 if len(filt) >= 2 else rms8

        # 播种慢均值：首个非静音包直接用当前电平起步，避免 ema≈0 时全饱和爆冲
        if not self.ema and rms8 > 0:
            self.ema = rms8

        a = pcen_level(rms8, self.ema, self._cfg)
        if len(filt) < 2:
            return a

        ema = self.ema
        if now < self.hold_until:
            self.ring.append(rms8)
            alpha_e = max(0.005, min(0.5, float(
                self._get("k5_ema_alpha", DEFAULTS["k5_ema_alpha"]))))
            self.ema = ema + alpha_e * (rms8 - ema)
            return self.latched if self.latched > a else a

        sd = 0.0
        if len(self.ring) >= 4:
            mu = sum(self.ring) / len(self.ring)
            sd = (sum((x - mu) ** 2 for x in self.ring) / len(self.ring)) ** 0.5
        hit = ((rms2 - ema) > max(
            float(self._get("k5_transient_floor", DEFAULTS["k5_transient_floor"])),
            float(self._get("k5_transient_k", DEFAULTS["k5_transient_k"])) * sd)
               and rms2 > rms8)

        self.ring.append(rms8)
        alpha_e = max(0.005, min(0.5, float(
            self._get("k5_ema_alpha", DEFAULTS["k5_ema_alpha"]))))
        self.ema = ema + alpha_e * (rms8 - ema)

        if hit:
            b = pcen_level(rms2, self.ema, self._cfg,
                            alpha=float(self._get(
                                "k5_pcen_alpha_hit", DEFAULTS["k5_pcen_alpha_hit"])))
            if b > a:
                self.hold_until = now + float(
                    self._get("k5_transient_hold_ms", DEFAULTS["k5_transient_hold_ms"])) / 1000.0
                self.latched = b
                return b
        return a
