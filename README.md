# 研学营失物柜 · 布包认领台

FastAPI + SQLite 实现的失物认领办理服务。柜台用**同一组最多 5 项已查实特征**
登记外观相似的布包，认领人按认领单回答，系统据此比对候选、补查、补问、
出核对单并复核交还。

## 规则实现对照

| 需求 | 实现 |
| --- | --- |
| 同组最多 5 项特征 | `feature_group` 表固定 5 项（内衬颜色、外袋颜色、提带特征、五金特征、内含物）；`POST /api/bags` 每包 1–5 项，超出 422 |
| 未查实特征不排除、不算答对 | `app/domain.py::evaluate`：某包未登记该特征时记入 `unverified_features`，该包仍是候选，且不计 `correct_count` |
| 补查缺项（柜台） | `POST /api/claims/{no}/counter-checks`，只允许补查**认领单已有答案**对应、且该候选包未登记的特征；值写入包登记，参与后续比对 |
| 补问（认领人） | 问题只含特征名，不含任何查实值；候选多时选“所有候选均已查实且值不同”的特征，候选唯一但证据不足时选未答且已查实特征 |
| 补问只给问题不带答案 | 问题文本由 `domain.py` 生成，形如 `请补充「提带特征」，以便区分候选布包。`；不含候选值 |
| 只剩一件在柜候选且答对至少两项才出单 | `can_issue = candidate_count == 1 and correct_count >= 2`；`POST .../ticket` 在事务内二次复核 |
| 证据不足且无从补查/补问转人工 | 无补查、补问建议且无待答补问时状态为 `manual_review`；`POST .../manual-review` 仅在确实无路可走时接受（否则 409） |
| 交还按当前在柜物件 + 全部答案复核 | `POST .../handover` 在事务内重新 `evaluate`，必须仍唯一指向核对单原件且答对≥2，否则 409 `handover_recheck_failed` / `handover_bag_mismatch` |
| 退回不记交还、保留答案 | `POST .../return` 只改状态、写事件，不写 `handovers`、不动 `bags`/`answers`；`POST .../resume` 续办 |
| SQLite 保存办理记录 | `data/lostfound.db`（Docker 卷），表：`bags/claims/tickets/counter_checks/questions/handovers/events`，每次变更写 `events` |
| 同一件只交还一次 | `handovers.bag_id UNIQUE` + 事务内检查 + `BEGIN IMMEDIATE` |
| 同单重报返回原回执 | `claims.fingerprint` 唯一索引（收件人+归一化答案），命中即返回首次回执 JSON 并标 `duplicate_report: true` |
| 可启动 Docker Compose | `Dockerfile` + `docker-compose.yml`，持久卷，健康检查 |
| /docs 自测 | OpenAPI/Swagger UI 自动生成；`scripts/self_test.py` 可用相似布包跑完整场景 |

## followups 加速：归一化特征索引预选

`GET /api/claims/{claim_no}/followups` 原来经 `build_claim → domain.evaluate →
collect_bags` 把**所有在柜布包**的 JSON 明细读出并在 Python 里逐项归一化比对；
柜中布包很多、只有少数与答案相符时，绝大部分工作花在注定被排除的包上。

现在的链路（`app/domain.py::select_candidate_bags` / `evaluate_indexed`，
`app/service.py::get_followups`）：

1. **派生索引 `bag_feature_index`**：每个布包每项已查实特征一行
   `(bag_id, feature, value_raw, value_norm)`，主键 `(bag_id, feature)`
   （`WITHOUT ROWID`），另有 `(feature, value_norm, bag_id)` 索引。
   `value_norm` 由**同一个** `domain.normalize_value`（去首尾空白、折叠空白、
   `casefold`）算出，SQL 只做等值/不等值比较，归一化规则与原比对完全一致。
2. **索引先排除**：对认领单每个已答特征生成一条
   `NOT EXISTS (... bfi.bag_id = bags.id AND bfi.feature = ? AND bfi.value_norm <> ?)`
   反查。某包在该特征上有查实值且归一化后不等于答案 → 排除；
   **该包根本没登记这项特征时索引无行，NOT EXISTS 成立，仍是候选**
   （未查实不排除、不算对的规则不变）。查询计划为
   `SEARCH bags USING COVERING INDEX idx_bags_status` +
   `SEARCH bag_feature_index USING PRIMARY KEY`。
3. **只读候选明细**：SQL 只返回通过全部答案反查的候选包，随后把这一小批
   包交给**未改动的** `domain.evaluate(bags=...)` 跑原规则，候选顺序仍按
   `bags.id`，建议顺序（候选序 × 答案键序 / 特征组 position 与区分优先排序）
   与回包字段、格式照旧。
