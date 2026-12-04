"""核心领域逻辑与 SQLite 事务的离线测试（仅标准库，直接运行）。

运行：python3 tests/test_core.py
"""
import os
import shutil
import sqlite3
import sys
import tempfile
import types
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from app import storage
from app.reconcile import (  # noqa: E402
    BillEntry,
    MeterRow,
    ReconcileError,
    evaluate,
    month_label,
    parse_bill_csv,
    parse_bill_rows,
    parse_meter_csv,
    parse_month,
    simulate,
)

SAMPLES = ROOT / "samples"
METER_CSV = (SAMPLES / "meter_sample.csv").read_text(encoding="utf-8")
BILLS_OK_CSV = (SAMPLES / "bills_sample_ok.csv").read_text(encoding="utf-8")
BILLS_CONFLICT_CSV = (SAMPLES / "bills_sample_conflict.csv").read_text(encoding="utf-8")

BASE = parse_month("2024-01")
MONTHS = [month_label(BASE + i) for i in range(12)]
TAKE = [100] * 12
FEED_DESIGN1 = [0, 0, 260, 0, 0, 220, 200, 260, 0, 0, 0, 0]
TRUE_DUE_S6 = [100, 100, 0, 0, 40, 0, 0, 0, 0, 0, 0, 80]

PASS = 0
FAIL = 0


def check(cond, name):
    global PASS, FAIL
    if cond:
        PASS += 1
        print(f"  ✓ {name}")
    else:
        FAIL += 1
        print(f"  ✗ FAIL: {name}")


def section(name):
    print(f"\n== {name} ==")


# ---------------------------------------------------------------- 月份/解析
section("月份与整数解析")
check(parse_month("2024-07") == 2024 * 12 + 6, "YYYY-MM 解析为绝对月序号")
check(parse_month("2024/7") == parse_month("2024-07"), "YYYY/M 简写兼容")
check(parse_month("202407") == parse_month("2024-07"), "YYYYMM 兼容")
check(month_label(parse_month("2024-12") + 1) == "2025-01", "跨年月份标签")
for bad in ["", "2024-13", "2024-00", "abc"]:
    try:
        parse_month(bad)
        check(False, f"非法月份应报错: {bad!r}")
    except ReconcileError:
        check(True, f"非法月份被拒绝: {bad!r}")
check(parse_month("2024-1") == parse_month("2024-01"), "单数字月份 2024-1 规范化为 2024-01")

section("CSV 解析：样例与表头兼容")
meters = parse_meter_csv(METER_CSV)
check(len(meters) == 12, "样例抄表解析出 12 个月")
check([m.month for m in meters] == MONTHS, "月份按升序且连续")
check(meters[2].take_kwh == 100 and meters[2].feed_kwh == 260, "中文表头列映射正确（3月 100/260）")

headerless = "2024-01,100,0\n2024-02,100,10\n"
hm = parse_meter_csv(headerless)
check(len(hm) == 2 and hm[1].feed_kwh == 10, "无表头抄表纯行按 月份,取电,上网 解析")

bills = parse_bill_csv(BILLS_OK_CSV)
check(len(bills) == 12 and bills[-1].payable_kwh == 80, "样例账单解析 12 行，12月=80")
hb = parse_bill_csv("2024-01,100\n2024-02,0\n")
check(hb[0].payable_kwh == 100 and hb[1].payable_kwh == 0, "无表头账单纯行解析")
rows = parse_bill_rows([{"month": "2024-03", "payable_kwh": "42"}, {"月份": "2024-04", "应付电量": 7}])
check([r.month for r in rows] == ["2024-03", "2024-04"] and rows[1].payable_kwh == 7, "JSON 账单行 + 中文键兼容")

for bad_csv, frag in [
    ("月份,取电量,上网量\n2024-01,100,0\n2024-03,100,0\n", "缺失月份"),
    ("月份,取电量,上网量\n2024-01,-5,0\n", "非负"),
    ("月份,取电量,上网量\n2024-01,1.5,0\n", "整数"),
    ("月份,取电量\n2024-01,100\n", "缺少必需列"),
    ("月份,应付电量\n2024-01,100\n2024-01,200\n", "重复"),
]:
    try:
        parse_meter_csv(bad_csv) if "取电量" in bad_csv and "上网量" in bad_csv else parse_bill_csv(bad_csv)
        check(False, f"非法 CSV 应报错（含 {frag}）")
    except ReconcileError as e:
        check(frag in str(e), f"非法 CSV 报错信息包含「{frag}」：{e}")

