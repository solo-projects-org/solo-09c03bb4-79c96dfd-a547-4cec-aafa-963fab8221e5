"""光伏抵扣规则切换月核对的领域逻辑（不依赖 Flask / SQLite）。

业务规则（来自需求）
------------------
* 单个账户上传一段**连续月份**的抄表 CSV，每月有：
  - ``take_kwh`` 取电量（从电网取用的电量，非负整数 kWh）
  - ``feed_kwh``  上网量（光伏余电上网电量，非负整数 kWh）
* 首月之前没有任何余电额度。
* 抵扣规则只在序列内的**某一个月**从「有效期 12 个月」改为「有效期 3 个月」。
  设切换月在序列中的位置为 ``s``（0-based）：
    - 产生月位置 ``i < s`` 的上网量按旧规则 12 个月计有效期；
    - 产生月位置 ``i >= s`` 的上网量按新规则 3 个月计有效期。
  切换当月即按新规则（“上网量按产生月的规则计有效期，含当月”）。
* 有效期**含产生当月**：12 个月 -> 到期月序号 = 产生月序号 + 11；
  3 个月 -> 到期月序号 = 产生月序号 + 2。
* 每月用可用额度抵扣当月取电量时，**先用最早到期的批次**（到期相同则按产生先后）。
* 当月抵扣后仍需支付的电量 ``due = take - used``（``0 <= used <= take``），
  应与该月账单的 ``payable_kwh``（应付电量）相等。
* 列出能同时对上全部有效账单的切换月；若无解，按月份顺序找到第一张
  使候选集合变为空的账单。
"""

from __future__ import annotations

import csv
import heapq
import io
import re
from dataclasses import dataclass
from typing import Any, Iterable

MONTH_PATTERNS = (
    re.compile(r"^(\d{4})[-/.](\d{1,2})$"),
    re.compile(r"^(\d{4})(\d{2})$"),
)


class ReconcileError(ValueError):
    """输入数据不合法或无法完成核对时抛出；消息可直接展示给用户。"""


# ---------------------------------------------------------------------------
# 月份工具：用 ``year * 12 + (month - 1)`` 作为可比较的绝对月序号
# ---------------------------------------------------------------------------

def parse_month(text: str) -> int:
    """把 ``YYYY-MM`` / ``YYYY/MM`` / ``YYYY.MM`` / ``YYYYMM`` 解析为绝对月序号。"""
    if text is None:
        raise ReconcileError("月份为空")
    s = str(text).strip()
    if not s:
        raise ReconcileError("月份为空")
    for pat in MONTH_PATTERNS:
        m = pat.match(s)
        if m:
            year, month = int(m.group(1)), int(m.group(2))
            if 1 <= month <= 12 and 1900 <= year <= 2200:
                return year * 12 + (month - 1)
            raise ReconcileError(f"月份 {s!r} 不合法（月份须在 01-12 之间）")
    raise ReconcileError(f"月份 {s!r} 格式无法识别，应为 YYYY-MM，例如 2024-07")


def month_label(index: int) -> str:
    return f"{index // 12:04d}-{index % 12 + 1:02d}"


def month_label_from_text(text: str) -> str:
    return month_label(parse_month(text))


def parse_nonneg_int(value: Any, field: str, row_no: int | None = None) -> int:
    """严格解析非负整数千瓦时。

    接受整数类型与纯整数字符串（允许前后空白）；拒绝负数、小数、千分位、空值。
    """
    prefix = f"第 {row_no} 行：" if row_no is not None else ""
    if value is None:
        raise ReconcileError(f"{prefix}{field} 为空，必须是非负整数千瓦时")
    if isinstance(value, bool):
        raise ReconcileError(f"{prefix}{field} 必须是非负整数，不能是布尔值")
    if isinstance(value, int):
        n = value
    elif isinstance(value, float):
        if not value.is_integer():
            raise ReconcileError(f"{prefix}{field} 必须是非负整数，得到 {value}")
        n = int(value)
    else:
        s = str(value).strip()
        if not re.fullmatch(r"\d+", s):
            raise ReconcileError(
                f"{prefix}{field} 必须是非负整数千瓦时，得到 {str(value)!r}"
            )
        n = int(s)
    if n < 0:
        raise ReconcileError(f"{prefix}{field} 不能为负数，得到 {n}")
    return n


# ---------------------------------------------------------------------------
# CSV 解析（表头兼容中英文常见写法）
# ---------------------------------------------------------------------------

