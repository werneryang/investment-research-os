"""单买 Call 与牛市看涨价差的比较，按“实际走势 ÷ 隐含幅度”和开仓时期权贵贱分组（方法卡
option-expression-instrument-choice 第 3、5 步，方法库缺口 G41）。

用法：

    uv run python scripts/option_structure_compare.py            # 从共享盘读数、写缓存、计算
    uv run python scripts/option_structure_compare.py --offline  # 只用缓存重算

只在本机运行，数字不进公开仓库、不上网站（同 scripts/event_window_returns.py 的先例，用户 2026-11-27 决定）：
- 期权链与股票日线取自 legosmos（用户自己的 IB 行情订阅，只供自用）。路径由环境变量
  IROS_LEGOSMOS_OPTION_CHAIN（指向 view=f4a_p0_enrichment 目录）和 IROS_LEGOSMOS_DAILY_BARS
  （指向 view=daily_bars 目录）给出，也可写在项目根目录 .env。
- 缓存与结果写到 data/option_structure_compare/（不入库）；manifest.json 记下每个输入文件的 SHA-256。
- 受保护区段 2026-05-04 .. 07-28 一律拒读（与数据所在仓库的评估约定一致），样本从 07-29 开始。

口径（参照数据所在仓库 2026-11-26 的 Call 回放笔记，同一组标的、同一套到期档和 σ 定义）：
- 开仓按收盘卖价买、按收盘买价卖；价差的买腿在平值、卖腿在平值上方 k·σ（k = 0.5、1、1.5、2）。
  价差开仓借方 = 买腿卖价 − 卖腿买价；提前退出时贷方 = 买腿买价 − 卖腿卖价，负值按 0 计（原值另存）。
- 隐含幅度 σ = 平值 IV × √(持有天数 / 365)；另算平值跨式中间价 ÷ 现价作敏感性（提前退出时按 √(持有/剩余) 折算）。
- 走势比 m = 持有期实际涨跌 ÷ σ。
- 情形 A：持有 7、14、21 天后卖出，到期档与回放笔记相同；情形 B：持有到期，按到期日收盘价算内在价值，
  持有天数 = 开仓剩余天数（剩余时间 ÷ 持有期 = 1）。
- 期权贵贱：IV ÷ 向后 20 个交易日已实现波动（年化 √252，只用 07-29 以后的收盘价，所以 08 月下旬以前的开仓没有这一项）；
  以及 IV 自身在样本内的扩张窗口分位（同一标的、约 30 天到期的平值 IV，至少 20 个先前观测）。
- 有效样本：每天开仓、持有期重叠、标的相关；不确定性用按开仓周整块重抽的自助法（1000 次）。
"""

from __future__ import annotations

import argparse
import hashlib
import json
import math
import os
import sys
from datetime import date, datetime, timedelta
from pathlib import Path
from zoneinfo import ZoneInfo

import numpy as np
import pandas as pd

ROOT = Path(__file__).resolve().parents[1]
OUT = ROOT / "data" / "option_structure_compare"
ENV_CHAIN = "IROS_LEGOSMOS_OPTION_CHAIN"
ENV_BARS = "IROS_LEGOSMOS_DAILY_BARS"

