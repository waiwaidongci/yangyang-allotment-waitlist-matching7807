# 社区菜园换地预排与交割演示

在空数据库中运行 `python3 -m service --db state/swap.sqlite3 demo --scenario fixtures/swap.json`。
三步住户登记后各自领到一块 20 m² 的长方形地块，按编号顺序为 A→S3、B→S2、C→S1。

| 步骤 | 动作 | 预期响应字段 |
| --- | --- | --- |
| 1–4 | `publish-policy`、三块 `publish-plot` | version、generation |
| 5 | `enroll` | accepted |
| 6 | `match-round` | offered_applicants, offered_plots |
| 7–9 | `respond` | state, plot |
| 10–12 | `swap-consent` | targets, valid_targets |
| 13 | `swap-plan` | households, cycle_count, swapped_applicants |
| 14 | `swap-settle` | swapped, unchanged, households |
| 15 | `swap-settle`（同一编号重试） | swapped 与首次一致，不重复过户 |
| 16 | `swap-settle`（只带编号） | stored, households |
| 17 | `swap-credential` | settlement, applicant, plot, prior_plot |
| 18 | `swap-settlements` | settlements |
| 19 | `withdraw` | state, 使用交割后的新凭据 |

第 10–12 步中 A 同意 B 的地块、B 同意 A 的地块、C 也同意 A 的地块。第 13 步的
换地圈只覆盖 A 与 B（两户，最优覆盖）；C 没有反向同意，交割后原地不动。第 19 步
用旧邀约编号退地会被拒绝，改用交割时签发的新凭据才能退地。