_MONTH_HEADERS = {
    "month", "ym", "month_key", "月份", "月", "年月", "账单月", "结算月", "抄表月",
}
_TAKE_HEADERS = {
    "take_kwh", "take", "takekwh", "grid_take", "consumption_kwh", "consumption",
    "取电量", "取电量kwh", "取电量（kwh）", "取电量(kwh)", "取电量（千瓦时）",
    "取电量(千瓦时)", "购电量", "电网取电量", "用电量", "抄表取电量",
}
_FEED_HEADERS = {
    "feed_kwh", "feed", "feedinkwh", "feed_in", "export_kwh", "export",
    "上网量", "上网电量", "上网量kwh", "上网量（kwh）", "上网量(kwh)",
    "上网量（千瓦时）", "上网量(千瓦时)", "光伏上网量", "余电", "余电量",
}
_PAYABLE_HEADERS = {
    "payable_kwh", "payable", "pay_kwh", "pay", "bill_kwh", "amount_kwh",
    "应付电量", "应付电量kwh", "应付电量（kwh）", "应付电量(kwh)",
    "应付电量（千瓦时）", "应付电量(千瓦时)", "应付", "账单应付电量", "账单电量",
}


def _norm_header(h: str) -> str:
    return (h or "").replace("﻿", "").strip().lower().replace(" ", "").replace("　", "")


def _map_headers(fieldnames: Iterable[str], mapping: dict[str, set[str]]) -> dict[str, int]:
    """返回 逻辑字段 -> 列下标；缺失字段由调用方判断。"""
    norm = [_norm_header(h) for h in fieldnames]
    result: dict[str, int] = {}
    for logical, aliases in mapping.items():
        for i, h in enumerate(norm):
            if h in aliases and logical not in result:
                result[logical] = i
                break
    return result


def _raw_table(content: str) -> list[list[str]]:
    """读取 CSV 全部非空行，单元格去空白，保留原始列顺序。"""
    if content is None:
        raise ReconcileError("CSV 内容为空")
    text = content.strip()
    if not text:
        raise ReconcileError("CSV 内容为空")
    try:
        all_rows = list(csv.reader(io.StringIO(text)))
    except csv.Error as exc:  # pragma: no cover - 极端畸形 CSV
        raise ReconcileError(f"CSV 解析失败：{exc}") from exc
    rows: list[list[str]] = []
    for raw in all_rows:
        cells = [str(c).strip() for c in raw]
        if not cells or all(c == "" for c in cells):
            continue
        rows.append(cells)
    if not rows:
        raise ReconcileError("CSV 没有数据行")
    return rows


def _looks_like_month(text: str) -> bool:
    try:
        parse_month(text)
        return True
    except ReconcileError:
        return False


def _read_csv_rows(content: str) -> tuple[list[str], list[dict[str, str]]]:
    rows = _raw_table(content)
    header = rows[0]
    data_rows: list[dict[str, str]] = []
    for line_no, raw in enumerate(rows[1:], start=2):
        if len(raw) < len(header):
            raw = raw + [""] * (len(header) - len(raw))
        data_rows.append({header[i]: (raw[i] if i < len(raw) else "") for i in range(len(header))})
        data_rows[-1]["__line_no__"] = str(line_no)  # type: ignore[assignment]
    if not data_rows:
        raise ReconcileError("CSV 只有表头，没有数据行")
    return header, data_rows


@dataclass(frozen=True)
class MeterRow:
    month: str
    idx: int
    take_kwh: int
    feed_kwh: int