PROTECTED = (date(2026, 5, 4), date(2026, 7, 28))
START = date(2026, 7, 29)
SYMBOLS = ["SPY", "QQQ", "IWM", "AAPL", "AMD", "AMZN", "GOOGL", "INTC", "META", "MSFT", "NVDA", "TSLA"]
HOLDS = [7, 14, 21]
SHORT_K = [0.5, 1.0, 1.5, 2.0]
SPOT_TOL = 0.005
ATM_TOL = 0.03
LOW_RATIO = 2.2          # 开仓剩余天数 ÷ 持有天数不超过它算“剩余时间低”（回放笔记表 C 的约 2× 以下）
EXPIRY_HOLD = {"w1": (5, 10, 7), "w2": (12, 17, 14), "m1": (19, 24, 21), "m2": (26, 35, 28)}  # 情形 B
M_BINS = [-np.inf, -1.0, -0.5, 0.0, 0.25, 0.5, 0.75, 1.0, 1.5, 2.0, np.inf]
M_COARSE = [-np.inf, 0.0, 0.5, 1.0, 1.5, np.inf]   # 贵贱分组内样本少，用粗档
MIN_N, MIN_N_SUB = 30, 15                          # 每档至少多少笔才参与门槛插值（全样本 / 贵贱分组）
N_BOOT = 1000
SEED = 20261128
ET = ZoneInfo("America/New_York")
CHAIN_COLS = ["conid", "exp", "right", "strike", "bid", "ask", "iv", "two_sided"]


def in_protected(day: date) -> bool:
    return PROTECTED[0] <= day <= PROTECTED[1]


def guard(day: date) -> None:
    if in_protected(day) or day < START:
        raise ValueError(f"拒读：{day} 在受保护区段或样本起点之前")


def expiry_buckets(hold: int) -> dict[str, tuple[int, int, int]]:
    near = {"near": (hold + 1, hold + 7, hold + 3)} if hold < 21 else {}
    return near | {"short": (24, 35, 28), "mid": (42, 63, 49), "long": (77, 120, 84)}


# ---------- 取数（只在联机时） ----------

def env_path(var: str) -> Path:
    path = os.environ.get(var)
    env = ROOT / ".env"
    if not path and env.exists():
        for line in env.read_text().splitlines():
            if line.startswith(f"{var}="):
                path = line.split("=", 1)[1].strip()
    if not path:
        sys.exit(f"缺少 {var}（写在环境变量或项目根目录 .env）")
    p = Path(path)
    if not p.is_dir():
        sys.exit(f"{var} 指向的目录不存在（共享盘是否已挂载？）")
    return p


def sha(p: Path) -> str:
    return hashlib.sha256(p.read_bytes()).hexdigest()


def capture_ok(f: pd.DataFrame, next_day: date | None) -> bool:
    """收盘报价须在下一交易日开盘前采集（数据契约）；没有该列的旧分区按 asof_ts 重算。"""
    if "capture_drift_status" in f:
        vals = set(f["capture_drift_status"].dropna().astype(str))
        return bool(vals) and vals <= {"ok", "late", "ok_or_late"}
    stamps = pd.to_datetime(f["asof_ts"], errors="coerce").dropna()
    if stamps.empty or next_day is None:
        return False
    last = stamps.max()
    last = (last.tz_localize("UTC") if last.tzinfo is None else last).tz_convert(ET)
    return last < datetime(next_day.year, next_day.month, next_day.day, 9, 30, tzinfo=ET)