# ---------------------------------------------------------------- 模拟引擎
section("抵扣模拟：有效期含当月 + 最早到期优先")
rows1 = [MeterRow(m, BASE + i, TAKE[i], FEED_DESIGN1[i]) for i, m in enumerate(MONTHS)]
s6 = simulate(rows1, 6)
check([r.due_kwh for r in s6] == TRUE_DUE_S6, f"设计样例在切换 2024-07 下的应付向量正确: {[r.due_kwh for r in s6]}")
check(s6[5].validity_months == 12 and s6[5].lot_expiry_month == "2025-05", "6月批次按旧12月规则，到期 2025-05（含当月 +11）")
check(s6[6].validity_months == 3 and s6[6].lot_expiry_month == "2024-09", "7月批次按新3月规则，到期 2024-09（含当月 +2）")
check(s6[7].lot_expiry_month == "2024-10", "8月批次到期 2024-10")

# 单批次：1月上网 300，每月取电 100；候选 s=0（全部3个月）-> 1/2/3月抵扣，4月起应付100，
# 且 3 月是到期月（exp=3月序号2）仍可使用最后 100。
single = [MeterRow("2024-01", BASE, 100, 300)] + [
    MeterRow(month_label(BASE + i), BASE + i, 100, 0) for i in range(1, 6)]
sim0 = simulate(single, 0)
check([r.due_kwh for r in sim0] == [0, 0, 0, 100, 100, 100], "3个月窗口：批次在第3个自然月用尽，第4月失效")
check(sim0[2].used_kwh == 100 and sim0[2].credits_left_kwh == 0, "到期当月仍可抵扣（含当月）")

# FIFO：两批次跨月到期顺序的基础轨迹（s=0 全部按 3 个月规则）。
fifo = [
    MeterRow("2024-01", BASE, 100, 100),   # A 当月产生当月抵扣完
    MeterRow("2024-02", BASE + 1, 100, 100),  # B 同上
    MeterRow("2024-03", BASE + 2, 100, 0),
    MeterRow("2024-04", BASE + 3, 100, 0),
    MeterRow("2024-05", BASE + 4, 100, 0),
]
f = simulate(fifo, 0)
# 1月：A 抵 100 -> due0；2月：B 抵 100 -> due0；3月起无额度 -> 100
check([r.due_kwh for r in f] == [0, 0, 100, 100, 100], "FIFO 基础轨迹（每批当月量级）")

# 到期失效轨迹：1月 A=100（3月到期），2月 B=160（4月到期），
# 3月先用 A 100；4月用 B 100 剩 60（到期当月仍可用）；5月 B 已失效 -> 全额应付。
fifo2 = [
    MeterRow("2024-01", BASE, 0, 100),
    MeterRow("2024-02", BASE + 1, 0, 160),
    MeterRow("2024-03", BASE + 2, 100, 0),
    MeterRow("2024-04", BASE + 3, 100, 0),
    MeterRow("2024-05", BASE + 4, 100, 0),
    MeterRow("2024-06", BASE + 5, 100, 0),
]
f2 = simulate(fifo2, 0)
check([r.due_kwh for r in f2] == [0, 0, 0, 0, 100, 100],
      f"批次到期失效 + 到期当月可用轨迹: {[r.due_kwh for r in f2]}")

# 最早到期优先（FIFO）顺序性：3 月同时有 A（3月到期,100）与 B（4月到期,100），
# 当月取电 150 -> 先耗尽 A，再用 B 50；4 月 B 剩余 50 仍可抵扣 -> 4月应付 50。
# 若错误地先用晚到期的 B，则 A 在 3 月底到期作废，4 月应付会是 100。
fifo3 = [
    MeterRow("2024-01", BASE, 0, 100),
    MeterRow("2024-02", BASE + 1, 0, 100),
    MeterRow("2024-03", BASE + 2, 150, 0),
    MeterRow("2024-04", BASE + 3, 100, 0),
    MeterRow("2024-05", BASE + 4, 100, 0),
]
f3 = simulate(fifo3, 0)
check([r.due_kwh for r in f3] == [0, 0, 0, 50, 100],
      f"抵扣严格按最早到期批次优先: {[r.due_kwh for r in f3]}（期望 [0,0,0,50,100]）")
check(f3[2].used_kwh == 150 and f3[3].used_kwh == 50, "3月抵扣150、4月用B剩余50")