4. **同一份已提交数据**：`get_followups` 在单个 `BEGIN` 读事务内取认领单、
   评估、核对单/交还、待答补问与统计，建议、办理状态（含
   `_compute_status` 的派生状态）和 `stats` 来自同一快照。
5. **跨单即时生效**：索引行在 `POST /api/bags` 登记与
   `POST .../counter-checks` 补查时与 `bags.features` 在**同一事务**写入；
   交还入账把 `bags.status` 改为 `handed_over`，预选的 `status='in_cabinet'`
   过滤即刻生效。查询不做任何缓存，因此不管登记/补查/交还是在哪张认领单上
   办的，下一次 followups 都按最新柜存给建议。
6. **原 SQLite 卷迁移**：`init_db()` 建表后用 `rebuild_bag_feature_index()`
   从既有 `bags.features` JSON 全量重建索引（幂等）。Compose 挂原
   `desk-data` 卷启动时自动完成回填，无需手工迁移。

核对脚本 `scripts/perf_followups.py`（不依赖服务，默认临时库；也可对已启动的
Compose 服务跑 HTTP 场景）：

```bash
python scripts/perf_followups.py                 # 进程内：10 万包，正确性+性能+跨单
python scripts/perf_followups.py --bags 200000   # 20 万包
python scripts/perf_followups.py --db data/lostfound.db   # 直接用指定库
python scripts/perf_followups.py --base-url http://localhost:8000  # 对 Compose 服务
```

脚本覆盖：旧卷直接插 JSON 后启动回填；大批非候选（约 95% 矛盾值）、
缺项包（缺内衬仍候选）、归一化变体（首尾/内部空白、英文大小写）；
新 followups 回包与旧全量切片逐字段 JSON 相等；候选集/建议同序一致；
甲单补查、跨流程登记、丙单交还后丁单查询的联动。

## 运行

```bash
docker compose up --build
# 打开 http://localhost:8000/docs
```

自测（起临时服务 + 临时库，不污染正式数据）：

```bash
pip install -r requirements-dev.txt
python scripts/self_test.py
# 或对已启动的 Compose 服务跑：
python scripts/self_test.py --base-url http://localhost:8000
```

单元/接口/并发测试：

```bash
python -m pytest tests -q
```

followups 索引加速的正确性与性能自测（大批非候选 / 缺项包 / 跨单补查交还）：

```bash
python scripts/perf_followups.py            # 默认 10 万包，约 20 项断言
python scripts/perf_followups.py --base-url http://localhost:8000
```

本地实测（2026-12-05，Python 3.12 + SQLite 3.54，容器同系 Python 3.12-slim）：

- `python -m pytest tests -q`：`26 passed`（原 19 项 + 新增 6 个索引/followups
  测试文件中的 7 个用例，含 2 万包性能用例）。
- `scripts/self_test.py` 全流程：44 项 `PASS`，全部通过。
- `scripts/perf_followups.py`：10 万包（约 19.9 万索引行，其中约 2% 缺内衬、
  约 1% 精确匹配、其余为矛盾值）下，旧 `build_claim` 全量路径中位约
  **1362–1482 ms**，新 `get_followups` 中位约 **76–81 ms**，加速约 **18x**；
  20 万包时旧路径约 **2710 ms**、新路径约 **153 ms**，加速约 **18x**。
  对运行中的 uvicorn（`LOSTFOUND_DB` 指向挂卷式 DB，100,500 在柜包）实测
  `GET /api/claims/LR-0001/followups` 五次约 **77–109 ms**，而同库
  `GET /api/claims/LR-0001`（仍走全量评估）约 **1.47 s**。
- 所有规模下新路径回包与旧全量切片逐字段一致（含建议顺序、状态、stats），
  跨单补查/登记/交还联动断言全部通过。

历史实测（2026-12-05 基线）：`19 passed`；`scripts/self_test.py` 全流程全部通过，
自测统计：甲单额外补查 1 只包、补问 0 项；乙单额外补查 0 只包、补问 1 项；
出单后补录同款 B-006，乙单交还复核被拒（409）。

## 在 /docs 手工自测的推荐顺序

1. `POST /api/bags` 登记一批相似包（示例请求体已内置在 Swagger schema）：
   - `B-001`：内衬酒红、外袋藏青
   - `B-002`：内衬酒红、外袋藏青、提带细肩带
   - `B-003`：内衬米白、外袋藏青、提带宽肩带
2. `POST /api/claims` 报单：`{"claimant":"张同学","answers":{"lining_color":"酒红","exterior_color":"藏青"}}`
   → 返回 `next_action` 提示下一步（补查 / 补问 / 出单 / 人工）。