def fetch() -> None:
    chain_root, bars_root = env_path(ENV_CHAIN), env_path(ENV_BARS)
    manifest: list[dict] = []

    def read(p: Path, kind: str, day: date) -> pd.DataFrame:
        guard(day)
        manifest.append({"file": f"{kind}/{p.relative_to(chain_root if kind == 'chain' else bars_root)}",
                         "sha256": sha(p)})
        return pd.read_parquet(p)

    days = sorted(date.fromisoformat(p.name[5:]) for p in bars_root.glob("date=*")
                  if (p / "symbol=SPY").exists())
    days = [d for d in days if d >= START]
    stocks = []
    for d in days:
        for s in SYMBOLS:
            for p in sorted((bars_root / f"date={d}/symbol={s}").glob("**/*.parquet")):
                b = read(p, "bars", d)
                assert len(b) == 1, f"{s} {d} 应只有一根 K 线"
                stocks.append({"symbol": s, "day": d, "close": float(b.iloc[0]["close"])})
    stocks = pd.DataFrame(stocks)
    close = {(r.symbol, r.day): r.close for r in stocks.itertuples()}

    chains, usable = [], []
    for i, d in enumerate(days):
        nxt = days[i + 1] if i + 1 < len(days) else None
        for s in SYMBOLS:
            files = sorted((chain_root / f"date={d}/underlying={s}").glob("**/*.parquet"))
            if not files:
                continue
            f = pd.concat([read(p, "chain", d) for p in files], ignore_index=True)
            assert set(pd.to_datetime(f["trade_date"]).dt.date) == {d}, f"trade_date 不符 {s} {d}"
            spot = close.get((s, d))
            ok_spot = bool(spot) and abs(f["underlying_close"].median() / spot - 1) <= SPOT_TOL
            ok_cap = capture_ok(f, nxt)
            usable.append({"symbol": s, "day": d, "spot_ok": ok_spot, "capture_ok": ok_cap})
            f = f[~f["snapshot_error"].fillna(False).astype(bool) & (f["multiplier"].astype(float) == 100)
                  & (f["tradingClass"] == s)].copy()
            f["exp"] = pd.to_datetime(f["expiry"].astype(str)).dt.date
            f = f[f["exp"] > d]
            stale = f["quote_is_stale"].fillna(False).astype(bool) if "quote_is_stale" in f else False
            f["two_sided"] = (f["bid"] > 0) & (f["ask"] > f["bid"]) & ~stale
            f = f[CHAIN_COLS].assign(symbol=s, day=d)
            chains.append(f)
    OUT.mkdir(parents=True, exist_ok=True)
    pd.concat(chains, ignore_index=True).to_parquet(OUT / "chains.parquet", index=False)
    stocks.to_parquet(OUT / "stocks.parquet", index=False)
    pd.DataFrame(usable).to_parquet(OUT / "usable.parquet", index=False)
    (OUT / "manifest.json").write_text(json.dumps(
        {"fetched_at": datetime.now(ET).isoformat(timespec="seconds"), "start": str(START),
         "last_session": str(days[-1]), "n_files": len(manifest), "files": manifest}, indent=0))


# ---------- 计算（只用缓存） ----------

def load_cache(out: Path = OUT) -> tuple[pd.DataFrame, pd.DataFrame, pd.DataFrame]:
    chains = pd.read_parquet(out / "chains.parquet")
    stocks = pd.read_parquet(out / "stocks.parquet")
    usable = pd.read_parquet(out / "usable.parquet")
    for t in (chains, stocks, usable):
        t["day"] = pd.to_datetime(t["day"]).dt.date
    chains["exp"] = pd.to_datetime(chains["exp"]).dt.date
    return chains, stocks, usable


def realized_vol(closes: pd.Series, n: int = 20) -> pd.Series:
    """向后 n 个交易日的已实现波动（对数收益，年化 √252）；用到当天收盘为止。"""
    r = np.log(closes).diff()
    return r.rolling(n, min_periods=n).std(ddof=1) * math.sqrt(252)


def expanding_pct(x: pd.Series, min_prior: int = 20) -> pd.Series:
    """当天值在此前样本中的分位（只用先前观测）。"""
    vals = x.to_numpy()
    out = np.full(len(vals), np.nan)
    for i in range(len(vals)):
        prior = vals[:i][~np.isnan(vals[:i])]
        if len(prior) >= min_prior and not np.isnan(vals[i]):
            out[i] = (prior < vals[i]).mean()
    return pd.Series(out, index=x.index)


def spread_payoff(s: float, k1: float, k2: float) -> float:
    return min(max(s - k1, 0.0), k2 - k1)


def pick_expiry(exps, day: date, lo: int, hi: int, pref: int):
    c = sorted((e for e in exps if lo <= (e - day).days <= hi), key=lambda e: (abs((e - day).days - pref), e))
    return c[0] if c else None


def nearest(fe: pd.DataFrame, target: float) -> pd.Series:
    return fe.loc[(fe["strike"] - target).abs().idxmin()]