def parse_meter_csv(content: str) -> list[MeterRow]:
    """解析抄表 CSV 并校验：月份可解析、无重复、严格连续。返回按月份升序的行。

    支持两种形态：
    1. 带表头（中英文别名）：``月份,取电量,上网量``；
    2. 无表头纯数据行：``2024-01,100,0``（列顺序固定为 月份/取电量/上网量）。
    """
    raw = _raw_table(content)
    first = raw[0]
    header_like = any(_norm_header(c) in _MONTH_HEADERS or
                      _norm_header(c) in _TAKE_HEADERS or
                      _norm_header(c) in _FEED_HEADERS for c in first)

    parsed: list[tuple[int, int, int, int]] = []  # (line_no, idx, take, feed)
    if header_like and not (len(first) >= 3 and _looks_like_month(first[0])):
        header, records = _read_csv_rows(content)
        col = _map_headers(header, {
            "month": _MONTH_HEADERS,
            "take": _TAKE_HEADERS,
            "feed": _FEED_HEADERS,
        })
        missing = [name for name in ("month", "take", "feed") if name not in col]
        if missing:
            wanted = {"month": "月份(如 2024-01)", "take": "取电量", "feed": "上网量"}
            raise ReconcileError(
                "抄表 CSV 缺少必需列：" + "、".join(wanted[m] for m in missing)
                + "。表头需包含 月份,取电量,上网量（支持中英文表头）。"
            )
        for rec in records:
            line_no = int(rec.get("__line_no__", "0") or 0) or None
            try:
                idx = parse_month(rec.get(header[col["month"]], ""))
            except ReconcileError as exc:
                raise ReconcileError(f"第 {line_no} 行：{exc}") from exc
            take = parse_nonneg_int(rec.get(header[col["take"]], ""), "取电量", line_no)
            feed = parse_nonneg_int(rec.get(header[col["feed"]], ""), "上网量", line_no)
            parsed.append((line_no or 0, idx, take, feed))
    else:
        # 无表头位置模式
        for line_no, cells in enumerate(raw, start=1):
            if len(cells) < 3:
                raise ReconcileError(
                    f"第 {line_no} 行：抄表数据需要 3 列（月份,取电量,上网量），得到 {len(cells)} 列"
                )
            try:
                idx = parse_month(cells[0])
            except ReconcileError as exc:
                raise ReconcileError(f"第 {line_no} 行：{exc}") from exc
            take = parse_nonneg_int(cells[1], "取电量", line_no)
            feed = parse_nonneg_int(cells[2], "上网量", line_no)
            parsed.append((line_no, idx, take, feed))

    rows: list[MeterRow] = []
    seen: set[int] = set()
    for line_no, idx, take, feed in parsed:
        if idx in seen:
            raise ReconcileError(f"第 {line_no} 行：月份 {month_label(idx)} 重复，同一账户每月只能有一行抄表")
        seen.add(idx)
        rows.append(MeterRow(month_label(idx), idx, take, feed))

    rows.sort(key=lambda r: r.idx)
    indices = [r.idx for r in rows]
    gaps: list[str] = []
    for prev, cur in zip(indices, indices[1:]):
        if cur != prev + 1:
            for k in range(prev + 1, cur):
                gaps.append(month_label(k))
    if gaps:
        preview = "、".join(gaps[:6]) + (" 等" if len(gaps) > 6 else "")
        raise ReconcileError(
            f"抄表月份必须连续，检测到缺失月份：{preview}（共缺 {len(gaps)} 个月）"
        )
    return rows


@dataclass(frozen=True)
class BillEntry:
    month: str
    idx: int
    payable_kwh: int


def parse_bill_csv(content: str) -> list[BillEntry]:
    """解析账单批量 CSV：``月份,应付电量``。同一文件内月份不得重复。

    支持带表头（``月份,应付电量`` 及中英文别名）与无表头纯行两种形态。
    """
    raw = _raw_table(content)
    first = raw[0]
    header_like = any(_norm_header(c) in _MONTH_HEADERS or
                      _norm_header(c) in _PAYABLE_HEADERS for c in first)

    parsed: list[tuple[int, int, int]] = []  # (line_no, idx, payable)
    if header_like and not (len(first) >= 2 and _looks_like_month(first[0])):
        header, records = _read_csv_rows(content)
        col = _map_headers(header, {
            "month": _MONTH_HEADERS,
            "payable": _PAYABLE_HEADERS,
        })
        missing = [name for name in ("month", "payable") if name not in col]
        if missing:
            wanted = {"month": "月份(如 2024-01)", "payable": "应付电量"}
            raise ReconcileError(
                "账单 CSV 缺少必需列：" + "、".join(wanted[m] for m in missing)
                + "。表头需包含 月份,应付电量（支持中英文表头）。"
            )
        for rec in records:
            line_no = int(rec.get("__line_no__", "0") or 0) or None
            try:
                idx = parse_month(rec.get(header[col["month"]], ""))
            except ReconcileError as exc:
                raise ReconcileError(f"第 {line_no} 行：{exc}") from exc
            payable = parse_nonneg_int(rec.get(header[col["payable"]], ""), "应付电量", line_no)
            parsed.append((line_no or 0, idx, payable))
    else:
        for line_no, cells in enumerate(raw, start=1):
            if len(cells) < 2:
                raise ReconcileError(
                    f"第 {line_no} 行：账单需要 2 列（月份,应付电量），得到 {len(cells)} 列"
                )
            try:
                idx = parse_month(cells[0])
            except ReconcileError as exc:
                raise ReconcileError(f"第 {line_no} 行：{exc}") from exc
            payable = parse_nonneg_int(cells[1], "应付电量", line_no)
            parsed.append((line_no, idx, payable))

    entries: list[BillEntry] = []
    seen: set[int] = set()
    for line_no, idx, payable in parsed:
        if idx in seen:
            raise ReconcileError(f"第 {line_no} 行：月份 {month_label(idx)} 在本批账单中重复")
        seen.add(idx)
        entries.append(BillEntry(month_label(idx), idx, payable))
    entries.sort(key=lambda e: e.idx)
    return entries


