# approval：060 已发送同意建单主路（Trace #221）

单线程：只读同步「已发送」「收件箱」头部索引 → 按档位挑回复 → 关键词判同意（附录 A1）→
按 In-Reply-To 找收件箱原申请 → 解析 → `plan` → 演练 / 测试 / 正式。外部写入只经 `ports.py` 的端口。

## 档位（私有文件，`config.approval_config`）

| 键 | 说明 |
| --- | --- |
| `QIANSHU_APPROVAL_MODE` | `off`（默认）/ `dryrun` / `test` / `live`；非 off 时任一 `MAIL_TRIAL_*_ENABLED` 为开即拒绝启动 |
| `QIANSHU_APPROVAL_OWNER_ADDRESS` | 产品负责人发件地址（大小写不敏感比较） |
| `QIANSHU_APPROVAL_TARGETS` | 逗号分隔的「已发送」回复 Message-ID；test 必填；dryrun 填了就只跑这几封 |
| `QIANSHU_APPROVAL_LIVE_SINCE` | 正式档水位（带时区 ISO 时刻），只处理 Date 晚于它的回复；live 必填 |
| `QIANSHU_APPROVAL_DAILY_PARSE_LIMIT` | test/live 每 UTC 日解析上限，默认 30 |
| `QIANSHU_APPROVAL_STATE_PATH` | 台账 sqlite 路径（必填） |
| `QIANSHU_APPROVAL_REPLAY_DAYS` | 演练回放窗口天数，默认 365 |
| `QIANSHU_APPROVAL_REPLAY_LIMIT` | 演练一次性回放解析上限，默认 100（不计入每日上限） |
| `QIANSHU_APPROVAL_DRILL_DIR` | 演练产出目录（dryrun 必填），部署指向 `.private/history-pairs/drill/` |

## 守望者命令（只动本地台账）

`python -m qianshu.approval status|clear-stop|reset-test|reset-replay --state PATH [--note 依据]`；
清除 / 重置都记录 UTC 时刻与说明。

## 演练产出 schema（`qianshu.drill.v1`，060 是唯一写入者）

文件名 `<指纹>` = 申请 Message-ID 的 sha256 十六进制前 16 位。文件权限 0600。

### `<指纹>.json`

| 字段 | 类型 | 说明 |
| --- | --- | --- |
| `schema` | str | 固定 `qianshu.drill.v1` |
| `application_fp` | str | 申请 Message-ID 的 sha256（64 位十六进制） |
| `reply_fp` | str | 同意回复 Message-ID 的 sha256 |
| `reply_sent_at` | str \| null | 回复 Date 头的 UTC ISO 时刻 |
| `today` | str \| null | 本封判定基准日（G622：同意回复发送时刻的 UTC 日期），R1～R8 均以它为准 |
| `country` | str \| null | plan 给出的国家，缺省取解析结果 |
| `status` | str | `parsed` / `parse_failed` / `plan_failed` / `no_body` / `no_reply_time` |
| `failure` | str \| null | 非 parsed 时的原因文字 |
| `items` | list | 每条草稿一项，见下 |

`items[]`：

| 字段 | 类型 | 说明 |
| --- | --- | --- |
| `key` | str | 批内序号（plan 给出） |
| `name` | str | 拟写入的政策名 |
| `country` | str \| null | 本条国家 |
| `company` | str \| null | 本条公司 |
| `policy_type` / `benefit_type` | str \| null | 政策类型、优惠类型 |
| `buildable` | bool | 除「平台已有同名」外的建单条件是否全部满足 |
| `duplicate` | bool | 平台已有同名记录（回放中即人工配置的对照记录，不算拦截） |
| `reason_code` / `reason` | str \| null | 不建原因码与原因文字（buildable=false 时） |
| `category` | str \| null | 不建原因归类：`needs_applicant`（需申请人补充，如「公司不确定：需申请人补充」）/ `needs_configurer`（需配置人先建，如「缺标签：需配置人先建」）/ `other`；可建时为 null |
| `missing` | list[str] | 缺的前置 |
| `tags` | list | 每个标签 `{name, created_at, status}`：`created_at` 为标签行创建时间（UTC ISO，查不到为 null）；`status` 为 `available`（早于同意回复时间，同意时刻可查到）/ `missing`（当时缺标签）/ `unknown`（回复时间未知） |
| `values` | object | 拟写入值（字段名 → 值） |
| `name_check` | object \| null | G624：`{robot, configurator, match}`，机器人政策名 / 对照记录（配置人最终名）/ 按 `name_key`（NFKC、空白折叠）归一后是否一致；对照不到为 null |
| `comparison` | object \| null | 每条都尝试对照（同名命中或其他方式可对照到）；对照不到且非 duplicate 时为 null；`{status, record_id, fields[], reason?}`；`status` 为 `compared` / `not_found` / `failed` / `unknown`；`fields[]` 为 `{field, status, planned, existing}`，`status` 为 `same`（相同）/ `different`（不同）/ `missing`（对照记录缺该字段） |