class Book:
    def __init__(self, chains, stocks, usable):
        self.close = {(r.symbol, r.day): r.close for r in stocks.itertuples()}
        ok = usable[usable["spot_ok"] & usable["capture_ok"]]
        self.ok = {(r.symbol, r.day) for r in ok.itertuples()}
        self.calls = {k: g for k, g in chains[chains["right"] == "C"].groupby(["symbol", "day"])}
        self.puts = {k: g for k, g in chains[chains["right"] == "P"].groupby(["symbol", "day"])}
        self.sessions = sorted(stocks.loc[stocks["symbol"] == "SPY", "day"].unique())
        self.richness = self._richness(stocks)

    def _richness(self, stocks):
        rows = []
        for s, g in stocks.groupby("symbol"):
            g = g.sort_values("day").set_index("day")
            rv = realized_vol(g["close"])
            iv30 = pd.Series({d: self.atm_iv(s, d, 20, 45, 30) for d in g.index}, dtype=float)
            pct = expanding_pct(iv30)
            for d in g.index:
                rows.append({"symbol": s, "day": d, "rv20": rv.get(d), "iv30": iv30.get(d), "iv_pct": pct.get(d)})
        return pd.DataFrame(rows).set_index(["symbol", "day"])

    def atm_iv(self, s, d, lo, hi, pref):
        if (s, d) not in self.ok or (s, d) not in self.calls:
            return np.nan
        q = self.calls[(s, d)]
        q = q[q["two_sided"]]
        e = pick_expiry(set(q["exp"]), d, lo, hi, pref)
        if e is None:
            return np.nan
        atm = nearest(q[q["exp"] == e], self.close[(s, d)])
        return atm["iv"] if abs(atm["strike"] / self.close[(s, d)] - 1) <= ATM_TOL and 0 < atm["iv"] < 5 else np.nan

    def entry(self, s, d, lo, hi, pref):
        """开仓时的平值 Call、同到期报价表、跨式中间价；不可用时返回原因字符串。"""
        if (s, d) not in self.ok or (s, d) not in self.calls:
            return "entry chain unusable"
        spot = self.close[(s, d)]
        q = self.calls[(s, d)]
        q = q[q["two_sided"]]
        e = pick_expiry(set(q["exp"]), d, lo, hi, pref)
        if e is None:
            return "no expiry"
        fe = q[q["exp"] == e]
        atm = nearest(fe, spot)
        if abs(atm["strike"] / spot - 1) > ATM_TOL or not 0 < atm["iv"] < 5:
            return "ATM unusable"
        p = self.puts.get((s, d))
        straddle = np.nan
        if p is not None:
            pm = p[(p["exp"] == e) & (p["strike"] == atm["strike"]) & p["two_sided"]]
            if not pm.empty:
                straddle = ((atm["bid"] + atm["ask"]) / 2 + (pm.iloc[0]["bid"] + pm.iloc[0]["ask"]) / 2) / spot
        return dict(spot=spot, exp=e, fe=fe, atm=atm, straddle=straddle)

    def legs(self, ent, sig):
        """单买 Call（k=None）与各宽度价差的开仓腿；价差卖腿须高于买腿且离目标不超过 0.25σ。"""
        atm, fe, spot = ent["atm"], ent["fe"], ent["spot"]
        out = [(None, None, float(atm["ask"]))]
        for k in SHORT_K:
            target = atm["strike"] + k * sig * spot
            leg = nearest(fe, target)
            if leg["strike"] <= atm["strike"] or abs(leg["strike"] - target) > 0.25 * sig * spot:
                out.append((k, "short strike unavailable", None))
                continue
            debit = float(atm["ask"] - leg["bid"])
            if not 0 < debit < leg["strike"] - atm["strike"]:
                out.append((k, "unusable debit", None))
                continue
            out.append((k, leg, debit))
        return out

    def rich(self, s, d, iv):
        r = self.richness.loc[(s, d)] if (s, d) in self.richness.index else None
        rv = None if r is None or pd.isna(r["rv20"]) else float(r["rv20"])
        pct = None if r is None or pd.isna(r["iv_pct"]) else float(r["iv_pct"])
        return dict(iv=float(iv), rv20=rv, iv_rv=None if not rv else float(iv) / rv, iv_pct=pct)


