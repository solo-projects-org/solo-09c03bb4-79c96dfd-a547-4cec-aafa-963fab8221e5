"""SQLite 存储与事务性服务层。

关键保证
--------
* 账单整批提交（补报/更正）、按月撤回、抄表上传都在**单个事务**内完成
  账单/抄表写入 + 核对结果重算 + ``recon_results`` 快照更新。
* 任何一步失败（含约束错误、核对异常）都会 ROLLBACK：
  原账单与上一版结果保持不变。
* 合法账单（非负整数）即使与任何切换月都矛盾也照常入库；
  矛盾只体现在核对结果里。
"""

from __future__ import annotations

import json
import os
import sqlite3
import uuid
from contextlib import contextmanager
from datetime import datetime
from pathlib import Path
from typing import Any, Iterator

from .reconcile import BillEntry, MeterRow, ReconcileError, evaluate, parse_month

PROJECT_ROOT = Path(__file__).resolve().parent.parent
DEFAULT_DB_PATH = Path(os.environ.get("DB_PATH", str(PROJECT_ROOT / "data" / "recon.db")))

SCHEMA = """
CREATE TABLE IF NOT EXISTS meter_readings (
    account     TEXT NOT NULL,
    month       TEXT NOT NULL,              -- YYYY-MM
    take_kwh    INTEGER NOT NULL CHECK (take_kwh >= 0),
    feed_kwh    INTEGER NOT NULL CHECK (feed_kwh >= 0),
    source_batch TEXT,
    updated_at  TEXT NOT NULL,
    PRIMARY KEY (account, month)
);

-- 账单事件流水：同一 (account, month) 同时至多一条 status='active'。
-- report=补报首条；correct=更正（旧行置 superseded，新行 supersedes_id 指向旧行）；
-- withdraw=撤回（当前 active 行置 withdrawn，并记录 withdrawn_at）。
CREATE TABLE IF NOT EXISTS bill_records (
    id            INTEGER PRIMARY KEY AUTOINCREMENT,
    account       TEXT NOT NULL,
    month         TEXT NOT NULL,
    payable_kwh   INTEGER NOT NULL CHECK (payable_kwh >= 0),
    batch_id      TEXT NOT NULL,
    action        TEXT NOT NULL CHECK (action IN ('report', 'correct', 'withdraw')),
    status        TEXT NOT NULL CHECK (status IN ('active', 'superseded', 'withdrawn')),
    supersedes_id INTEGER REFERENCES bill_records(id),
    note          TEXT,
    created_at    TEXT NOT NULL,
    withdrawn_at  TEXT
);
CREATE INDEX IF NOT EXISTS idx_bill_account_month_status
    ON bill_records(account, month, status);
CREATE INDEX IF NOT EXISTS idx_bill_batch ON bill_records(batch_id);

CREATE TABLE IF NOT EXISTS bill_batches (
    batch_id   TEXT PRIMARY KEY,
    account    TEXT NOT NULL,
    kind       TEXT NOT NULL,              -- meter_upload | bill_batch | withdraw | reset
    detail     TEXT NOT NULL DEFAULT '{}',
    created_at TEXT NOT NULL
);

-- 每个账户最新一版核对结果快照，与对应账单/抄表写入同一事务更新。
CREATE TABLE IF NOT EXISTS recon_results (
    account       TEXT PRIMARY KEY,
    batch_id      TEXT,
    status        TEXT NOT NULL,           -- ready | no_meter
    solutions_json TEXT NOT NULL DEFAULT '[]',
    snapshot_json TEXT NOT NULL,
    updated_at    TEXT NOT NULL
);
"""


def now_str() -> str:
    return datetime.now().strftime("%Y-%m-%d %H:%M:%S")


def new_batch_id() -> str:
    return datetime.now().strftime("%Y%m%d%H%M%S") + "-" + uuid.uuid4().hex[:8]


def normalize_account(account: str | None) -> str:
    acc = (account or "").strip()
    if not acc:
        acc = "demo"
    if len(acc) > 64:
        raise ReconcileError("账户标识最长 64 个字符")
    return acc