3. 若提示 `check_counter`：`POST /api/claims/{claim_no}/counter-checks`
   补查建议里的 `bag_code` + `feature`。
4. 若提示 `ask_claimant`：`POST /api/claims/{claim_no}/questions`
   取回问题（不含答案），再 `POST .../questions/{id}/answer` 补答。
5. `POST /api/claims/{claim_no}/ticket` 出核对单，`GET .../ticket` 查看。
6. `POST /api/claims/{claim_no}/handover` 交还；重复调用会被拒绝。
7. 出单后再 `POST /api/bags` 补录一件同款相似包，再调交还 →
   复核发现候选不唯一，返回 409，核对单保留待人工处理。
8. `POST /api/claims/{claim_no}/return` 退回；答案保留，`resume` 可续办。

每次办理的响应都带 `stats`：

```json
{"counter_checks_extra_bags": 1, "counter_checks": 1,
 "questions_asked": 1, "open_questions": 0}
```

其中 `counter_checks_extra_bags` 为本次额外补查了多少只包，
`questions_asked` 为补问了多少项——即需求里要求记录的两个数。

## 状态机

```
open → awaiting_evidence ──补查/补答──→ ready_for_ticket → ticketed → handed_over
   │            │
   │            └─已无任何补查/补问项──→ manual_review
   └─任一步──→ returned ──resume──→ 回到实际状态（答案/证据不变）
```

## 接口一览

| 方法 | 路径 | 作用 |
| --- | --- | --- |
| GET | `/api/features` | 柜台特征组（≤5） |
| POST/GET | `/api/bags` | 登记 / 列出布包 |
| POST/GET | `/api/claims` | 报单（重报去重）/ 列出办理记录 |
| GET | `/api/claims/{no}` | 认领单、候选、下一步、统计 |
| POST | `/api/claims/{no}/answers` | 补录回答（不可覆盖已答） |
| POST | `/api/claims/{no}/counter-checks` | 柜台补查缺项 |
| GET | `/api/claims/{no}/followups` | 可补查 / 可补问建议 |
| POST | `/api/claims/{no}/questions` | 发起补问（只含问题） |
| POST | `/api/claims/{no}/questions/{id}/answer` | 回答补问 |
| POST/GET | `/api/claims/{no}/ticket` | 出单 / 查看核对单 |
| POST | `/api/claims/{no}/handover` | 复核并交还 |
| POST | `/api/claims/{no}/return` · `/resume` | 退回 / 续办 |
| POST | `/api/claims/{no}/manual-review` | 转人工 |

错误统一返回 `{"detail", "code", "next_action"}`，`code` 供柜台程序判断，
`next_action` 给出可执行建议（补查包/补问特征/转人工）。

## 代码结构

```
app/
  db.py        SQLite schema / 连接 / 事务 / 编号 / 索引表与启动回填钩子
  domain.py    候选比对、补查与补问建议（纯规则）；bag_feature_index 维护、
               索引预选 select_candidate_bags / evaluate_indexed
  service.py   办理流程、事务边界、回执、统计；get_followups 快照式索引查询
  schemas.py   Pydantic 请求模型
  main.py      FastAPI 路由与 /docs
scripts/self_test.py        相似布包全流程自测
scripts/perf_followups.py   followups 大批非候选/缺项/跨单联动的正确性与性能自测
tests/                 规则、接口、并发、索引 followups 测试
```

## 待补项

- 认证/柜台账号体系未做（当前假定内网柜台使用）。
- 补查的“柜台”角色与操作人仅记录在 `counter_checks.checked_by`，无权限校验。
- `manual_review` 只落状态和事件，未提供人工处理结果回填接口。
- 多进程部署时 SQLite 以 WAL + 立即事务串行化写入；高并发超 5 路时建议评估
  PostgreSQL（本项目按需求固定 SQLite）。
- `bag_feature_index` 是随 `bags.features` 同事务维护的**派生索引**：应用内
  登记/补查自动同步，容器启动时全量重建以兼容原卷；若绕过应用直接改
  `bags.features`，需重启服务或调用 `domain.rebuild_bag_feature_index(conn)`
  重建。百万级布包的首次回填可改为分批提交（当前 20 万包回填约 4 s）。
- 本构建沙箱无 Docker CLI/守护进程，未能在此实际执行 `docker compose up`；
  已用同一 Python 3.12 依赖、同一 `uvicorn app.main:app` 启动命令与
  `LOSTFOUND_DB=/data` 同款绝对路径库完成 /docs、接口与 10 万/20 万包实测。
  Compose 编排与卷挂载配置未改动，在有 Docker 的环境按 `docker compose up --build`
  即可挂载原 `desk-data` 卷并从 http://localhost:8000/docs 演示。