def run_early_exit(book: Book, hold: int, end: date) -> tuple[list[dict], list[list]]:
    rows, skipped = [], []
    cal = book.sessions
    for s in SYMBOLS:
        for d in cal:
            x = next((c for c in cal if c >= d + timedelta(days=hold)), None)
            if x is None or x > end or (x - d).days > hold + 3:
                continue
            if (s, x) not in book.ok or (s, x) not in book.calls:
                skipped.append([s, str(d), "exit chain unusable"])
                continue
            g = book.calls[(s, x)].set_index("conid")
            for bucket, (lo, hi, pref) in expiry_buckets(hold).items():
                ent = book.entry(s, d, lo, hi, pref)
                if isinstance(ent, str):
                    skipped.append([s, str(d), f"{bucket} {ent}"])
                    continue
                atm, spot, xs = ent["atm"], ent["spot"], book.close[(s, x)]
                dte = (ent["exp"] - d).days
                sig = float(atm["iv"]) * math.sqrt(hold / 365)
                if atm["conid"] not in g.index:
                    skipped.append([s, str(d), f"{bucket} ATM exit quote missing"])
                    continue
                lb = max(float(g.loc[atm["conid"], "bid"]), 0.0)
                base = dict(case="early_exit", hold=hold, symbol=s, entry=str(d), exit=str(x), bucket=bucket,
                            dte=dte, ratio=dte / hold, low_time=dte / hold <= LOW_RATIO, spot=spot, exit_spot=xs,
                            sigma=sig, move=xs / spot - 1, m=(xs / spot - 1) / sig,
                            straddle_move=ent["straddle"] * math.sqrt(hold / dte) if dte else np.nan,
                            **book.rich(s, d, atm["iv"]))
                for k, leg, debit in book.legs(ent, sig):
                    if k is None:
                        rows.append(base | dict(structure="call", k=None, debit=debit, exit_raw=lb, value=lb,
                                                ret=lb / debit - 1))
                        continue
                    if debit is None:
                        skipped.append([s, str(d), f"{bucket} {k} {leg}"])
                        continue
                    if leg["conid"] not in g.index:
                        skipped.append([s, str(d), f"{bucket} {k} short exit quote missing"])
                        continue
                    sa = float(g.loc[leg["conid"], "ask"])
                    raw = lb - sa if sa > 0 else lb
                    val = max(raw, 0.0)
                    rows.append(base | dict(structure=f"spread_{k}", k=k, debit=debit, exit_raw=raw, value=val,
                                            ret=val / debit - 1, width=float(leg["strike"] - atm["strike"])))
    return rows, skipped


