"""Flask 路由：核对页与 JSON API。

启动（本地）：
    PYTHONPATH=.deps python3 wsgi.py
或：
    PYTHONPATH=.deps python3 -m flask --app app.web:create_app run --port 8000

容器内由 gunicorn 加载 ``wsgi:app``。
"""

from __future__ import annotations

import os
from pathlib import Path
from typing import Any

from flask import Flask, jsonify, render_template, request, send_from_directory

from . import storage
from .reconcile import (
    ReconcileError,
    parse_bill_csv,
    parse_bill_rows,
    parse_meter_csv,
)

PROJECT_ROOT = Path(__file__).resolve().parent.parent
SAMPLES_DIR = PROJECT_ROOT / "samples"
STATIC_DIR = PROJECT_ROOT / "static"
TEMPLATE_DIR = PROJECT_ROOT / "templates"

SAMPLE_FILES = {
    "meter": "meter_sample.csv",
    "bills_ok": "bills_sample_ok.csv",
    "bills_conflict": "bills_sample_conflict.csv",
}


def create_app(db_path: str | os.PathLike[str] | None = None) -> Flask:
    db_path = db_path or os.environ.get("DB_PATH") or storage.DEFAULT_DB_PATH
    storage.init_db(db_path)

    app = Flask(
        __name__,
        template_folder=str(TEMPLATE_DIR),
        static_folder=str(STATIC_DIR),
    )
    app.config["DB_PATH"] = str(db_path)
    app.config["MAX_CONTENT_LENGTH"] = 4 * 1024 * 1024  # 4MB，足够 CSV

    # ------------------------------------------------------------------ 页面
    @app.get("/")
    def index() -> Any:
        return render_template("index.html", default_account="demo")

    @app.get("/healthz")
    def healthz() -> Any:
        return jsonify({"ok": True, "service": "pv-switch-recon"})

    # ------------------------------------------------------------------ 样例
    @app.get("/samples/<name>")
    def sample_file(name: str) -> Any:
        filename = SAMPLE_FILES.get(name)
        if filename is None:
            return jsonify({"ok": False, "error": "未知样例文件"}), 404
        if not (SAMPLES_DIR / filename).exists():
            return jsonify({"ok": False, "error": f"样例文件缺失：{filename}"}), 404
        return send_from_directory(SAMPLES_DIR, filename, as_attachment=False)

    # ------------------------------------------------------------------ 状态
    @app.get("/api/accounts")
    def api_accounts() -> Any:
        return jsonify({"ok": True, "accounts": storage.list_accounts(app.config["DB_PATH"])})

    @app.get("/api/state")
    def api_state() -> Any:
        account = storage.normalize_account(request.args.get("account", "demo"))
        state = storage.get_state(app.config["DB_PATH"], account)
        return jsonify({"ok": True, "state": state})

    # ------------------------------------------------------------ 抄表上传
    def _extract_csv_payload() -> tuple[str, str]:
        """从 multipart 文件或 JSON/纯文本请求中取出 (account, csv_text)。"""
        ctype = request.content_type or ""
        if "multipart/form-data" in ctype:
            account = request.form.get("account", "demo")
            upload = request.files.get("file")
            if upload is None:
                raise ReconcileError("未收到上传文件（字段名应为 file）")
            raw = upload.read()
            try:
                text = raw.decode("utf-8-sig")
            except UnicodeDecodeError as exc:
                raise ReconcileError("CSV 不是 UTF-8 文本，请另存为 UTF-8 后重试") from exc
            return account, text
        data = request.get_json(silent=True)
        if isinstance(data, dict):
            account = data.get("account") or "demo"
            csv_text = data.get("csv")
            if csv_text is None and isinstance(data.get("rows"), list):
                # 允许直接传抄表行（测试/调试用）
                import csv as _csv
                import io as _io
                buf = _io.StringIO()
                w = _csv.writer(buf)
                w.writerow(["month", "take_kwh", "feed_kwh"])
                for r in data["rows"]:
                    w.writerow([r.get("month"), r.get("take_kwh"), r.get("feed_kwh")])
                csv_text = buf.getvalue()
            if csv_text is None:
                raise ReconcileError("JSON 请求需要 csv 字段（CSV 文本）")
            return account, str(csv_text)
        # 纯文本 body
        return request.args.get("account", "demo"), request.get_data(as_text=True)

    @app.post("/api/meters/upload")
    def api_upload_meters() -> Any:
        account, csv_text = _extract_csv_payload()
        rows = parse_meter_csv(csv_text)
        result = storage.upload_meters(app.config["DB_PATH"], account, rows, source="upload")
        state = storage.get_state(app.config["DB_PATH"], result["account"])
        return jsonify({
            "ok": True,
            "message": f"已写入 {len(rows)} 个月抄表并完成整批核对（批次 {result['batch_id']}）",
            "batch_id": result["batch_id"],
            "state": state,
        })

    # ------------------------------------------------------------ 账单整批
    @app.post("/api/bills/batch")
    def api_bill_batch() -> Any:
        ctype = request.content_type or ""
        if "multipart/form-data" in ctype:
            account = request.form.get("account", "demo")
            upload = request.files.get("file")
            if upload is None:
                raise ReconcileError("未收到账单 CSV 文件（字段名应为 file）")
            text = upload.read().decode("utf-8-sig")
            entries = parse_bill_csv(text)
        else:
            data = request.get_json(silent=True)
            if not isinstance(data, dict):
                raise ReconcileError("请求体必须是 JSON：{account, csv} 或 {account, rows}")
            account = data.get("account") or "demo"
            if isinstance(data.get("rows"), list):
                entries = parse_bill_rows(data["rows"])
            elif data.get("csv") is not None:
                entries = parse_bill_csv(str(data["csv"]))
            else:
                raise ReconcileError("账单批次需要 csv 文本或 rows 数组")
        result = storage.submit_bill_batch(app.config["DB_PATH"], account, entries, source="api")
        state = storage.get_state(app.config["DB_PATH"], result["account"])
        reports = sum(1 for a in result["applied"] if a["action"] == "report")
        corrects = sum(1 for a in result["applied"] if a["action"] == "correct")
        return jsonify({
            "ok": True,
            "message": f"整批 {len(entries)} 张账单已入库（补报 {reports}、更正 {corrects}），核对结果已整批更新",
            "batch_id": result["batch_id"],
            "applied": result["applied"],
            "state": state,
        })

    # ------------------------------------------------------------ 按月撤回
    @app.post("/api/bills/withdraw")
    def api_bill_withdraw() -> Any:
        data = request.get_json(silent=True) or {}
        account = data.get("account") or "demo"
        month = data.get("month") or request.args.get("month")
        if not month:
            raise ReconcileError("缺少要撤回的月份 month（YYYY-MM）")
        result = storage.withdraw_bill(app.config["DB_PATH"], account, str(month))
        state = storage.get_state(app.config["DB_PATH"], result["account"])
        return jsonify({
            "ok": True,
            "message": f"已撤回 {result['month']} 的有效账单，核对结果已更新",
            "batch_id": result["batch_id"],
            "state": state,
        })

    # ------------------------------------------------------------ 重置
    @app.post("/api/reset")
    def api_reset() -> Any:
        data = request.get_json(silent=True) or {}
        account = storage.normalize_account(data.get("account") or "demo")
        storage.reset_account(app.config["DB_PATH"], account)
        return jsonify({"ok": True, "message": f"账户 {account} 的抄表、账单与结果已清空"})

    # ------------------------------------------------------------ 错误处理
    @app.errorhandler(ReconcileError)
    def handle_reconcile_error(exc: ReconcileError) -> Any:
        return jsonify({"ok": False, "error": str(exc)}), 400

    @app.errorhandler(413)
    def handle_too_large(_exc: Any) -> Any:
        return jsonify({"ok": False, "error": "上传内容超过 4MB 限制"}), 413

    @app.errorhandler(404)
    def handle_404(exc: Any) -> Any:
        if request.path.startswith("/api/"):
            return jsonify({"ok": False, "error": "接口不存在"}), 404
        return "<h1>404 · 页面不存在</h1><p>请回到 <a href=\"/\">核对台首页</a>。</p>", 404

    @app.errorhandler(500)
    def handle_500(exc: Any) -> Any:
        app.logger.exception("服务器内部错误")
        return jsonify({"ok": False, "error": "服务器内部错误，本批写入已回滚，请查看服务日志"}), 500

    return app


app = create_app()


if __name__ == "__main__":
    port = int(os.environ.get("PORT", "8000"))
    app.run(host="0.0.0.0", port=port, debug=False)
