# 样书补印 API

印厂用手头的单面印张和少量空白纸配齐一册样书。本服务提供开批、领纸、补印指令管理，
以及机长按最少换版领取/确认补印趟单。指令与趟单存 SQLite，可按批查询。

## 启动

```bash
docker compose up --build
```

服务起在 `http://localhost:8000`，在 **`http://localhost:8000/docs`**（Swagger UI）里即可
开批、领纸、领趟、确认。SQLite 数据落在名为 `reprint-data` 的卷里（容器内
`/data/reprint.db`，可用环境变量 `REPRINT_DB` 改路径）。

本地开发（不用 Docker）：

```bash
pip install -r requirements-dev.txt
uvicorn app.main:app --reload
pytest                 # 跑测试
```

## 接口

| 方法 | 路径 | 说明 |
| --- | --- | --- |
| POST | `/batches` | 开批：至多 24 帖（正、反面版号）+ 至多 48 张纸（纸号、已印版号；空白纸留空）。全册配得齐才开批，否则 409 且不落库 |
| GET | `/batches/{batch_id}` | 批次详情：每帖领了哪张纸、每张纸发给了哪帖、是否已配齐 |
| POST | `/batches/{batch_id}/claims` | 领纸：报帖号、纸号，发补印指令（纸号、待印面、版号） |
| GET | `/batches/{batch_id}/instructions` | 按批查询全部补印指令 |
| POST | `/batches/{batch_id}/runs` | **领趟**：报请求号、机上当前版号，按最少换版签发下一趟补印单 |
| POST | `/runs/{run_id}/confirm` | 凭单号确认印完（重复确认只记一次） |
| GET | `/runs/{run_id}` | 按单号查询趟单 |
| GET | `/batches/{batch_id}/runs` | 按批查询全部趟单 |

### 开批示例

```json
POST /batches
{
  "signatures": [
    {"signature_no": "S01", "front_plate": "A-01", "back_plate": "A-02"},
    {"signature_no": "S02", "front_plate": "B-01", "back_plate": "B-02"}
  ],
  "sheets": [
    {"sheet_no": "P001", "printed_plate": "A-01"},
    {"sheet_no": "P002", "printed_plate": ""}
  ]
}
```

### 领纸规则

- 已印版号对上哪一面就补印另一面（上例 `P001` 已印 `A-01`，发给 `S01` 即补印反面 `A-02`）；空白纸两面都印。
- 纸张合用，**且**领走后余纸仍能给未领的书帖各配一张，才发指令，否则 409。
- 同批并发领纸：**一帖只发一张，一张纸只发给一帖**；同帖同纸重试返回原指令（`replayed: true`）；领纸失败不占纸。

## 机上补印趟单

机长在 `/docs` 按批报**机上当前版号**和**请求号**，领取下一趟补印单。

### 排班规则

- 只安排**已领纸**上还没确认印完的面；没有待印面时返回 409，不落单。
- 待印面涉及的不同版号（含暂时被挡住的反面）**至多 6 个**，超过返回 409。
- **一趟只用一块版**：选中某块版后，本趟把当前可安排的、用这块版的面全部印完。
- 原为空白的纸（领纸时正、反两面都待印）必须等**正面确认印完**后，反面才可安排；单面补印的纸不受此限。
- **连续两趟用同一块版不算换版**；首趟若与机上当前版号相同也不产生换版。
- 从机上当前版号算起，按印完所有待印面所需**换版次数最少**的方案发第一趟，返回单号、纸号/待印面、版号和**预计总换版次数**。
- **每批最多一趟待确认**：上一趟未确认前再领返回 409。
- 同一请求号重领**取回原单**（`replayed: true`），无论原单待确认还是已确认，都不重新计算、不重复落库。
- 凭单号确认印完；**重复确认只记一次**（`already_confirmed: true`，确认时间不被覆盖）。
- 算单照常领纸：排班在写锁内按最新状态计算，签发前若有新的领纸或完工记录，会按新状态重算。
- 签发失败一律回滚，不留新单；趟单已落盘，**服务重启后仍可确认**已经签发的单。

### 领趟 / 确认示例

```json
POST /batches/1/runs
{ "request_no": "REQ-001", "current_plate": "A-01" }

201
{
  "run_id": 1,
  "batch_id": 1,
  "request_no": "REQ-001",
  "sheet_no": "P002",
  "faces": [
    {"sheet_no": "P002", "signature_no": "S02", "side": "正面", "plate": "B-01"}
  ],
  "plate": "B-01",
  "press_plate": "A-01",
  "total_plate_changes": 2,
  "status": "pending",
  "replayed": false,
  "created_at": "2026-11-26 10:00:00",
  "confirmed_at": null
}
```

```json
POST /runs/1/confirm
{ "run_id": 1, "batch_id": 1, "request_no": "REQ-001",
  "status": "confirmed", "already_confirmed": false,
  "confirmed_at": "2026-11-26 10:05:00" }
```

一趟含多张纸时 `sheet_no` 为 `null`，完整清单见 `faces`。

## 实现要点

- **可配性检查**：书帖—纸张构成二分图（合用即有边），用增广路法求最大匹配；开批时要求匹配覆盖全部书帖，领纸时要求扣除本帖本纸后剩余书帖仍可全覆盖。
- **最少换版排班**（`app/scheduling.py`）：在“剩余待印面 + 当前机上版号”状态空间上做记忆化 DFS。每步选一块当前有可安排面的版号、印掉它全部可安排面，代价按是否与上一趟同版取 0/1；空白纸反面在其正面那趟跑完后解锁。同代价按版号字典序确定，结果确定可重放。
- **并发控制**：每请求一个 SQLite 连接，领纸、领趟、确认都在 `BEGIN IMMEDIATE` 事务内完成“查重 → 判定 → 落库”，写锁把同批并发请求串行化；`instructions` 上两条唯一约束兜底一帖一纸，`print_runs` 上 `UNIQUE(batch_id, request_no)` 与针对 `pending` 行的部分唯一索引兜底同请求号幂等与每批一趟待确认。失败一律回滚。
- **幂等**：同帖同纸的重复领纸、同请求号的重复领趟、同单号的重复确认都不会产生重复数据。

## 目录

```
app/
  main.py        # FastAPI 路由、领纸/领趟/确认事务
  core.py        # 合用判定 + 二分图匹配
  scheduling.py  # 待印面模型 + 最少换版排班（记忆化 DFS）
  db.py          # SQLite 连接与建表
  schemas.py     # 请求/响应模型（24 帖 / 48 纸 / 6 版上限在此校验）
tests/
  test_api.py    # 开批、领纸、并发
  test_runs.py   # 趟单：最少换版、同版分趟、算单期间领纸、幂等、重启
Dockerfile / docker-compose.yml
```