def run_to_expiry(book: Book, end_stock: date) -> tuple[list[dict], list[list]]:
    rows, skipped = [], []
    for s in SYMBOLS:
        for d in book.sessions:
            for bucket, (lo, hi, pref) in EXPIRY_HOLD.items():
                ent = book.entry(s, d, lo, hi, pref)
                if isinstance(ent, str):
                    if ent != "entry chain unusable" or bucket == "w1":
                        skipped.append([s, str(d), f"{bucket} {ent}"])
                    continue
                e = ent["exp"]
                if e > end_stock:
                    continue
                xs = book.close.get((s, e))
                if xs is None:
                    skipped.append([s, str(d), f"{bucket} no close on expiry"])
                    continue
                atm, spot = ent["atm"], ent["spot"]
                dte = (e - d).days
                sig = float(atm["iv"]) * math.sqrt(dte / 365)
                base = dict(case="to_expiry", hold=dte, symbol=s, entry=str(d), exit=str(e), bucket=bucket, dte=dte,
                            ratio=1.0, low_time=True, spot=spot, exit_spot=xs, sigma=sig, move=xs / spot - 1,
                            m=(xs / spot - 1) / sig, straddle_move=ent["straddle"], **book.rich(s, d, atm["iv"]))
                k1 = float(atm["strike"])
                for k, leg, debit in book.legs(ent, sig):
                    if k is None:
                        v = max(xs - k1, 0.0)
                        rows.append(base | dict(structure="call", k=None, debit=debit, value=v, ret=v / debit - 1))
                        continue
                    if debit is None:
                        skipped.append([s, str(d), f"{bucket} {k} {leg}"])
                        continue
                    v = spread_payoff(xs, k1, float(leg["strike"]))
                    rows.append(base | dict(structure=f"spread_{k}", k=k, debit=debit, value=v, ret=v / debit - 1,
                                            width=float(leg["strike"]) - k1))
    return rows, skipped


# ---------- 汇总 ----------

def bin_label(m: pd.Series) -> pd.Series:
    return pd.cut(m, M_BINS, right=True).astype(str)


def paired(df: pd.DataFrame) -> pd.DataFrame:
    """同一笔开仓（标的、开仓日、到期档、持有期）上各价差减单买 Call 的收益差。"""
    key = ["case", "hold", "symbol", "entry", "bucket"]
    c = df[df["structure"] == "call"][key + ["ret"]].rename(columns={"ret": "ret_call"})
    sp = df[df["structure"] != "call"].merge(c, on=key)
    return sp.assign(diff=sp["ret"] - sp["ret_call"])


def crossing(xs: np.ndarray, ys: np.ndarray, from_positive: bool = True) -> float | None:
    """分档中位数第一次过零处的线性插值；from_positive=True 找由正转负，False 找由负转正。"""
    for i in range(len(xs) - 1):
        a, b = ys[i], ys[i + 1]
        if np.isnan(a) or np.isnan(b):
            continue
        if (from_positive and a > 0 >= b) or (not from_positive and a < 0 <= b):
            return float(xs[i] + (xs[i + 1] - xs[i]) * (0 - a) / (b - a))
    return None


def binned_median(df: pd.DataFrame, col: str, min_n: int = MIN_N) -> tuple[np.ndarray, np.ndarray]:
    g = df.groupby("mbin", observed=True)
    stats = pd.DataFrame({"m": g["m"].median(), "y": g[col].median(), "n": g.size()})
    stats = stats[stats["n"] >= min_n].sort_values("m")
    return stats["m"].to_numpy(), stats["y"].to_numpy()


def thresholds(df: pd.DataFrame, pr: pd.DataFrame, min_n: int = MIN_N) -> dict:
    """单买 Call 与各价差的回本走势比（中位数由负转正），以及价差优势消失的走势比（收益差由正转负）。"""
    out = {}
    for st, g in df.groupby("structure"):
        m, y = binned_median(g, "ret", min_n)
        out[f"breakeven_{st}"] = crossing(m, y, from_positive=False)
    for st, g in pr.groupby("structure"):
        pos = g[g["m"] > 0]
        m, y = binned_median(pos, "diff", min_n)
        out[f"crossover_{st}"] = crossing(m, y, from_positive=True)
    return out