def connect(db_path: str | Path = DEFAULT_DB_PATH) -> sqlite3.Connection:
    db_path = Path(db_path)
    db_path.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(str(db_path), isolation_level=None, timeout=10)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA foreign_keys = ON")
    conn.execute("PRAGMA busy_timeout = 5000")
    return conn


def init_db(db_path: str | Path = DEFAULT_DB_PATH) -> None:
    conn = connect(db_path)
    try:
        conn.execute("PRAGMA journal_mode = WAL")
        conn.executescript(SCHEMA)
    finally:
        conn.close()


@contextmanager
def transaction(conn: sqlite3.Connection) -> Iterator[sqlite3.Connection]:
    """显式事务：成功提交，异常回滚并向上抛出。"""
    conn.execute("BEGIN IMMEDIATE")
    try:
        yield conn
        conn.execute("COMMIT")
    except Exception:
        conn.execute("ROLLBACK")
        raise


# ---------------------------------------------------------------------------
# 读取
# ---------------------------------------------------------------------------

def get_meter_rows(conn: sqlite3.Connection, account: str) -> list[MeterRow]:
    cur = conn.execute(
        "SELECT month, take_kwh, feed_kwh FROM meter_readings "
        "WHERE account = ? ORDER BY month",
        (account,),
    )
    rows = [
        MeterRow(r["month"], parse_month(r["month"]), r["take_kwh"], r["feed_kwh"])
        for r in cur.fetchall()
    ]
    return rows


def get_active_bills(conn: sqlite3.Connection, account: str) -> list[dict[str, Any]]:
    cur = conn.execute(
        "SELECT id, month, payable_kwh, batch_id, action, created_at "
        "FROM bill_records WHERE account = ? AND status = 'active' ORDER BY month",
        (account,),
    )
    return [dict(r) for r in cur.fetchall()]


def get_bill_history(conn: sqlite3.Connection, account: str, limit: int = 200) -> list[dict[str, Any]]:
    cur = conn.execute(
        "SELECT id, month, payable_kwh, batch_id, action, status, supersedes_id, "
        "note, created_at, withdrawn_at FROM bill_records "
        "WHERE account = ? ORDER BY id DESC LIMIT ?",
        (account, limit),
    )
    return [dict(r) for r in cur.fetchall()]


def get_stored_result(conn: sqlite3.Connection, account: str) -> dict[str, Any] | None:
    cur = conn.execute(
        "SELECT account, batch_id, status, solutions_json, snapshot_json, updated_at "
        "FROM recon_results WHERE account = ?",
        (account,),
    )
    row = cur.fetchone()
    if row is None:
        return None
    snap = json.loads(row["snapshot_json"])
    snap["_stored"] = True
    snap["_batch_id"] = row["batch_id"]
    snap["_updated_at"] = row["updated_at"]
    return snap


def list_accounts(db_path: str | Path = DEFAULT_DB_PATH) -> list[dict[str, Any]]:
    conn = connect(db_path)
    try:
        cur = conn.execute(
            """
            SELECT a.account AS account,
                   (SELECT COUNT(*) FROM meter_readings m WHERE m.account = a.account) AS meter_count,
                   (SELECT COUNT(*) FROM bill_records b
                      WHERE b.account = a.account AND b.status = 'active') AS active_bill_count,
                   r.solutions_json AS solutions_json,
                   r.updated_at AS result_updated_at
            FROM (
                SELECT DISTINCT account FROM meter_readings
                UNION
                SELECT DISTINCT account FROM bill_records
                UNION
                SELECT DISTINCT account FROM recon_results
            ) a
            LEFT JOIN recon_results r ON r.account = a.account
            ORDER BY a.account
            """
        )
        out = []
        for r in cur.fetchall():
            item = dict(r)
            try:
                item["solutions"] = json.loads(r["solutions_json"] or "[]")
            except json.JSONDecodeError:
                item["solutions"] = []
            out.append(item)
        return out
    finally:
        conn.close()


# ---------------------------------------------------------------------------
# 结果重算与持久化（必须在事务内调用）
# ---------------------------------------------------------------------------

