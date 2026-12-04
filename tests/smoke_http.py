"""Flask 路由端到端冒烟测试（使用 Flask test client + 临时 SQLite）。

运行：PYTHONPATH=/workspace/.deps python3 tests/smoke_http.py
"""
import io
import os
import shutil
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

TMP = Path(tempfile.mkdtemp(prefix="pvrecon_http_"))
os.environ["DB_PATH"] = str(TMP / "http_recon.db")

from app.web import create_app  # noqa: E402

SAMPLES = ROOT / "samples"
METER_CSV = (SAMPLES / "meter_sample.csv").read_bytes()
BILLS_OK = (SAMPLES / "bills_sample_ok.csv").read_text(encoding="utf-8")
BILLS_CONFLICT = (SAMPLES / "bills_sample_conflict.csv").read_text(encoding="utf-8")

PASS = 0
FAIL = 0


def check(cond, name, extra=""):
    global PASS, FAIL
    if cond:
        PASS += 1
        print(f"  ✓ {name}")
    else:
        FAIL += 1
        print(f"  ✗ FAIL: {name} {extra}")


app = create_app(os.environ["DB_PATH"])
app.testing = True
client = app.test_client()


def jpost(path, payload):
    return client.post(path, json=payload)


print("== 基础页面与健康检查 ==")
r = client.get("/healthz")
check(r.status_code == 200 and r.get_json()["ok"] is True, "GET /healthz 200")
r = client.get("/")
check(r.status_code == 200 and "光伏抵扣规则切换月核对台".encode() in r.data, "GET / 渲染核对页标题")
r = client.get("/samples/meter")
check(r.status_code == 200 and b"2024-07,100,200" in r.data, "GET /samples/meter 提供样例 CSV")
r = client.get("/samples/nope")
check(r.status_code == 404, "未知样例 404")

print("== 空账户状态 ==")
r = client.get("/api/state?account=smoke")
data = r.get_json()
check(r.status_code == 200 and data["ok"] and data["state"]["meters"] == []
      and data["state"]["result"] is None, "新账户状态为空")

print("== 上传样例抄表（JSON CSV，中文表头）==")
r = jpost("/api/meters/upload", {"account": "smoke", "csv": METER_CSV.decode("utf-8")})
data = r.get_json()
check(r.status_code == 200 and data["ok"], f"抄表上传成功: {data.get('message') or data}")
check(len(data["state"]["meters"]) == 12, "返回状态含 12 个月抄表")
check(data["state"]["result"]["solutions"] == [f"2024-{m:02d}" for m in range(1, 13)],
      "无账单时 12 个候选全部兼容")

print("== 提交可解账单整批 ==")
r = jpost("/api/bills/batch", {"account": "smoke", "csv": BILLS_OK})
data = r.get_json()
check(r.status_code == 200 and data["ok"], f"账单批次提交成功: {data.get('message') or data}")
check(sum(1 for a in data["applied"] if a["action"] == "report") == 12, "12 张均为补报")
sol = data["state"]["result"]["solutions"]
check(sol == ["2024-07"], f"全部账单对上 -> 唯一切换月 2024-07，实际 {sol}")
check(data["state"]["result"]["critical_bill"] is None, "可解时无关键账单")

print("== 重复提交同批（更正语义）==")
r = jpost("/api/bills/batch", {"account": "smoke", "csv": BILLS_OK})
data = r.get_json()
check(r.status_code == 200 and all(a["action"] == "correct" for a in data["applied"]),
      "同月已有账单 -> 本批全部按更正处理")
check(len(data["state"]["bills"]) == 12 and len(data["state"]["history"]) == 24,
      "有效账单仍 12 张，流水累计 24 行")
check(data["state"]["result"]["solutions"] == ["2024-07"], "更正为相同值后唯一解不变")

print("== 提交矛盾账单（12月 80->50）==")
r = jpost("/api/bills/batch", {"account": "smoke", "csv": BILLS_CONFLICT})
data = r.get_json()
res = data["state"]["result"]
check(r.status_code == 200 and data["ok"], "矛盾但合法的账单批次照常入库（200）")
check(res["solutions"] == [], "无解")
c = res["critical_bill"]
check(c is not None and c["month"] == "2024-12" and c["payable_kwh"] == 50,
      f"关键账单定位 2024-12/50，实际 {c and (c['month'], c['payable_kwh'])}")