def bootstrap(df: pd.DataFrame, pr: pd.DataFrame, n: int = N_BOOT, seed: int = SEED) -> dict:
    """按开仓所在周整块重抽（同一周内的开仓、标的一起抽），重算门槛，报 10/50/90 分位与无交点的比例。"""
    rng = np.random.default_rng(seed)
    wk = lambda t: pd.to_datetime(t["entry"]).dt.strftime("%G-%V")
    df, pr = df.assign(week=wk(df)), pr.assign(week=wk(pr))
    weeks = sorted(df["week"].unique())
    by_df, by_pr = dict(tuple(df.groupby("week"))), dict(tuple(pr.groupby("week")))
    draws: dict[str, list] = {}
    for _ in range(n):
        pick = rng.choice(weeks, size=len(weeks), replace=True)
        d = pd.concat([by_df[w] for w in pick], ignore_index=True)
        p = pd.concat([by_pr[w] for w in pick if w in by_pr], ignore_index=True)
        for k, v in thresholds(d, p).items():
            draws.setdefault(k, []).append(np.nan if v is None else v)
    res = {}
    for k, v in draws.items():
        a = np.array(v, dtype=float)
        ok = a[~np.isnan(a)]
        res[k] = dict(p10=_r(np.percentile(ok, 10)) if len(ok) else None,
                      p50=_r(np.percentile(ok, 50)) if len(ok) else None,
                      p90=_r(np.percentile(ok, 90)) if len(ok) else None,
                      no_crossing_share=_r(1 - len(ok) / len(a)))
    return dict(n=n, weeks=len(weeks), thresholds=res)


def _r(x, nd=3):
    return None if x is None or (isinstance(x, float) and math.isnan(x)) else round(float(x), nd)


def table(df: pd.DataFrame, pr: pd.DataFrame, by: str) -> list[dict]:
    rows = []
    for (grp, st), g in df.groupby([by, "structure"], observed=True):
        rows.append(dict(group=grp, structure=st, n=len(g), entries=g[["symbol", "entry"]].drop_duplicates().shape[0],
                         median=_r(g["ret"].median()), mean=_r(g["ret"].mean()),
                         loss90=_r((g["ret"] <= -0.9).mean())))
    for (grp, st), g in pr.groupby([by, "structure"], observed=True):
        rows.append(dict(group=grp, structure=f"{st}-call", n=len(g), median=_r(g["diff"].median()),
                         spread_better=_r((g["diff"] > 0).mean())))
    return rows


def effective(df: pd.DataFrame, hold: int | None) -> dict:
    entries = sorted(df["entry"].unique())
    span = (date.fromisoformat(entries[-1]) - date.fromisoformat(entries[0])).days if entries else 0
    h = hold or int(df["hold"].median())
    return dict(rows=len(df), symbols=df["symbol"].nunique(), entry_days=len(entries),
                first_entry=entries[0] if entries else None, last_entry=entries[-1] if entries else None,
                non_overlapping_windows=span // h + 1 if entries else 0, typical_hold=h,
                down_share=_r((df.drop_duplicates(["symbol", "entry", "bucket"])["move"] < 0).mean()))


def richness_groups(df: pd.DataFrame) -> pd.DataFrame:
    q = df.drop_duplicates(["symbol", "entry"])["iv_rv"].dropna()
    cuts = list(q.quantile([1 / 3, 2 / 3]))
    df = df.assign(
        iv_rv_group=pd.cut(df["iv_rv"], [-np.inf, *cuts, np.inf], labels=["iv_rv_low", "iv_rv_mid", "iv_rv_high"]
                           ).astype(str).where(df["iv_rv"].notna(), "iv_rv_na"),
        iv_pct_group=np.where(df["iv_pct"].isna(), "iv_pct_na", np.where(df["iv_pct"] >= 0.5, "iv_pct_high", "iv_pct_low")))
    df.attrs["iv_rv_cuts"] = [_r(c) for c in cuts]
    return df


