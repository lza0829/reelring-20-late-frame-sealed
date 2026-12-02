# 环录匣 · reelring-20-late-frame-sealed

对着「已封口、索引已提交」的序号又送来一帧迟到帧时，本单只实现**一种**处理并全链路一致：

> **拆开重开（REOPEN）**：这一帧计入该段，帧数 +1（种子现场 4 → 5），
> 片段状态 `已封口 → 写入中`、索引 `已提交 → 未提交`、`sealed_at` 清空，
> 环面该槽撤下「封」记、改画洋红虚线「写入中」；同一笔事务写一条 `late_events` 迟到账本。
> 之后不带序号按门槛继续送帧，同一序号写满（`frames >= frames_per_seg`）时
> 走原有封口逻辑**重新封口并提交索引**（本例下一帧即 5 → 6 封口），全程不新开段。

另一种候选「拒绝」（帧数/索引都不动、帧不进下一段）在 `scripts/late_ledger.py` 中
作为**对照参考模型**存在，用于证明同一帧两种政策的可观测结果严格相反；
真实服务对非法序号（册上不存在 / 已覆盖 / 空洞 / 机位不存在）仍然拒绝且绝不新开段。

## 工单硬性要求与落点

| 要求 | 实现 |
| --- | --- |
| 标明属于哪段、核对可指定序号 | `POST /api/采集/送帧` 体 `{camera_id, seq}`；前端采集页「标明序号」输入框，片段册每行「带序号送帧」跳转 `/ingest?camera=&seq=`；`GET /api/片段` 按机位+序号可核对 |
| 只听一种、两种结果互斥 | 唯一裁决入口 `ring.push_addressed_frame`（`backend/app/services/ring.py`），REOPEN 单路径；账本内置 REJECT 对照模型做相反性对拍 |
| 虚号两边都拒绝、不新开段、行数不变 | 序号在该机位册上不存在 → `404`；账本 `phantom` 组断言 segments/index_lines 行数不变 |
| 已覆盖序号再送也拒绝 | 状态 `已覆盖` 或索引 `作废` → `409`，状态/帧数不动、不写账本 |
| 后挡迟到帧不改前挡 | 序号按机位命名空间解析；后挡(camera_id=2)送前挡 seq=1 对后挡是虚号 → `404`；前挡行原样保全 |
| 半截失败原子回退 | 帧 UPDATE 后、索引 UPDATE 前设故障钩子 `ring.late_fault_hook("after_frames_update")` 抛错；`db()` 事务整体回滚，帧数/状态/sealed_at/索引/late_events 全部回到送出前 |
| 平路回归 | 不带 seq 连送 4 帧 → 新段 seq3 恰为 4 帧 `已封口/已提交`；拆开后的 seq1 继续送帧 → 同段重新封口提交 |
| compose 起停后还在 | SQLite 文件卷 `./data:/data`（`REELRING_DB=/data/reelring.db`）；账本 restart 组用同一库文件重开连接 + 幂等 seed 验证 |
| 浏览路径对得上 | 片段册 → 采集带序号 → 结果标签/迟到裁决 → 环面槽位/封记 → 索引行 → 迟到账本表，全部读同一 SQLite；账本 views 组直接调用四个只读端点函数交叉对拍 |
| 迟到账本可复跑、含变异抓错 | `scripts/late_ledger.py`：18 项进程内断言（含参考模型逐步对拍、两政策相反性、**未修基线多开 seq3 段时对拍必须报警的变异牙齿**、四必查 + 覆盖/重封/持久化/视图）与 10 项 HTTP 黑盒断言；报告写 `scripts/ledger_runs/latest-{inprocess,http}.json` |
| 不改播放进度、不拆其他段 | 只对显式指定的已封口序号做一次重开；不触碰播放/进度，不按帧数变小扫描其他段；`alloc_slot` 覆盖逻辑保持原样 |

## 复跑方式