check(len(c["killed"]) == 6, "关键账单排除最后 6 个候选")

print("== 按月撤回 2024-12 ==")
r = jpost("/api/bills/withdraw", {"account": "smoke", "month": "2024-12"})
data = r.get_json()
check(r.status_code == 200 and data["ok"], f"撤回成功: {data.get('message')}")
sol = data["state"]["result"]["solutions"]
check(sol == ["2024-07", "2024-08", "2024-09", "2024-10", "2024-11", "2024-12"],
      f"撤回后 11 张账单 -> 6 个兼容候选，实际 {sol}")
r = jpost("/api/bills/withdraw", {"account": "smoke", "month": "2024-12"})
check(r.status_code == 400 and "没有有效账单" in r.get_json()["error"], "重复撤回返回 400 中文错误")

print("== 输入校验与整批失败回滚（HTTP 层）==")
bad_gap = "月份,取电量,上网量\n2024-01,100,0\n2024-03,100,0\n"
r = jpost("/api/meters/upload", {"account": "smoke", "csv": bad_gap})
check(r.status_code == 400 and "连续" in r.get_json()["error"], "不连续抄表 400 且提示连续")

r = jpost("/api/bills/batch", {"account": "smoke", "rows": [
    {"month": "2024-01", "payable_kwh": 100},
    {"month": "2024-02", "payable_kwh": -3},
]})
err = r.get_json().get("error", "")
check(r.status_code == 400 and ("非负" in err or "负数" in err), f"批次中含负电量 -> 400（{err}）")
state = client.get("/api/state?account=smoke").get_json()["state"]
feb = [b for b in state["bills"] if b["month"] == "2024-02"][0]
check(feb["payable_kwh"] == 100, "非法批次整批未写入：2 月账单保持 100")
check(state["result"]["solutions"] == ["2024-07", "2024-08", "2024-09", "2024-10", "2024-11", "2024-12"],
      "失败后结果仍是上一版（撤回 12 月后的 6 候选）")

r = jpost("/api/bills/batch", {"account": "smoke", "rows": [{"month": "2025-13", "payable_kwh": 1}]})
check(r.status_code == 400 and "月份" in r.get_json()["error"], "非法月份 400")

r = client.post("/api/bills/batch", data="not-json", content_type="text/plain")
# 非 JSON 且无 csv/rows -> 400
check(r.status_code == 400, "畸形请求体 400")

print("== multipart 文件上传路径 ==")
r = client.post(
    "/api/meters/upload",
    data={"account": "fileacct", "file": (io.BytesIO(METER_CSV), "meter.csv")},
    content_type="multipart/form-data",
)
check(r.status_code == 200 and r.get_json()["ok"], "multipart 抄表上传成功")
r = client.post(
    "/api/bills/batch",
    data={"account": "fileacct", "file": (io.BytesIO(BILLS_OK.encode()), "bills.csv")},
    content_type="multipart/form-data",
)
data = r.get_json()
check(r.status_code == 200 and data["state"]["result"]["solutions"] == ["2024-07"],
      "multipart 账单上传 -> 唯一解 2024-07")

print("== 账户列表与重置 ==")
r = client.get("/api/accounts")
accs = {a["account"]: a for a in r.get_json()["accounts"]}
check("smoke" in accs and "fileacct" in accs, "账户列表包含 smoke 与 fileacct")
check(accs["smoke"]["active_bill_count"] == 11, "smoke 有效账单数 11（12 月已撤回）")
r = jpost("/api/reset", {"account": "smoke"})
check(r.status_code == 200 and r.get_json()["ok"], "重置 200")
state = client.get("/api/state?account=smoke").get_json()["state"]
check(state["meters"] == [] and state["bills"] == [] and state["result"] is None, "重置后为空")

print("== 404/413 ==")
r = client.get("/api/nope")
check(r.status_code == 404 and r.get_json()["ok"] is False, "未知 API 404 JSON")

shutil.rmtree(TMP, ignore_errors=True)
print(f"\n================ HTTP 冒烟结果：{PASS} 通过 / {FAIL} 失败 ================")
sys.exit(1 if FAIL else 0)
