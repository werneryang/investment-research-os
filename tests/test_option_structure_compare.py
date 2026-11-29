"""scripts/option_structure_compare.py 的离线测试：用合成的期权链和收盘价，不读共享盘。"""

from __future__ import annotations

import importlib.util
import math
from datetime import date, timedelta
from pathlib import Path

import numpy as np
import pandas as pd
import pytest

SPEC = importlib.util.spec_from_file_location(
    "option_structure_compare", Path(__file__).resolve().parents[1] / "scripts" / "option_structure_compare.py")
osc = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(osc)


def bs_call(s, k, t, v):
    if t <= 0:
        return max(s - k, 0.0)
    d1 = (math.log(s / k) + 0.5 * v * v * t) / (v * math.sqrt(t))
    n = lambda x: 0.5 * (1 + math.erf(x / math.sqrt(2)))
    return s * n(d1) - k * n(d1 - v * math.sqrt(t))


def bs_put(s, k, t, v):
    return bs_call(s, k, t, v) - s + k


def make_cache(tmp: Path, drift: float = 0.004, iv: float = 0.30, n_days: int = 45) -> list[date]:
    days, d = [], date(2026, 8, 3)
    while len(days) < n_days:
        if d.weekday() < 5:
            days.append(d)
        d += timedelta(days=1)
    fridays = [x for x in (days[0] + timedelta(days=i) for i in range(200)) if x.weekday() == 4]
    chains, stocks, usable = [], [], []
    for i, d in enumerate(days):
        spot = 100 * (1 + drift) ** i
        stocks.append({"symbol": "SPY", "day": d, "close": spot})
        usable.append({"symbol": "SPY", "day": d, "spot_ok": True, "capture_ok": True})
        cid = 0
        for e in fridays:
            if e <= d or (e - d).days > 130:
                continue
            t = (e - d).days / 365
            for k in np.arange(round(spot * 0.7), round(spot * 1.3) + 1, 1.0):
                for right, f in (("C", bs_call), ("P", bs_put)):
                    mid = f(spot, k, t, iv)
                    cid = hash((e, k, right)) % 10**9
                    bid, ask = max(mid - 0.02, 0.0), mid + 0.02
                    chains.append({"conid": cid, "exp": e, "right": right, "strike": float(k), "bid": bid, "ask": ask,
                                   "iv": iv, "two_sided": bid > 0, "symbol": "SPY", "day": d})
    pd.DataFrame(chains).to_parquet(tmp / "chains.parquet", index=False)
    pd.DataFrame(stocks).to_parquet(tmp / "stocks.parquet", index=False)
    pd.DataFrame(usable).to_parquet(tmp / "usable.parquet", index=False)
    return days


def test_guard_refuses_protected_block_and_pre_start():
    with pytest.raises(ValueError):
        osc.guard(date(2026, 6, 1))
    with pytest.raises(ValueError):
        osc.guard(date(2026, 7, 28))
    osc.guard(date(2026, 7, 29))


def test_spread_payoff_is_capped_at_width():
    assert osc.spread_payoff(90, 100, 110) == 0
    assert osc.spread_payoff(105, 100, 110) == 5
    assert osc.spread_payoff(130, 100, 110) == 10


def test_crossing_interpolates_first_sign_change():
    xs, ys = np.array([0.0, 1.0, 2.0]), np.array([-0.5, 0.5, 1.0])
    assert osc.crossing(xs, ys, from_positive=False) == pytest.approx(0.5)
    assert osc.crossing(xs, -ys, from_positive=True) == pytest.approx(0.5)
    assert osc.crossing(xs, np.array([1.0, 2.0, 3.0]), from_positive=True) is None


def test_realized_vol_uses_only_trailing_window():
    s = pd.Series(100 * np.exp(np.cumsum([0.0] + [0.01, -0.01] * 15)))
    rv = osc.realized_vol(s, 20)
    assert rv.iloc[:20].isna().all()
    assert rv.iloc[25] == pytest.approx(np.std([0.01, -0.01] * 10, ddof=1) * math.sqrt(252))


def test_expanding_percentile_needs_prior_observations():
    x = pd.Series(np.arange(30, dtype=float))
    p = osc.expanding_pct(x, min_prior=20)
    assert p.iloc[:20].isna().all()
    assert p.iloc[25] == 1.0


def test_to_expiry_returns_match_intrinsic_value(tmp_path):
    make_cache(tmp_path)
    book = osc.Book(*osc.load_cache(tmp_path))
    rows, _ = osc.run_to_expiry(book, max(book.sessions))
    df = pd.DataFrame(rows)
    assert {"call", "spread_0.5", "spread_1.0"} <= set(df["structure"])
    r = df[df["structure"] == "call"].iloc[0]
    k1 = round(r["spot"])
    assert r["value"] == pytest.approx(max(r["exit_spot"] - k1, 0), abs=1e-9)
    sp = df[df["structure"] == "spread_1.0"]
    assert (sp["value"] <= sp["width"] + 1e-9).all()
    assert (df["ratio"] == 1.0).all()


def test_early_exit_and_compute_offline(tmp_path):
    make_cache(tmp_path)
    res = osc.compute(tmp_path, boot=False)
    assert set(res["early_exit"]) == {"7", "14", "21"}
    ee = res["early_exit"]["7"]
    assert "low_time" in ee and "ample_time" in ee
    assert ee["low_time"]["sample"]["rows"] > 0
    assert (tmp_path / "result.json").exists() and (tmp_path / "rows.parquet").exists()
    rows = pd.read_parquet(tmp_path / "rows.parquet")
    # 合成路径单边上涨：提前退出时价差的贷方不超过宽度
    sp = rows[(rows["case"] == "early_exit") & rows["structure"].str.startswith("spread")]
    assert (sp["value"] <= sp["width"] + 1e-9).all()
    # 平值 IV 固定，跨式折算的隐含幅度与 σ 同量级（跨式约 0.8σ）
    assert 0.6 < res["to_expiry"]["implied_vs_straddle"]["median_ratio"] < 1.0


def test_paired_diff_is_spread_minus_call():
    df = pd.DataFrame([
        dict(case="a", hold=7, symbol="X", entry="2026-08-03", bucket="b", structure="call", ret=-0.5, m=0.1),
        dict(case="a", hold=7, symbol="X", entry="2026-08-03", bucket="b", structure="spread_1.0", ret=0.2, m=0.1),
    ])
    pr = osc.paired(df)
    assert pr["diff"].iloc[0] == pytest.approx(0.7)