```bash
# 1) 迟到账本（进程内，自动使用 /tmp 临时库，零污染；约 2 秒）
python3 scripts/late_ledger.py            # 18/18 PASS，退出码 0

# 2) pytest 回归（11 项，含 FastAPI TestClient 路由层）
python3 -m pytest backend/tests -q

# 3) 前端构建
cd frontend && npm install --cache /tmp/npm-cache-rr   # 如尚未安装
npm run build

# 4) 起真实服务后跑 HTTP 黑盒走查（默认 http://127.0.0.1:12600）
REELRING_DB=/tmp/rr-http.db PYTHONPATH=backend \
  python3 -m uvicorn app.main:app --app-dir backend --host 127.0.0.1 --port 12600
python3 scripts/late_ledger.py --mode http --base-url http://127.0.0.1:12600

# 5) 完整 compose 走查（宿主环境）
docker compose up --build
#   web  http://localhost:7600   （片段册 → 带序号送帧）
#   api  http://localhost:12600/api/健康
# 走查完 docker compose down 再 up 一轮，确认 data/reelring.db 中帧数与索引仍在。
```

> 本地验证使用的解释器为含 fastapi/uvicorn/httpx/pytest 的独立 venv；
> 容器内（compose）由 `backend/Dockerfile` 按 `requirements.txt` 安装，无需上述 venv。

## 改动文件

**后端**
- `backend/app/services/ring.py`：新增 `LATE_POLICY`、故障钩子、`find_segment_by_seq`、
  `record_late_event`、核心裁决 `push_addressed_frame`、`list_late_events`；`push_frame`/
  `alloc_slot` 等平路与覆盖逻辑未改。
- `backend/app/db.py`：schema 增加 `late_events` 表（`CREATE TABLE IF NOT EXISTS`，老库启动自动补）。
- `backend/app/routers/ingest.py`：`PushIn` 增加可选 `seq`；有 seq 走迟到裁决，无 seq 走平路。
- `backend/app/routers/ring.py`：新增 `GET /api/迟到账本`。
- `backend/tests/test_late_frame.py`：11 项 pytest（主路径/环面/虚号/后挡/覆盖/回退/
  平路封口/重封/持久化/HTTP 路由）。
- `backend/.dockerignore`：排除缓存与本地库文件。

**前端**
- `frontend/src/pages/Ingest.jsx`：承接 `?camera=&seq=` 跳转；序号输入（留空＝平路）；
  本单唯一规则文案；结果状态标签与「拆开重开」裁决；迟到账本留痕表。
- `frontend/src/pages/Segments.jsx`：每行「带序号送帧」跳转采集页并带机位/序号。
- `frontend/src/pages/RingFace.jsx`：拆开后槽位改 `chip-写入中` 洋红虚线且不渲染「封」记；
  已封口+已提交才显示 `封` 戳。
- `frontend/src/styles.css`：规则提示、序号输入、裁决标签、槽位状态与封戳样式（仅追加）。
- `frontend/.dockerignore`：排除 `node_modules/dist`，避免本机依赖污染 alpine 构建层。

**脚本/其他**
- `scripts/late_ledger.py`：可复跑迟到账本（inprocess + http 双模式）。
- `scripts/ledger_runs/latest-inprocess.json`、`latest-http.json`：最近一次复跑结果。
- `.gitignore`：忽略 node_modules/dist/venv/数据目录/数据库/缓存。

## 已执行的验证（本环境）

- `scripts/late_ledger.py`（inprocess）：**18/18 通过**，含变异牙齿（故意忽略 seq 的
  修前基线会多开 seq3 段，对拍如预期报警）。
- `pytest backend/tests`：**11 passed**。
- `npm run build`（Vite 5）：构建成功，43 模块，无编译错误。
- 真实 uvicorn + 临时 SQLite 上 `late_ledger.py --mode http`：**10/10 通过**；
  服务端访问日志独立印证后挡 POST 为 404、已覆盖 POST 为 409。
- `python -m compileall backend/app scripts/late_ledger.py`：通过。
- 本容器内无 docker 二进制，未实际执行 `docker compose build/up`；compose、两个 Dockerfile、
  nginx 反代配置已逐行核对，且新增 `.dockerignore` 防止工作区依赖串入镜像。