def parse_bill_rows(rows: list[dict[str, Any]]) -> list[BillEntry]:
    """解析 JSON 形式的账单行 ``[{"month": "2024-01", "payable_kwh": 100}]``。"""
    if not isinstance(rows, list) or not rows:
        raise ReconcileError("账单批次为空：需要至少一行 {month, payable_kwh}")
    entries: list[BillEntry] = []
    seen: set[int] = set()
    for i, row in enumerate(rows, start=1):
        if not isinstance(row, dict):
            raise ReconcileError(f"第 {i} 行账单必须是对象")
        m_text = row.get("month") or row.get("月份")
        if m_text is None:
            raise ReconcileError(f"第 {i} 行缺少 month（月份）")
        idx = parse_month(str(m_text))
        if idx in seen:
            raise ReconcileError(f"第 {i} 行：月份 {month_label(idx)} 在本批账单中重复")
        seen.add(idx)
        payable = parse_nonneg_int(
            row.get("payable_kwh", row.get("payable", row.get("应付电量"))),
            "应付电量", i,
        )
        entries.append(BillEntry(month_label(idx), idx, payable))
    entries.sort(key=lambda e: e.idx)
    return entries


# ---------------------------------------------------------------------------
# 抵扣模拟
# ---------------------------------------------------------------------------

@dataclass
class MonthSimulation:
    month: str
    idx: int
    position: int
    take_kwh: int
    feed_kwh: int
    validity_months: int       # 该月上网量适用的有效期（12 或 3）
    lot_expiry_month: str      # 该月产生批次的到期月（含）
    used_kwh: int              # 当月抵扣取电量所用额度
    due_kwh: int               # 计算应付电量 = take - used
    credits_left_kwh: int      # 月末仍未用完的额度合计

    def to_dict(self) -> dict[str, Any]:
        return {
            "month": self.month,
            "idx": self.idx,
            "position": self.position,
            "take_kwh": self.take_kwh,
            "feed_kwh": self.feed_kwh,
            "validity_months": self.validity_months,
            "lot_expiry_month": self.lot_expiry_month,
            "used_kwh": self.used_kwh,
            "due_kwh": self.due_kwh,
            "credits_left_kwh": self.credits_left_kwh,
        }


def simulate(meters: list[MeterRow], switch_position: int) -> list[MonthSimulation]:
    """按给定切换位置模拟整段月份的抵扣过程。

    ``switch_position`` 为切换月在 ``meters`` 中的下标（0-based）。
    """
    if not meters:
        return []
    if not (0 <= switch_position < len(meters)):
        raise ReconcileError("切换月候选位置越界")

    # 堆元素：(到期绝对月序号, 产生序号, 剩余额度)。到期最早优先，同到期按产生先后。
    heap: list[tuple[int, int, int]] = []
    seq = 0
    result: list[MonthSimulation] = []

    for pos, row in enumerate(meters):
        validity = 12 if pos < switch_position else 3
        expiry_idx = row.idx + validity - 1  # 含产生当月
        expiry_label = month_label(expiry_idx)

        if row.feed_kwh > 0:
            heapq.heappush(heap, (expiry_idx, seq, row.feed_kwh))
            seq += 1

        # 清理已到期（到期月早于当月；到期月 == 当月仍可使用）
        while heap and heap[0][0] < row.idx:
            heapq.heappop(heap)

        remaining_take = row.take_kwh
        used = 0
        while remaining_take > 0 and heap:
            exp_idx, lot_seq, amount = heapq.heappop(heap)
            if exp_idx < row.idx:  # 防御性清理
                continue
            use = min(amount, remaining_take)
            amount -= use
            remaining_take -= use
            used += use
            if amount > 0:
                heapq.heappush(heap, (exp_idx, lot_seq, amount))

        credits_left = sum(amt for _, _, amt in heap)
        result.append(MonthSimulation(
            month=row.month,
            idx=row.idx,
            position=pos,
            take_kwh=row.take_kwh,
            feed_kwh=row.feed_kwh,
            validity_months=validity,
            lot_expiry_month=expiry_label,
            used_kwh=used,
            due_kwh=row.take_kwh - used,
            credits_left_kwh=credits_left,
        ))
    return result


