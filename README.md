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

本地实测（2026-12-05）：`19 passed`；`scripts/self_test.py` 全流程全部通过，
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
  db.py        SQLite schema / 连接 / 事务 / 编号
  domain.py    候选比对、补查与补问建议（纯规则）
  service.py   办理流程、事务边界、回执、统计
  schemas.py   Pydantic 请求模型
  main.py      FastAPI 路由与 /docs
scripts/self_test.py   相似布包全流程自测
tests/                 规则、接口、并发测试
```

## 待补项

- 认证/柜台账号体系未做（当前假定内网柜台使用）。
- 补查的“柜台”角色与操作人仅记录在 `counter_checks.checked_by`，无权限校验。
- `manual_review` 只落状态和事件，未提供人工处理结果回填接口。
- 多进程部署时 SQLite 以 WAL + 立即事务串行化写入；高并发超 5 路时建议评估
  PostgreSQL（本项目按需求固定 SQLite）。