def recompute_and_store(
    conn: sqlite3.Connection, account: str, batch_id: str
) -> dict[str, Any]:
    meters = get_meter_rows(conn, account)
    bills = get_active_bills(conn, account)
    snapshot = evaluate(account, meters, bills)
    snapshot["batch_id"] = batch_id
    snapshot["stored_at"] = now_str()

    conn.execute(
        """
        INSERT INTO recon_results (account, batch_id, status, solutions_json, snapshot_json, updated_at)
        VALUES (?, ?, ?, ?, ?, ?)
        ON CONFLICT(account) DO UPDATE SET
            batch_id = excluded.batch_id,
            status = excluded.status,
            solutions_json = excluded.solutions_json,
            snapshot_json = excluded.snapshot_json,
            updated_at = excluded.updated_at
        """,
        (
            account,
            batch_id,
            snapshot["status"],
            json.dumps(snapshot["solutions"], ensure_ascii=False),
            json.dumps(snapshot, ensure_ascii=False),
            snapshot["stored_at"],
        ),
    )
    return snapshot


def _record_batch(
    conn: sqlite3.Connection, batch_id: str, account: str, kind: str, detail: dict[str, Any]
) -> None:
    conn.execute(
        "INSERT INTO bill_batches (batch_id, account, kind, detail, created_at) "
        "VALUES (?, ?, ?, ?, ?)",
        (batch_id, account, kind, json.dumps(detail, ensure_ascii=False), now_str()),
    )


# ---------------------------------------------------------------------------
# 写操作（每个都是一个完整事务）
# ---------------------------------------------------------------------------

def upload_meters(
    db_path: str | Path, account: str, rows: list[MeterRow], source: str = "csv"
) -> dict[str, Any]:
    """用一份完整连续月份抄表 CSV 替换该账户的抄表，并整批重算结果。"""
    account = normalize_account(account)
    if not rows:
        raise ReconcileError("抄表数据为空，无法上传")
    batch_id = new_batch_id()
    conn = connect(db_path)
    try:
        with transaction(conn):
            _record_batch(conn, batch_id, account, "meter_upload",
                          {"source": source, "months": [r.month for r in rows]})
            conn.execute("DELETE FROM meter_readings WHERE account = ?", (account,))
            ts = now_str()
            conn.executemany(
                "INSERT INTO meter_readings (account, month, take_kwh, feed_kwh, source_batch, updated_at) "
                "VALUES (?, ?, ?, ?, ?, ?)",
                [(account, r.month, r.take_kwh, r.feed_kwh, batch_id, ts) for r in rows],
            )
            snapshot = recompute_and_store(conn, account, batch_id)
        return {"batch_id": batch_id, "account": account, "snapshot": snapshot}
    finally:
        conn.close()


def submit_bill_batch(
    db_path: str | Path, account: str, entries: list[BillEntry], source: str = "csv"
) -> dict[str, Any]:
    """整批写入账单（补报 / 更正）。

    * 批内月份重复已在解析阶段拒绝；
    * 某月已有 active 账单 -> 旧行置 superseded，插入更正行；
    * 否则 -> 插入补报行；
    * 全部写入与结果重算同一事务，失败整体回滚。
    """
    account = normalize_account(account)
    if not entries:
        raise ReconcileError("账单批次为空")
    batch_id = new_batch_id()
    conn = connect(db_path)
    applied: list[dict[str, Any]] = []
    try:
        with transaction(conn):
            _record_batch(conn, batch_id, account, "bill_batch",
                          {"source": source, "count": len(entries),
                           "months": [e.month for e in entries]})
            ts = now_str()
            for e in entries:
                old = conn.execute(
                    "SELECT id, payable_kwh FROM bill_records "
                    "WHERE account = ? AND month = ? AND status = 'active'",
                    (account, e.month),
                ).fetchone()
                if old is not None:
                    conn.execute(
                        "UPDATE bill_records SET status = 'superseded' WHERE id = ?",
                        (old["id"],),
                    )
                    cur = conn.execute(
                        "INSERT INTO bill_records "
                        "(account, month, payable_kwh, batch_id, action, status, supersedes_id, created_at) "
                        "VALUES (?, ?, ?, ?, 'correct', 'active', ?, ?)",
                        (account, e.month, e.payable_kwh, batch_id, old["id"], ts),
                    )
                    applied.append({
                        "month": e.month, "payable_kwh": e.payable_kwh,
                        "action": "correct", "supersedes_id": old["id"],
                        "old_payable_kwh": old["payable_kwh"], "new_id": cur.lastrowid,
                    })
                else:
                    cur = conn.execute(
                        "INSERT INTO bill_records "
                        "(account, month, payable_kwh, batch_id, action, status, created_at) "
                        "VALUES (?, ?, ?, ?, 'report', 'active', ?)",
                        (account, e.month, e.payable_kwh, batch_id, ts),
                    )
                    applied.append({
                        "month": e.month, "payable_kwh": e.payable_kwh,
                        "action": "report", "new_id": cur.lastrowid,
                    })
            snapshot = recompute_and_store(conn, account, batch_id)
        return {"batch_id": batch_id, "account": account, "applied": applied, "snapshot": snapshot}
    finally:
        conn.close()