### `<指纹>.md`

给人读，由 `Engine(markdown=...)` 注入的格式化函数（S-1-3）从上面的 json 对象生成；未注入时用 `drill.default_markdown` 占位。

### `summary.json`（`qianshu.drill-summary.v1`，每轮覆盖写；回放结束时同内容作为「演练汇总」事件发群一次）

| 字段 | 说明 |
| --- | --- |
| `generated_at` | UTC ISO 时刻 |
| `source` | `window`（回放窗口）/ `targets`（登记目标） |
| `window_days` / `replay_limit` | 本轮参数 |
| `replies` | 回复计数，按逻辑回复（同一 Message-ID 的多份副本算一封）：`logical`（逻辑回复数）、`extra_copies`（多出的副本份数，另列）、`approved`、`unmatched`（判为同意但对不上原申请）、`not_approved`、`not_owner`、`missing_target` |
| `applications` | `parsed`（完成）、`failed`（按 status 计数）、`interrupted`（已占用但中途中断，不重跑） |
| `limit_reached` / `remaining` | 是否达到回放上限、剩余未跑封数；达到时另有 `note`：「已达回放上限，余 N 封未跑」 |
| `by_country` / `by_combo` / `by_company` | 键为国家（缺省「国家不明」）/「政策类型 × 优惠类型」/ 公司（缺省「公司不明」）；值为 `{items, buildable, blocked, rate, compared, compared_with_diff, names_compared, names_matched, name_match_rate, reasons{原因码: 计数}, categories{needs_applicant, needs_configurer, other}, tags_total, tags_available, tags_unknown, tag_rate}`；`rate` = buildable / items，对照（duplicate）条目不计入 blocked；`tag_rate` = tags_available / (tags_total − tags_unknown)，即「同意时刻标签可查率」；`name_match_rate` = names_matched / names_compared（G624，按公司看 `by_company`） |

## 台账（sqlite，approval 独占）

头部索引、回复已处理、申请占用（`(档位, 申请 Message-ID)` 至多一次）、建单记录（create 前登记 `sent`）、
停写位（含清除时刻与说明）、每日解析计数、一次性提示、读失败起点、测试额度重置、演练回放进度。

## 判定与日期基准

- 新写部分：`mail.message.authored_reply`；另认 2026-08 起客户端的「---- 回复的原邮件 ----」分隔线（其后整段为原文，
  不带 `>` 前缀）。有纯文本段时只按纯文本段判定。
- 申请正文出站前（解析、存档、汇报）先经 `redact.redact_quoted_headers` 遮盖转发信内的原邮件头地址类字段与全部邮箱地址。
- 「今天」（G622）：演练档 = 同意回复发送时刻的 UTC 日期；测试档 = 真实当天，plan 用 `ports.shift_to_today`
  把起止日期整体平移到今天起算后照常判 R1～R8，`Built` 事件带 `shift_days`、`original_start`、`original_end`；
  正式档 = 真实当天，不平移（带平移信息的条目不建）。
- 「已发送」同一 Message-ID 多份副本只处理一次。
- 测试批与正式批同一条路（G610）：先建存档（测试批标【测试】），任务审批链接填本批存档链接；存档失败或结果未知整批不建，链接为空不调 create。