# ---------------------------------------------------------------------------
# 全候选核对 + 首张排除全部候选的账单
# ---------------------------------------------------------------------------

def evaluate(
    account: str,
    meters: list[MeterRow],
    active_bills: list[dict[str, Any]],
    generated_at: str | None = None,
) -> dict[str, Any]:
    """对全部候选切换月做核对，返回可直接序列化的结果快照。

    ``active_bills`` 元素形如 ``{"month": "2024-07", "payable_kwh": 120}``，
    调用方保证每个月至多一条有效账单。
    """
    from datetime import datetime

    generated_at = generated_at or datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    candidate_months = [m.month for m in meters]

    bill_by_month: dict[str, int] = {}
    out_of_range: list[dict[str, Any]] = []
    meter_month_set = set(candidate_months)
    for b in active_bills:
        m = b["month"]
        p = int(b["payable_kwh"])
        if m in meter_month_set:
            bill_by_month[m] = p
        else:
            out_of_range.append({"month": m, "payable_kwh": p})
    out_of_range.sort(key=lambda b: parse_month(b["month"]))

    # 每个候选的模拟结果与当月计算应付
    simulations: dict[str, list[dict[str, Any]]] = {}
    due_table: dict[str, dict[str, int]] = {}  # candidate -> month -> due
    for pos, cand in enumerate(candidate_months):
        sims = simulate(meters, pos)
        simulations[cand] = [s.to_dict() for s in sims]
        due_table[cand] = {s.month: s.due_kwh for s in sims}

    # 全量匹配矩阵（按账单月份排序）
    bill_months = sorted(bill_by_month, key=parse_month)
    matrix: list[dict[str, Any]] = []
    solutions: list[str] = []
    for cand in candidate_months:
        if all(due_table[cand].get(m) == p for m, p in bill_by_month.items()):
            solutions.append(cand)

    for bm in bill_months:
        payable = bill_by_month[bm]
        cells = [
            {
                "switch": cand,
                "due_kwh": due_table[cand][bm],
                "match": due_table[cand][bm] == payable,
            }
            for cand in candidate_months
        ]
        matrix.append({"month": bm, "payable_kwh": payable, "cells": cells})

    # 按月份顺序逐张账单缩小候选集；第一张使候选集为空的账单即关键账单
    survivors: set[int] = set(range(len(candidate_months)))
    walk: list[dict[str, Any]] = []
    critical: dict[str, Any] | None = None
    for bm in bill_months:
        payable = bill_by_month[bm]
        next_survivors = {
            ci for ci in survivors
            if due_table[candidate_months[ci]][bm] == payable
        }
        walk.append({
            "month": bm,
            "payable_kwh": payable,
            "survivors_after": [candidate_months[ci] for ci in sorted(next_survivors)],
            "killed_count": len(survivors - next_survivors),
        })
        if critical is None and not next_survivors:
            critical = {
                "month": bm,
                "payable_kwh": payable,
                "previous_candidates": [candidate_months[ci] for ci in sorted(survivors)],
                "killed": [
                    {
                        "switch": candidate_months[ci],
                        "computed_due_kwh": due_table[candidate_months[ci]][bm],
                    }
                    for ci in sorted(survivors)
                ],
            }
        survivors = next_survivors
        if not survivors:
            break

    total_take = sum(m.take_kwh for m in meters)
    total_feed = sum(m.feed_kwh for m in meters)
    return {
        "account": account,
        "generated_at": generated_at,
        "status": "ready" if meters else "no_meter",
        "meter_months": candidate_months,
        "candidate_switches": candidate_months,
        "solutions": solutions,
        "has_solution": bool(solutions),
        "critical_bill": critical,
        "elimination_walk": walk,
        "matrix": matrix,
        "out_of_range_bills": out_of_range,
        "simulations": simulations,
        "summary": {
            "meter_count": len(meters),
            "bill_count": len(bill_by_month),
            "out_of_range_bill_count": len(out_of_range),
            "total_take_kwh": total_take,
            "total_feed_kwh": total_feed,
        },
    }
