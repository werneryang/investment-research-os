"""美国财政部日度票面收益率曲线 CSV。

2026-12-02 起官网改版，旧的按年查询地址（daily-treasury-rates.csv/{year}/all?...）返回 404。
现在是静态文件，都在 daily-treasury-rate-archives/ 下：

- 2024 年起每年一个文件 ``par-yield-curve-rates-{year}.csv``，格式与旧地址相同；
- 2023 年及以前合成一个文件 ``par-yield-curve-rates-1990-2023.csv``：表头小写（``date``、``1 mo``），
  日期升序，各期限列取全部年份的并集，未发行的期限留空。按年拆开的十年档案日期写法不一致
  （2010–2019 用两位年份），所以用这个合并文件。

合并文件只取一次，按请求的年份范围解析；某一年里整列为空的期限视为当年没有该列，与旧的按年文件一致。
"""

from __future__ import annotations

import csv
import io
from datetime import date, datetime
from typing import Any

import pandas as pd

from ..contracts import DatasetSpec
from ..tenor import is_tenor, parse_tenor
from .base import (
    STAGING_COLUMNS,
    FetchError,
    HttpGet,
    ParsedPayload,
    RawPayload,
    empty_staging,
    fetch_with_retry,
    now_utc,
    urllib_get,
)

ARCHIVE_BASE = "https://home.treasury.gov/resource-center/data-chart-center/interest-rates/daily-treasury-rate-archives/"
URL_TEMPLATE = ARCHIVE_BASE + "par-yield-curve-rates-{year}.csv"
FIRST_YEARLY_FILE = 2024
HISTORY_FIRST_YEAR = 1990
HISTORY_URL = ARCHIVE_BASE + f"par-yield-curve-rates-{HISTORY_FIRST_YEAR}-{FIRST_YEARLY_FILE - 1}.csv"
SERIES_PREFIX = "UST_PAR_"


def series_id_for(tenor_code: str) -> str:
    return f"{SERIES_PREFIX}{tenor_code}"


def _looks_like_csv(content: bytes) -> bool:
    return content.removeprefix(b"\xef\xbb\xbf").strip()[:4].lower() == b"date"


class TreasuryParCurveConnector:
    name = "treasury_par_curve"

    def __init__(self, http_get: HttpGet = urllib_get, **retry: Any) -> None:
        self.http_get = http_get
        self.retry = retry

    def fetch(self, dataset: DatasetSpec, request: dict[str, Any]) -> list[RawPayload]:
        start, end = _year_range(request)
        if start < HISTORY_FIRST_YEAR:
            raise ValueError(f"Treasury 票面收益率曲线从 {HISTORY_FIRST_YEAR} 年开始")
        payloads = []
        if start < FIRST_YEARLY_FILE:
            last = min(end, FIRST_YEARLY_FILE - 1)
            payloads.append(self._get(HISTORY_URL, {"years": [start, last]}, f"{start}–{last} 年"))
        today = date.today()
        for year in range(max(start, FIRST_YEARLY_FILE), end + 1):
            try:
                payloads.append(self._get(URL_TEMPLATE.format(year=year), {"year": year}, f"{year} 年"))
            except FetchError:
                # 一月初新一年的文件可能还没发布；已有更早年份的数据时跳过这一年，其余情况照常报错
                if year == today.year and today.month == 1 and payloads:
                    continue
                raise
        return payloads

    def _get(self, url: str, req: dict[str, Any], label: str) -> RawPayload:
        content = fetch_with_retry(url, self.http_get, **self.retry)
        if not _looks_like_csv(content):
            raise FetchError(f"{label}返回内容不是预期的 CSV（前 80 字节：{content[:80]!r}）")
        return RawPayload(content=content, url=url, request=req, retrieved_at=now_utc())

    def parse(self, dataset: DatasetSpec, payload: RawPayload) -> ParsedPayload:
        text = payload.content.decode("utf-8-sig")
        reader = csv.reader(io.StringIO(text))
        header = next(reader, None)
        if not header or header[0].strip().lower() != "date":
            raise FetchError("Treasury CSV 缺少 Date 列")
        columns = []
        series: dict[str, dict[str, Any]] = {}
        for idx, label in enumerate(header[1:], start=1):
            label = label.strip()
            if not is_tenor(label):
                continue  # 非期限列（如未来新增的说明列）不进入曲线
            tenor = parse_tenor(label)
            sid = series_id_for(tenor.code)
            columns.append((idx, sid))
            series[sid] = {"tenor": tenor.code, "tenor_months": tenor.months, "source_label": label}
        years = payload.request.get("years")
        rows = []
        for record in reader:
            if not record or not record[0].strip():
                continue
            obs = _parse_us_date(record[0])
            if years and not (years[0] <= obs.year <= years[1]):
                continue
            for idx, sid in columns:
                raw = record[idx].strip() if idx < len(record) else ""
                rows.append((sid, obs, raw, None, None))
        if not rows:
            return ParsedPayload(empty_staging(), series)
        df = pd.DataFrame(rows, columns=STAGING_COLUMNS)
        if years:
            # 合并文件里，某年整列为空的期限当年尚未发行：去掉，不记作缺失
            year = pd.to_datetime(df["observation_at"]).dt.year
            filled = (df["raw_value"] != "").groupby([df["series_id"], year]).transform("any")
            df = df[filled].reset_index(drop=True)
            series = {sid: meta for sid, meta in series.items() if sid in set(df["series_id"])}
            if df.empty:
                return ParsedPayload(empty_staging(), series)
        return ParsedPayload(df, series)


def _parse_us_date(text: str) -> date:
    return datetime.strptime(text.strip(), "%m/%d/%Y").date()


def _year_range(request: dict[str, Any]) -> tuple[int, int]:
    start = request.get("start")
    end = request.get("end")
    if start is None:
        raise ValueError("Treasury 下载需要 start（年份或日期）")
    start_year = int(str(start)[:4])
    end_year = int(str(end)[:4]) if end is not None else date.today().year
    if end_year < start_year:
        raise ValueError("end 早于 start")
    return start_year, end_year