# ---------------------------------------------------------------- evaluate
section("全候选核对与关键账单")
ok_bills = [{"month": MONTHS[i], "payable_kwh": TRUE_DUE_S6[i]} for i in range(12)]
snap = evaluate("demo", rows1, ok_bills)
check(snap["solutions"] == ["2024-07"], f"可解样例唯一解 = 2024-07，实际 {snap['solutions']}")
check(snap["critical_bill"] is None, "有解时无关键账单")
check(len(snap["matrix"]) == 12 and len(snap["matrix"][0]["cells"]) == 12, "矩阵 12 账单 × 12 候选")
check(all(c["match"] for c in snap["matrix"][6]["cells"] if c["switch"] == "2024-07"),
      "矩阵中 2024-07 列全部 ✓")

# 矛盾样例：12 月账单 80 -> 50（所有候选 12 月只可能 100/80/20）
conf_bills = [dict(b) for b in ok_bills]
conf_bills[-1]["payable_kwh"] = 50
snap2 = evaluate("demo", rows1, conf_bills)
check(snap2["solutions"] == [], "矛盾账单下无解")
c = snap2["critical_bill"]
check(c is not None and c["month"] == "2024-12" and c["payable_kwh"] == 50,
      f"关键账单为 2024-12/50，实际 {c and c['month']}/{c and c['payable_kwh']}")
killed_switches = [k["switch"] for k in c["killed"]]
check(killed_switches == ["2024-07", "2024-08", "2024-09", "2024-10", "2024-11", "2024-12"],
      f"关键账单排除的是收窄后剩余 6 个候选: {killed_switches}")
dues = {k["switch"]: k["computed_due_kwh"] for k in c["killed"]}
check(dues["2024-07"] == 80 and dues["2024-08"] == 20, "关键账单给出各候选计算应付（80 / 20）")
walk_last = snap2["elimination_walk"][-1]
check(walk_last["month"] == "2024-12" and walk_last["survivors_after"] == [], "收窄过程最后一行候选为空")

# 无账单：全部候选兼容
snap0 = evaluate("demo", rows1, [])
check(snap0["solutions"] == MONTHS and snap0["critical_bill"] is None, "无账单时全部 12 个候选均兼容")

# 范围外账单不参与排除
snap_oor = evaluate("demo", rows1, ok_bills + [{"month": "2025-03", "payable_kwh": 999}])
check(len(snap_oor["out_of_range_bills"]) == 1 and snap_oor["solutions"] == ["2024-07"],
      "范围外账单单独列出且不影响候选判定")

# 早期关键账单：5 月账单改成 41（该月所有候选计算值都是 40）
early_conf = [dict(b) for b in ok_bills]
early_conf[4]["payable_kwh"] = 41
snap3 = evaluate("demo", rows1, early_conf)
check(snap3["critical_bill"]["month"] == "2024-05", "5月矛盾时第一张排除全部的账单就是 5 月")
check(len(snap3["critical_bill"]["killed"]) == 12, "5月账单一次性排除全部 12 个候选")

