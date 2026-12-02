# 物流承运商招标调度服务

货主发布运输需求，承运商参与竞标报价，系统根据报价时效和运力评分自动匹配中标方并生成调度指令，衔接电子运单和签收对账。

运行 `make setup` 安装依赖，`make run` 启动服务。OpenAPI 规范位于 `/openapi.json`，交互式接口文档位于 `/docs`。运行 `make test` 检查服务契约（含 `tests/test_handoff.py` 的交接状态机测试）；运行 `make verify-handoff` 会启动真实服务，按“甲确认接车断线 × 采购员改派乙”的交错次序与下发前后改派闸门做端到端核验并打印两家承运商的动作矩阵。

```sh
curl http://127.0.0.1:8000/api/health
curl -X POST http://127.0.0.1:8000/api/dispatch/jobs -H 'Content-Type: application/json' -d '{"reference":"RADIO-017","message":"发送排期"}'
curl -X POST http://127.0.0.1:8000/api/dispatch/claim -H 'Content-Type: application/json' -d '{"worker":"node-01"}'
curl http://127.0.0.1:8000/api/dispatch/jobs
```

用领取响应中的 `id` 与 `token` 向 `POST /api/dispatch/jobs/{id}/ack` 发送完成回执。租约有效期为 60 秒。重复投递相同编号及内容会返回原记录，编号冲突或租约失效返回 HTTP 409。数据保存在 `backend/runtime/`。`POST /api/intake/{模块}` 按各模块的字段契约登记资料。

## 中标交接 / 改派交接（handoff）

推荐承运商与调度之间以「交接单」为唯一交接凭证，交接单完整记录 **接单 → 交还 → 改派 → 放行 → 发车** 的实际流转。一票运输需求在任意时刻只有一个可真正下发的承运方；已发车运单不能被一次未完成的改派重新归属。

核心不变量：

- 每张交接单有全局唯一编号（`HJ-YYYYMMDD-XXXX`），承运商凭该编号查询被中断的接单响应，重复确认/重试与查询都返回**同一笔原处理结果**（同一接单回执号），不产生第二份接单。
- 采购员只能依据该需求下**另一份已确认有效报价**发起改派；改派单（`交接类型=改派交接`）建立时原子把同一需求下尚未放行的旧交接单置为 `已失效`，旧单已落库的接单事实保留可查，但当前接单资格与旧派车请求无效。
- 调度放行只认状态 `已接单` 的交接单：`POST /api/handoff/release` 核验承运方与接单资格后生成唯一调度单（`DISP-xxxx`）与唯一运单（`WAYB-xxxx`），并把同需求下被接替方的旧调度单/运单作废；重复放行幂等返回原单据。
- `POST /api/handoff/{编号}/depart` 确认发车后，改派返回 `409 waybill_departed`；放行后发车前改派返回 `409 already_released`。

语义接口（请求体同时接受中文字段与英文别名）：

| 接口 | 作用 |
| --- | --- |
| `POST /api/handoff/award`（别名 `/issue`） | 按匹配结果/中标报价向甲下发中标交接单 |
| `POST /api/handoff/reassign`（别名 `/transfer`） | 采购员依据另一份有效报价向乙发起改派交接 |
| `POST /api/handoff/accept`（别名 `/confirm`）、`POST /api/handoff/{编号}/accept` | 承运商确认接车，支持 `接单请求号` 幂等 |
| `POST /api/handoff/{编号}/return`（别名 `/reject`） | 承运商临时拒单/交还 |
| `POST /api/handoff/release`（别名 `/dispatch`）、`POST /api/handoff/{编号}/release` | 调度核验放行并关联唯一运单 |
| `POST /api/handoff/{编号}/depart` | 确认发车（开启已发车保护） |
| `GET /api/handoff/by-no/{编号}`、`GET /api/handoff/query?编号=` | 按各自收到的编号查询原处理结果与当前资格 |
| `GET /api/handoff/shipment/{需求id}/current` | 采购员看板：当前有效交接与应接车承运方 |
| `GET /api/handoff/shipment/{需求id}/matrix` | 交错流转下甲/乙实际可执行动作清单 |

交接模块同时注册为通用资源：`GET/POST /api/handoff`、`GET /api/handoff/{id}`、`POST /api/handoff/{id}/actions`（动作名 `确认接车`、`临时拒单`、`调度放行`、`确认发车`）；服务层入口为 `app.services.handoff.HandoffService`，模块别名 `bid_handoff`、`reassign` 指向同一领域数据。`DispatchService` 的「下发调度」在调度单携带 `交接编号` 时会先调用交接核验，并在运单生成后自动绑定交接单。
