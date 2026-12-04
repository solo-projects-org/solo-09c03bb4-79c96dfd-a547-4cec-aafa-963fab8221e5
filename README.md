# 光伏抵扣规则切换月核对台（Flask + SQLite + Docker Compose）

园区丢失了光伏抵扣规则（上网量有效期 **12 个月 → 3 个月**）的切换日志，财务只能凭留下的
抄表（取电量 / 上网量）和账单（应付电量）反推切换月。本项目提供一个 Flask 核对页：

- 上传**单个账户连续月份**的抄表 CSV（取电量、上网量，非负整数 kWh；首月前无余电）；
- 分批补报 / 更正 / 按月撤回账单应付电量（非负整数 kWh），合法但矛盾的账单照样入库；
- 对序列内**每个可能的切换月**做逐月抵扣模拟（有效期按上网产生月的规则、含当月；
  抵扣取电量时**最早到期批次优先**），列出能同时对上全部账单的切换月；
- 无解时，按月份顺序指出**第一张让所有候选都被排除的账单**，并给出收窄过程与各候选计算值；
- 账单整批与核对结果在**同一 SQLite 事务**内更新，写入失败整体回滚，原账单与原结果保留；
- 网页内置可解样例与矛盾样例，一键载入；提供 Docker Compose 启动。

## 快速开始（Docker Compose，推荐）

```bash
docker compose up --build
# 打开 http://localhost:8000
```

- 数据库位于命名卷 `recon-data` 内的 `/data/recon.db`，容器重建数据不丢；
- 容器内置健康检查 `/healthz`；
- 端口可用 `docker compose` 中的 `8000:8000` 修改宿主机端口。

> 本仓库的交付环境没有 Docker 守护进程，因此 Compose 未在该沙箱内实际 `up`；
> 但同一 WSGI 入口 `wsgi:app` 已用 gunicorn 27 真实启动并完成全流程试跑（见文末“实测结果”）。

## 本地直接运行（无 Docker）

需要 Python 3.10+：

```bash
python3 -m pip install -r requirements.txt
python3 wsgi.py            # 默认 0.0.0.0:8000，可用 PORT 覆盖；DB_PATH 覆盖数据库路径
# 或：gunicorn -w 2 -b 0.0.0.0:8000 wsgi:app
```

然后打开 <http://localhost:8000>。

> 开发沙箱内系统 Python 没有 pip/venv，曾用 `get-pip.py` 引导并把依赖装到项目内
> `.deps/`（已被 `.gitignore` 忽略，不属于交付物），本地试跑命令为
> `PYTHONPATH=/workspace/.deps python3 wsgi.py`。

## 网页使用

1. 顶部填写/选择**账户标识**（默认 `demo`，多个账户数据互不干扰）。
2. **第 1 步**：选择抄表 CSV 上传；或点「⚡ 一键载入样例（可解：切换月 2024-07）」，
   会经真实 API 依次完成 重置 → 上传样例抄表 → 提交可解账单。
3. **第 2 步**：在文本框逐行粘贴 `月份,应付电量`（无表头也行），或选择账单 CSV 整批提交；
   同月已有有效账单时本批自动按**更正**处理（旧单置 `superseded` 留痕）。
   也可点「⚠ 一键载入矛盾样例（无解）」查看关键账单定位。
4. **第 3 步**：用月份选择器按月撤回有效账单（记录保留为 `withdrawn`），或直接点账单表每行的「撤回」。
5. 右侧查看：结论横幅与兼容切换月芯片、关键账单卡、候选收窄过程表、
   候选×账单核对矩阵（点表头切换候选）、逐月抵扣明细（规则有效期/到期月/抵扣量/计算应付/账单核对）、
   抄表与账单流水。

### CSV 格式

抄表（支持中文/英文表头，也支持无表头纯行；月份 `YYYY-MM`，兼容 `YYYY/MM`、`YYYYMM`）：

```csv
月份,取电量,上网量
2024-01,100,0
2024-02,100,0
...
```

要求：每月一行、月份不重复且**严格连续**；电量为非负整数（拒绝负数、小数、空值、千分位）。

账单：

```csv
月份,应付电量
2024-01,100
2024-05,40
2024-12,80
```

## 核对算法（`app/reconcile.py`）

设抄表月份序列为 `m_0 … m_{n-1}`，候选切换位置 `s ∈ {0,…,n-1}`（切换月即 `m_s`，
该月起新规则生效）：

- 第 `i` 月产生的上网量批次有效期 `V_i = 12`（`i < s`）或 `3`（`i ≥ s`）；
  到期绝对月序号 `e_i = idx(m_i) + V_i − 1`（**含产生当月**：12 个月 → +11，3 个月 → +2）。
- 逐月：加入当月上网批次到最小堆 `(到期月, 产生序号, 余量)`；清掉 `到期月 < 当月` 的批次；
  用当月取电量按堆顺序抵扣（最早到期优先，同到期按产生先后），抵扣量不超过当月取电量；
  `due_i = take_i − used_i`。
- 候选 `s` 对所有“在抄表月份范围内”的有效账单满足 `due_month == 应付电量` 即入选；
  账单月份超出抄表范围时无法模拟，单列“范围外账单”，不参与排除。
- **关键账单**：账单按月份排序，从全部候选开始逐张做前缀过滤；第一张使存活集合为空的账单即答案，
  快照中同时给出它之前的候选及其在该月的计算应付。

### 内置样例的“真相”

