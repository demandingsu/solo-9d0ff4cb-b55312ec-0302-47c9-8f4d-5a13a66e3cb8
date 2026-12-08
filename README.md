# 夜校调课到课指引服务

夜校换教室或改上课日时，前台按**新课表**给学员发到课指引。本服务用 FastAPI 接收
课表和指引表，SQLite 只保存当前**生效的一套**；整表核对通过才一起生效，不通过则
指出一场有问题的课及命中的指引编号，库内原版保持不变。

## 业务规则

- 课表按**校区 + 课程**填写：起止日期（含首尾）、每周上课日（1=周一 … 7=周日）、停课日。
- 指引写明：适用校区、课程、日期段（**含首尾**）和到课说明；可带编号 `no`，
  不带时按提交顺序自动生成 `G1、G2 …`。
- 系统把课表展开为一场场**实际开课**（落在每周上课日、不在停课日、在起止段内）。
- 每场实际开课必须**恰好命中一条**指引（同校区、同课程、日期落在指引日期段内）：
  - 一条都没命中 → `guidance_missed`，指出该场课，命中编号列表为空；
  - 命中多条 → `guidance_ambiguous`，指出该场课及全部命中的指引编号；
  - 同一天被多条课表条目重复排课 → `duplicate_session`，同样拒绝生效。
- 核对未通过时**不写库**，课表和指引都沿用原版；核对通过后在**一个 SQLite 事务**里
  整组替换生效数据（任一步失败自动回滚）。
- 前台按校区、课程、日期取指引：该日期没有实际开课（非上课日 / 停课日 / 超出日期段 /
  校区课程不存在）一律返回 `404 no_class`，不给单。

## 目录结构

```
app/
  models.py     # Pydantic 请求/响应模型
  services.py   # 领域逻辑：结构校验、场次展开、指引匹配、整表核对
  database.py   # SQLite 存储：事务化整组替换、前台查询
  main.py       # FastAPI 路由与启动
tests/          # pytest 套件 + 端到端 HTTP 脚本
Dockerfile
docker-compose.yml
requirements.txt
```

## 用 Docker Compose 启动

```bash
docker compose up --build
# 打开交互文档演示：
#   http://localhost:8000/docs
#   http://localhost:8000/redoc
```

SQLite 库文件位于容器内 `/data/app.db`，通过命名卷 `guidance-data` 持久化，
容器重建不丢数据。可用环境变量 `APP_DB_PATH` 覆盖库路径。

## 本地直接运行（不用 Docker）

```bash
pip install -r requirements.txt
APP_DB_PATH=./data/app.db uvicorn app.main:app --reload --port 8000
```

## API 一览

| 方法 | 路径 | 说明 |
| --- | --- | --- |
| POST | `/api/publish` | 提交整套课表+指引，核对通过才生效；失败返回 422 和问题场次。加 `?format=ndjson` 逐场流式下发清单 |
| POST | `/api/validate` | 只预演核对、返回展开的场次，不写库 |
| GET | `/api/guidance?campus=&course=&date=` | 前台取指引；没开课返回 404 |
| GET | `/health` | 健康检查与当前生效版本号 |

### 示例：发布一套课表与指引

```bash
curl -X POST http://localhost:8000/api/publish \
  -H 'Content-Type: application/json' \
  -d '{
    "schedules": [{
      "campus": "朝阳校区",
      "course": "成人英语",
      "start_date": "2026-12-07",
      "end_date": "2026-12-13",
      "weekdays": [1, 3, 6],
      "suspended_dates": ["2026-12-09"]
    }],
    "guidance": [{
      "campus": "朝阳校区",
      "course": "成人英语",
      "start_date": "2026-12-07",
      "end_date": "2026-12-13",
      "instruction": "调课后到 3 号教学楼 302，提前 10 分钟签到。"
    }]
  }'
```

实际开课为 2026-12-07（周一）与 2026-12-12（周六）两场；12-09 周三停课、
12-08 周二非上课日。

### 逐场清单：`?format=ndjson`

给各校区发逐场清单时，在同一个接口加 `?format=ndjson`。核对与写入规则与默认
JSON 完全一致，只是生效后以 NDJSON（`application/x-ndjson`，每行一条 JSON）
**逐场流式**返回，而不是一次性返回整包：

