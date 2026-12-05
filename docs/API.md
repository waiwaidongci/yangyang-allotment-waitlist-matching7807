# HTTP 接口

| 方法 | 路径 | 响应 |
| --- | --- | --- |
| GET | /health | 数据库就绪状态与 WAL 模式 |
| GET | /v1/actions | 可执行的业务动作名 |
| POST | /v1/actions/{action} | 执行 JSON 对象并返回 result 及 replayed |
| GET | /v1/audit?limit=25 | 最近已提交动作，limit 可取 1–100 |

POST 请求使用 application/json 和固定 Content-Length，最多 256 KiB。错误返回
`{"error":{"code":"…","message":"…"}}`。400 表示请求格式错误，404 表示路由或动作
不存在，409 表示状态冲突，422 表示业务参数非法，503 表示暂时不可用。

只有明确声明可重放的动作才使用 Idempotency-Key。业务读取始终重新读取状态或权限。
审计接口只返回动作、时间和输入摘要。

## 换地动作

| 动作 | 说明 |
| --- | --- |
| `swap-consent` | 登记已领地住户愿意换入的去处；不带 `targets` 时读取已登记的同意 |
| `swap-plan` | 预览本次交割会选中哪些两户或三户换地圈，不过户 |
| `swap-settle` | 按结算编号执行整圈交割并签发新凭据；同一编号重试返回已存结果 |
| `swap-credential` | 按交割签发的新凭据回查持有户和地块 |
| `swap-settlements` | 列出某园区的已交割结算 |

`swap-settle` 列入可重放动作；即使不带 Idempotency-Key，同一 `settlement` 编号也会
返回已存结果，不会重复过户。`swap-consent` 默认向已有同意追加去处，`"replace": true`
则先清空；登记时可附 `invitation`/`credential` 核对原领地凭据。