# ---------------------------------------------------------------- 存储事务
section("SQLite 存储与整批事务")
tmpdir = tempfile.mkdtemp(prefix="pvrecon_test_")
db_path = Path(tmpdir) / "test_recon.db"
try:
    storage.init_db(db_path)
    up = storage.upload_meters(db_path, "acct1", meters, source="test")
    # 尚无账单时没有约束，全部 12 个切换月候选都兼容
    check(up["snapshot"]["solutions"] == MONTHS, "upload_meters 后无账单：全部候选兼容")

    bp = storage.submit_bill_batch(db_path, "acct1", bills, source="test")
    check(len(bp["applied"]) == 12 and all(a["action"] == "report" for a in bp["applied"]),
          "首批 12 张账单全部为补报")
    state = storage.get_state(db_path, "acct1")
    check(len(state["bills"]) == 12 and state["result"]["solutions"] == ["2024-07"],
          "状态接口数据：12 有效账单 + 唯一解")
    check(len(state["history"]) == 12, "账单流水 12 行")

    # 更正 12 月 -> 50（矛盾）
    corr = [BillEntry("2024-12", parse_month("2024-12"), 50)]
    storage.submit_bill_batch(db_path, "acct1", corr, source="test")
    state = storage.get_state(db_path, "acct1")
    dec = [b for b in state["bills"] if b["month"] == "2024-12"][0]
    check(dec["payable_kwh"] == 50 and dec["action"] == "correct", "更正后 12 月有效账单=50 且动作 correct")
    check(len(state["history"]) == 13, "更正留痕：流水增至 13 行，旧单 superseded")
    old_dec = [h for h in state["history"] if h["month"] == "2024-12"]
    check(any(h["status"] == "superseded" and h["payable_kwh"] == 80 for h in old_dec),
          "旧 12 月账单 80 被置为 superseded 且保留")
    check(state["result"]["critical_bill"] and state["result"]["critical_bill"]["month"] == "2024-12",
          "更正为矛盾值后结果整批重算为无解 + 关键账单 12 月")

    # 撤回 12 月 -> 回到 11 张账单，兼容候选收窄为 07..12
    wd = storage.withdraw_bill(db_path, "acct1", "2024-12")
    state = storage.get_state(db_path, "acct1")
    check(len(state["bills"]) == 11, "撤回后有效账单 11 张")
    withdrawn = [h for h in state["history"] if h["month"] == "2024-12" and h["status"] == "withdrawn"]
    check(len(withdrawn) == 1 and withdrawn[0]["withdrawn_at"], "撤回行状态 withdrawn 且有时间戳")
    check(state["result"]["solutions"] == ["2024-07", "2024-08", "2024-09", "2024-10", "2024-11", "2024-12"],
          f"缺 12 月账单后解为 07..12 共 6 个，实际 {state['result']['solutions']}")

    # 撤回不存在的月份应报错
    try:
        storage.withdraw_bill(db_path, "acct1", "2024-01")  # 1月仍有效 -> 可以撤回
        storage.withdraw_bill(db_path, "acct1", "2024-01")  # 第二次 -> 无有效
        check(False, "重复撤回应报错")
    except ReconcileError:
        check(True, "重复撤回同一月账单被拒绝")
    # 把 1 月恢复（直接再补报），便于后续原子性断言
    storage.submit_bill_batch(db_path, "acct1", [BillEntry("2024-01", parse_month("2024-01"), 100)])

    # --- 原子性 A：绕过解析塞负电量，触发 CHECK 约束，整批回滚 ---
    conn = storage.connect(db_path)
    before_batches = conn.execute("SELECT COUNT(*) c FROM bill_batches").fetchone()["c"]
    before_jan = conn.execute(
        "SELECT payable_kwh FROM bill_records WHERE account='acct1' AND month='2024-01' AND status='active'"
    ).fetchone()["payable_kwh"]
    before_sol = storage.get_stored_result(conn, "acct1")["solutions"]
    conn.close()

    bad_entries = [types.SimpleNamespace(month="2024-02", idx=parse_month("2024-02"), payable_kwh=-7)]
    try:
        storage.submit_bill_batch(db_path, "acct1", bad_entries)
        check(False, "负电量写入应触发约束错误")
    except sqlite3.IntegrityError:
        check(True, "非法（负）账单触发 SQLite CHECK 错误")
    state = storage.get_state(db_path, "acct1")
    check([b for b in state["bills"] if b["month"] == "2024-01"][0]["payable_kwh"] == before_jan,
          "回滚后原 1 月账单不变")
    check(state["result"]["solutions"] == before_sol, "回滚后原核对结果保持不变")
    conn = storage.connect(db_path)
    after_batches = conn.execute("SELECT COUNT(*) c FROM bill_batches").fetchone()["c"]
    conn.close()
    check(after_batches == before_batches, "回滚后批次记录也未残留")

    # --- 原子性 B：重算阶段注入异常，账单写入随事务回滚 ---
    orig_recompute = storage.recompute_and_store
    def boom(_conn, _account, _batch):
        raise RuntimeError("injected recompute failure")
    storage.recompute_and_store = boom
    try:
        try:
            storage.submit_bill_batch(
                db_path, "acct1", [BillEntry("2024-03", parse_month("2024-03"), 999)])
            check(False, "注入重算失败应向上抛出")
        except RuntimeError as e:
            check("injected" in str(e), "重算异常被传播")
        state = storage.get_state(db_path, "acct1")
        mar = [b for b in state["bills"] if b["month"] == "2024-03"][0]
        check(mar["payable_kwh"] == 0, "重算失败回滚：3 月账单仍是原值 0，未变成 999")
        check(state["result"]["solutions"] == before_sol, "重算失败回滚：结果快照仍是上一版")
    finally:
        storage.recompute_and_store = orig_recompute

    # 重置
    storage.reset_account(db_path, "acct1")
    state = storage.get_state(db_path, "acct1")
    check(state["meters"] == [] and state["bills"] == [] and state["result"] is None, "重置后账户数据清空")

    accounts = storage.list_accounts(db_path)
    check(isinstance(accounts, list), "账户列表可查询")
finally:
    shutil.rmtree(tmpdir, ignore_errors=True)

print(f"\n================ 核心测试结果：{PASS} 通过 / {FAIL} 失败 ================")
sys.exit(1 if FAIL else 0)