```bash
curl -N -X POST 'http://localhost:8000/api/publish?format=ndjson' \
  -H 'Content-Type: application/json' -d '{ ...同默认 JSON 的请求体... }'
```

每行形如：

```json
{"seq":1,"total":2,"campus":"朝阳校区","course":"成人英语","date":"2026-12-07","guidance_no":"G1","instruction":"调课后到 3 号教学楼 302，提前 10 分钟签到。"}
{"seq":2,"total":2,"campus":"朝阳校区","course":"成人英语","date":"2026-12-12","guidance_no":"G1","instruction":"调课后到 3 号教学楼 302，提前 10 分钟签到。"}
```

行为与边界：

- **先生效、后发清单**：仍按原规则核对课表和指引，整套在一个 SQLite 事务里
  生效之后才开始流式下发；核对失败（422）或写入失败（500，事务回滚）都在
  发流之前返回普通 JSON 错误，前台继续使用最近一次成功发布的课表和指引。
- **场次总数与顺序和默认 JSON 一致**：`total` 等于默认响应的 `total_sessions`，
  各行按 `(校区, 课程, 日期)` 升序、`seq` 从 1 递增，顺序与默认 `sessions` 相同。
- **内存只随输入表规模增长**：核对与清单生成都用堆归并逐场产出
  （堆大小等于课表条目数），不在内存里累积展开后的整张场次清单，因此一条跨年
  长课表展开出上万场也不会按场次数线性占用内存。
- **发送期间的并发发布互不串单**：本流发送的是这次提交在请求内存里的快照，
  发送期间即使别人发布了新课表（生效库切换），剩余场次仍按本次提交内容下发。
- **客户端断开不影响已生效发布**：写入在开流前已提交，客户端中途断开只会停止
  发送剩余场次，发布照常有效（响应头 `X-Active-Version`、`X-Total-Sessions`
  分别给出本次生效版本与场次总数）。
- 不带参数或 `?format=json` 时，响应与以往完全一致；非法 `format` 返回 422。

### 前台取单 / 没开课不给单

```bash
curl 'http://localhost:8000/api/guidance?campus=朝阳校区&course=成人英语&date=2026-12-07'
# 200：返回 guidance_no 与 instruction

curl 'http://localhost:8000/api/guidance?campus=朝阳校区&course=成人英语&date=2026-12-09'
# 404：{"detail": {"code": "no_class", "message": "..."}}
```

### 核对失败响应（422，原版保留）

```json
{
  "detail": {
    "code": "guidance_ambiguous",
    "message": "朝阳校区 校区 成人英语 2026-12-07 的课同时命中 2 条指引：A1, A2",
    "problem": {
      "campus": "朝阳校区",
      "course": "成人英语",
      "date": "2026-12-07",
      "conflict": "guidance_ambiguous",
      "matched_guidance_no": ["A1", "A2"],
      "message": "..."
    }
  }
}
```

## 自测

```bash
pip install pytest httpx
python -m pytest tests/ -q          # 单元/接口用例：默认 JSON 全流程 + NDJSON
                                    # 流式契约/核对失败/写入回滚/并发快照/内存/断连等
python tests/e2e_http.py            # 对运行中的服务做默认 JSON 端到端验证
python tests/e2e_ndjson.py          # 对运行中的服务做 NDJSON 端到端验证（含真实断连）
```

## 设计说明与边界

- 每次发布都是**整组替换**：库里只保留最新一套生效数据，历史版本不保留
  （仅以 `meta.active_version` 记录版本号，成功发布一次 +1）。
- 错误分两层：请求结构/取值问题（空表、星期越界、日期倒置、编号重复等）返回
  `422 + 业务 code`；业务核对失败同样为 `422`，并带完整问题场次；没开课/无生效数据
  返回 `404`。
- 指引允许比实际开课范围大（一条指引覆盖整个日期段、段内多场课都命中它），
  但同一场课不允许有两条指引的日期段同时覆盖。
- NDJSON 流式路径与默认 JSON 共用同一套核对规则，仅在“是否物化场次清单”上
  不同：流式核对（`check_sessions_streaming`）用堆归并逐场扫描，额外内存只随
  课表条目数（输入表规模）增长；默认 JSON 仍物化 `sessions` 以便整包返回。
- 当前未做鉴权，假定部署在内网/由前台可信调用；如需公网暴露应在网关层加认证。
