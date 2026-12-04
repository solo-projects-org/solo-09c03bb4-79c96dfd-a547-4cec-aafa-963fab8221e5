"""Gunicorn / 本地启动入口：gunicorn -b 0.0.0.0:8000 wsgi:app"""

import os

from app.web import create_app

app = create_app(os.environ.get("DB_PATH") or None)

if __name__ == "__main__":
    app.run(host="0.0.0.0", port=int(os.environ.get("PORT", "8000")), debug=False)