def withdraw_bill(db_path: str | Path, account: str, month_text: str) -> dict[str, Any]:
    """按月撤回当前有效账单；记录保留，结果整批重算。"""
    account = normalize_account(account)
    idx = parse_month(month_text)
    month = f"{idx // 12:04d}-{idx % 12 + 1:02d}"
    batch_id = new_batch_id()
    conn = connect(db_path)
    try:
        with transaction(conn):
            old = conn.execute(
                "SELECT id, payable_kwh, action FROM bill_records "
                "WHERE account = ? AND month = ? AND status = 'active'",
                (account, month),
            ).fetchone()
            if old is None:
                raise ReconcileError(f"账户 {account} 在 {month} 没有有效账单，无需撤回")
            ts = now_str()
            conn.execute(
                "UPDATE bill_records SET status = 'withdrawn', withdrawn_at = ? WHERE id = ?",
                (ts, old["id"]),
            )
            _record_batch(conn, batch_id, account, "withdraw",
                          {"month": month, "bill_id": old["id"], "payable_kwh": old["payable_kwh"]})
            snapshot = recompute_and_store(conn, account, batch_id)
        return {"batch_id": batch_id, "account": account, "month": month,
                "withdrawn_id": old["id"], "snapshot": snapshot}
    finally:
        conn.close()


def reset_account(db_path: str | Path, account: str) -> dict[str, Any]:
    """清空某账户的全部抄表、账单与结果（演示重置用）。"""
    account = normalize_account(account)
    batch_id = new_batch_id()
    conn = connect(db_path)
    try:
        with transaction(conn):
            _record_batch(conn, batch_id, account, "reset", {})
            conn.execute("DELETE FROM meter_readings WHERE account = ?", (account,))
            conn.execute("DELETE FROM bill_records WHERE account = ?", (account,))
            conn.execute("DELETE FROM recon_results WHERE account = ?", (account,))
        return {"batch_id": batch_id, "account": account, "reset": True}
    finally:
        conn.close()


def get_state(db_path: str | Path, account: str) -> dict[str, Any]:
    """组装页面所需的完整状态；若结果表缺失则当场计算（不写库）。"""
    account = normalize_account(account)
    conn = connect(db_path)
    try:
        meters = get_meter_rows(conn, account)
        bills = get_active_bills(conn, account)
        history = get_bill_history(conn, account)
        result = get_stored_result(conn, account)
        if result is None and meters:
            result = evaluate(account, meters, bills)
            result["_stored"] = False
        return {
            "account": account,
            "meters": [
                {"month": m.month, "take_kwh": m.take_kwh, "feed_kwh": m.feed_kwh}
                for m in meters
            ],
            "bills": [
                {"id": b["id"], "month": b["month"], "payable_kwh": b["payable_kwh"],
                 "action": b["action"], "batch_id": b["batch_id"], "created_at": b["created_at"]}
                for b in bills
            ],
            "history": history,
            "result": result,
        }
    finally:
        conn.close()