`samples/meter_sample.csv`（2024-01～2024-12，每月取电 100；上网量
3 月 260、6 月 220、7 月 200、8 月 260）按真实切换月 **2024-07** 模拟的应付向量为：

```
[100, 100, 0, 0, 40, 0, 0, 0, 0, 0, 0, 80]
```

`samples/bills_sample_ok.csv` 即该向量 → 12 张账单同时对上时**唯一解 = 2024-07**
（相邻候选在 11/12 月的计算值分别为 100/100 与 20/20，12 月账单 80 是定盘信号）。
`samples/bills_sample_conflict.csv` 仅把 12 月应付改成 `50`（所有候选 12 月只可能算出
`{100, 80, 20}`）→ 无解，关键账单 = **2024-12 / 50**，它排除最后 6 个候选（2024-07～2024-12）。

## HTTP API

| 方法 | 路径 | 说明 |
| --- | --- | --- |
| GET | `/` | 核对页 |
| GET | `/healthz` | 健康检查 |
| GET | `/samples/<meter\|bills_ok\|bills_conflict>` | 下载内置样例 CSV |
| GET | `/api/accounts` | 账户列表（抄表数/有效账单数/解/更新时间） |
| GET | `/api/state?account=demo` | 账户完整状态（抄表、有效账单、流水、结果快照） |
| POST | `/api/meters/upload` | 上传抄表：JSON `{account, csv}` 或 multipart `file` + `account` |
| POST | `/api/bills/batch` | 账单整批：JSON `{account, csv}` 或 `{account, rows:[{month,payable_kwh}]}`，或 multipart |
| POST | `/api/bills/withdraw` | `{account, month:"YYYY-MM"}` 按月撤回 |
| POST | `/api/reset` | `{account}` 清空该账户全部数据（演示重置） |

校验失败统一返回 HTTP 400 与 `{"ok":false,"error":"中文原因"}`；未捕获异常返回 500 且事务回滚。

## 数据模型（SQLite）

- `meter_readings(account, month, take_kwh, feed_kwh, …, PRIMARY KEY(account,month))`
- `bill_records`：账单流水，`action ∈ report/correct/withdraw`、`status ∈ active/superseded/withdrawn`，
  更正通过 `supersedes_id` 串链，撤回记录 `withdrawn_at`；同一账户同月至多一条 active（由事务逻辑保证）。
- `bill_batches`：每批操作的 `batch_id / kind / detail / created_at`。
- `recon_results`：每账户最新结果快照（候选、解、关键账单、收窄过程、矩阵、各候选逐月模拟 JSON），
  与账单/抄表写入**同一事务** upsert。

## 测试与实测结果

运行：

```bash
./run_tests.sh
# 或分别：
python3 tests/test_core.py
PYTHONPATH=.deps python3 tests/smoke_http.py   # 装了 Flask 时无需 PYTHONPATH
```

本次交付前在该沙箱（Python 3.11.2，Flask 3.1.3，gunicorn 27.0.1，Node 22 + jsdom 24）实测：

- `tests/test_core.py`：**65 通过 / 0 失败**——月份/CSV 校验、12/3 月有效期含当月、
  FIFO 最早到期优先（含专门区分 LIFO 的用例）、样例唯一解 2024-07、矛盾关键账单、
  无账单/范围外账单、SQLite 整批事务、负电量 CHECK 回滚、注入重算失败回滚、更正/撤回留痕。
- `tests/smoke_http.py`（Flask test client + 临时库）：**35 通过 / 0 失败**——页面/样例路由、
  JSON 与 multipart 上传、补报/更正/矛盾入库/撤回、400 校验、失败批次不污染旧数据与旧结果、
  账户列表、重置。
- 真实 gunicorn 启动（`DB_PATH=/tmp/pvrecon_live.db`，2 workers，`wsgi:app`）后，
  `tests` 外的 `/tmp/live_flow.py` 对运行中服务跑完整业务流：**16 通过 / 0 失败**；
  并用 `curl -F` 验证了 multipart 上传与 `/`、`/static/app.js`、`/static/style.css`、`/healthz` 均 200。
- 用 jsdom 加载真实 `templates/index.html` + `static/app.js` 并桥接真实后端模拟点击：
  **26 通过 / 0 失败、页面无运行时错误**——一键可解样例（唯一芯片 2024-07、矩阵绿列、
  明细一致）、一键矛盾样例（关键账单卡 2024-12/50、6 个被排除候选、收窄表）、
  行内撤回后 6 候选、文本框无表头账单提交、范围外账单不改变解。
- `docker-compose.yml` 已用 YAML 解析校验（服务/端口/卷/健康检查结构正确）；`node --check static/app.js` 通过。

## 未完成 / 已知限制

1. **未在本沙箱实际执行 `docker compose up --build`**：环境无 `docker`/`docker compose`
   可执行文件且无 root/守护进程；Dockerfile 与 Compose 按标准写法交付，应用本身已用
   gunicorn + 同一 `wsgi:app` 实测。在有 Docker 的环境执行 `docker compose up --build` 即可。
2. 工具面向园区内部可信核对场景，**未加登录鉴权**；账户只是自由填写的隔离标识，不构成权限边界。
3. 候选切换月限定为**上传 CSV 覆盖的月份序列内**（含首月/末月两个边界假设）；
   若真实切换发生在数据区间之外，需要补传覆盖该月的连续抄表。
4. 账单月份若落在抄表区间外，因缺少取电/上网无法模拟，仅展示并提示，不参与候选排除
   （页面“规则说明”中已写明）。
5. 页面为原生 JS 单页，未做前端构建；样式与脚本无第三方前端依赖。