def summarize(df: pd.DataFrame, label: str, hold: int | None, boot: bool = True) -> dict:
    df = richness_groups(df.assign(mbin=bin_label(df["m"]),
                                   mcoarse=pd.cut(df["m"], M_COARSE, right=True).astype(str)))
    pr = paired(df)
    one = df.drop_duplicates(["symbol", "entry", "bucket"])
    res = dict(label=label, sample=effective(df, hold), iv_rv_cuts=df.attrs["iv_rv_cuts"],
               by_m=table(df, pr, "mbin"), by_iv_rv=table(df, pr, "iv_rv_group"), by_iv_pct=table(df, pr, "iv_pct_group"),
               thresholds={k: _r(v) for k, v in thresholds(df, pr).items()},
               implied_vs_straddle=dict(median_ratio=_r((one["straddle_move"] / one["sigma"]).median()),
                                        corr=_r(one[["straddle_move", "sigma"]].corr().iloc[0, 1])),
               realized_vs_implied={g: dict(n=len(x), median_abs_m=_r(x["m"].abs().median()),
                                            mean_m2=_r((x["m"] ** 2).mean()), median_m=_r(x["m"].median()))
                                    for g, x in one.groupby(richness_groups(one)["iv_rv_group"])})
    if boot:
        res["bootstrap"] = bootstrap(df, pr)
    for grp in ["iv_rv_low", "iv_rv_high", "iv_pct_low", "iv_pct_high"]:
        col = "iv_rv_group" if grp.startswith("iv_rv") else "iv_pct_group"
        sub = df[df[col] == grp]
        if len(sub):
            res.setdefault("thresholds_by_richness", {})[grp] = {
                k: _r(v) for k, v in thresholds(sub, pr[pr[col] == grp], MIN_N_SUB).items()}
            res.setdefault("by_richness_m", {})[grp] = table(sub, pr[pr[col] == grp], "mcoarse")
    return res


def compute(out: Path = OUT, boot: bool = True) -> dict:
    chains, stocks, usable = load_cache(out)
    book = Book(chains, stocks, usable)
    end_chain = max(d for _, d in book.ok) if book.ok else START
    end_stock = max(book.sessions)
    result = dict(definition=__doc__, start=str(START), end_chain=str(end_chain), end_stock=str(end_stock),
                  manifest_sha256=sha(out / "manifest.json") if (out / "manifest.json").exists() else None,
                  cache_sha256={p: sha(out / p) for p in ["chains.parquet", "stocks.parquet", "usable.parquet"]},
                  early_exit={}, to_expiry=None, skipped={})
    all_rows = []
    for h in HOLDS:
        rows, sk = run_early_exit(book, h, end_chain)
        df = pd.DataFrame(rows)
        all_rows.append(df)
        result["skipped"][f"early_{h}"] = len(sk)
        result["early_exit"][str(h)] = {
            t: summarize(df[df["low_time"] == flag], f"hold {h}, {t}", h, boot)
            for t, flag in [("low_time", True), ("ample_time", False)] if (df["low_time"] == flag).any()}
    rows, sk = run_to_expiry(book, end_stock)
    df = pd.DataFrame(rows)
    all_rows.append(df)
    result["skipped"]["to_expiry"] = len(sk)
    result["to_expiry"] = summarize(df, "hold to expiry", None, boot)
    out.mkdir(parents=True, exist_ok=True)
    pd.concat(all_rows, ignore_index=True).to_parquet(out / "rows.parquet", index=False)
    (out / "result.json").write_text(json.dumps(result, ensure_ascii=False, indent=1, default=str))
    return result


def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--offline", action="store_true", help="只用 data/option_structure_compare/ 的缓存重算")
    ap.add_argument("--no-bootstrap", action="store_true")
    a = ap.parse_args()
    if not a.offline:
        fetch()
    r = compute(boot=not a.no_bootstrap)
    print(json.dumps({"to_expiry": r["to_expiry"]["thresholds"],
                      "early": {h: {t: v["thresholds"] for t, v in x.items()} for h, x in r["early_exit"].items()}},
                     ensure_ascii=False, indent=1))
    print("写入", (OUT / "result.json").relative_to(ROOT))


if __name__ == "__main__":
    main()
