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
| `QIANSHU_APPROVAL_DRILL_PREFACE` | 可选；有值时原文放在演练汇总（群消息与 `summary.json` 的 `preface`）第一行，不 @。用于部署时说明上一条汇总作废等，代码里不写死 |

## 装配与启动（S-1-4）

`python -m qianshu --approval <档位私有文件> --env-file <业务私有配置> --mingdao-config <明道云私有配置>
[--trial-switches <050 开关文件>] [--companies-file ...]`：单独的常驻进程，单线程每 300 秒跑一轮 `Engine.run_once`。
`--handoff-only` 不再装配 050 试运行路径（传了 `--trial-switches` 只提示后忽略），代码删除留到 W5。

启动前拒绝：档位不为 off 且任一 `MAIL_TRIAL_*_ENABLED` 为开；测试 / 正式档 `FEISHU_ARCHIVE_LINK_SHARE_ENTITY` 不等于
`anyone_readable`（D14、产品文档 6.7；G648 撤回 G635 条件 1，演练档只提示）；测试 / 正式档业务私有配置缺 `FEISHU_CONFIGURATOR_OPEN_ID`。

适配层（`adapters.py`）：`ExportParser` 把整封解析结果打包成 Flow 的 export；`MingdaoAdapter` 把 Flow 结果映射成
`PlanItem`（演练档同名命中只作对照；测试档由 Flow 在 order_fields 之后、任何依赖生效日的现查之前整体平移到今天，
资费、标签 R8、同标签查重都按平移后日期；R8 标签结束日期只由明道云侧判定（0.6.3 F1）：060 装配处给解析管线打开
`tag_end_checked_downstream`，解析侧不再产出「标签最晚结束日期尚未确认」占位（050 试运行、离线评估等其他入口不变）；
带用户标签的条目用 Flow 现查到的标签结束日期核对，拿不到即不建「R8 标签结束日期查不到」，早于政策结束日期即不建
「R8 标签结束日期早于政策结束」），`create` 先绑定存档链接，
重启后凭台账 `values` 与 `approval_url` 还原拟写入值回读，还原不了返回 Failed；`ArchiveAdapter` → `feishu.archive.publish`；
`ReportAdapter` → `feishu.report.Reporter`，演练汇总的不建原因按 `block_category` 归到 `report.BLOCK_REASONS`。
@ 配置负责人按产品文档 6.5：正式档建单结果（建成、未建）、同意回复无法处理（整封不建、未判为同意）、存档失败或结果未知、
建单结果未知、写错停写都 @；演练汇总、测试档逐条不建与测试单建成结果（写「测试单请人工删除」，G699）、运行提示不 @。建成与测试单汇报带 Flow 给出的「自动调整」
（如「互斥组按默认填是」），条目落台账时一并保存，重启回读后照列。
出口比对登记值（`service.sensitive_values`）含飞书 / 明道云凭据、官方接口令牌与应用 ID、网页会话 cookie（每次出现新会话值
即刷新解析、群汇报与存档的登记）。群消息不带审批回复原文，已判同意只写「邮件审批：已判同意」；消息里的链接命中出口比对时，
改发去掉链接、带记录指纹（记录 ID 的 SHA-256 前 12 位）的降级消息，保留 @，整条再过一次出口比对。
存档五列由 `archive_columns` 取原文段内带列名的值；0.6.4.2（G693）起某列值之后、下一列名之前（含末列之后）的非空行并入上一列，缺列填「见原文」。本条原文段落取不到（如 `source_span` 为空，政策主段不在正文源里）或同组重复列时，`archive_fallback` 降级：
五列取本条已解析字段（活动周期取起止日期、标签名称取用户标签、政策内容取政策名、使用场景取用户范围，每个标签的用户数及取不到的列填「见原文」），该条在存档里标注「本条列值由解析结果填写，请以原文为准」；降级值照旧过地址遮盖与出口比对。只有本批无条目引用或国家不明时存档失败、本批不建。
存档失败或结果未知时 Flow 写一行 `approval_archive outcome=failed|unknown stage_reason=<短码>`（短码为 `stage:reason` 或适配层的 `material_refs` / `material_country` / `material_columns`，不是固定短码记 `unspecified`；不写原文与链接），群消息「存档失败，本批不建」后附同一短码。

0.6.5（G680）：`build_engine` 给 Flow 接上公司、资费、标签三张表的本地缓存（`mingdao/table_cache.py`，目录与有效期取明道云私有配置
`flow.web.cache_dir`、`flow.web.cache_ttl_hours.<表>`，缺省运行目录下 `.private/mingdao-cache`，须在运行目录 `.private/` 之内、否则不启用缓存并记 `mingdao_cache_disabled reason=path`；资费 1 天、公司 7 天、标签 1 天）；
先查缓存、未命中或过期再查网页并回写，网页失败时用过期缓存并写自动调整，口径见 `mingdao/CREATE_ORDER.md`「本地缓存」。

0.10.0 起公司、标签、资费三张表改走官方接口只读（`mingdao/official_read.py`），不依赖网页登录；网页会话只剩建单和登录检查在用。

明道云会话（`service.MingdaoSession`）：网页只读（0.10.0 起只用于登录检查）与建单共用，每次取用现读 `mingdao-state.json`；网页只读遇 401 调现有登录脚本
（`scripts/check_mingdao_login.py`）重登一次，重登失败或重登后仍 401 即停；0.6.4 起每轮查登录时复位重登标志，每轮至多重登一次，
前一轮失败不妨碍下一轮再试。重登失败写一行 `mingdao_relogin ok=0 reason=<missing_dependency|returncode|timeout|state_path_mismatch|error>`；
登录脚本依赖 playwright，**部署须执行 `uv sync --frozen --extra mingdao-check`**，否则记 missing_dependency、不跑脚本。测试 / 正式档启动时
与每封同意回复占用申请前各查一次登录（每轮至多一次）：失效则不占用、下一轮重试，同一次失效只在群里报一次「明道云登录失效」并 @；
0.6.4 起每封因此跳过的申请另发一次「明道云登录失效，下一轮重试」（键 `login-wait:<档位>:<回复>`，只发一次）。
解析结构存疑（G684）：pipeline 报「需人工核对全文」时 060 主路不整封拦下，补跑校验后照常判定；交给 Flow 的 export 中 `requires_full_review` / `structure_issues` 置空，原值存 `structure_review`；每条「自动调整」附「解析提示：结构存疑（码…），请人工提交前核对」。
原文复核（0.8.0 起；0.9.0 收窄为矛盾校验，#270 S-1-1，产品文档 F4.1e）：补全与解析提示之后、按档位分派之前（主路与演练同口径），整封原文（NFKC、繁简映射、去换行后）出现其他 / 所有 / 任意等与包 / 套餐的组合，或两档及以上不同的时长（并上首版逐句规则 `guard_legacy`）时只作**触发**：`fill.run_expansion` 对本来会建的条目整封调用一次模型（提示为 `rules/fill-prompt.md` 第二部分），逐条给出节目包适用范围（E1 / E2 / G / O / none / uncertain）、E1 展开后的完整节目包行与充值档，均附原文引句；同公司同类型最近一条「配置完成」政策的节目包由明道云端口只读方法 `history_packages` 现查（判定日之前创建、去掉临时 / 免费等专用包，`mingdao.flow.special_package`），演练入口的只读白名单已登记。`guard.evaluate` 硬校验（引句逐字在原文；E1 每行在本封点名包并集内、原列包都在、整组等于并集或历史包集合；多档按比例落成最短档 + 多买多送、生效倍数仍须为 1，不按比例 / 矛盾 / 非整数天转人工），通过且需改值的写回草稿后整封重新 plan；`guard.guard_plan` 对触发而没有说明、校验不过、写回后拟写入值与展开结果不符的条目不建。模型补全的充值 / 赠送天数与同封同类条目不一致时，这些补全条目不建（0.8.0 规则保留）。原因归「需人工确认取值」，`reason_side` 记 `parse`、`parse_reasons` 追加 `other_packages_apply` / `multi_recharge_tier` / `fill_days_mismatch`。「自动调整」写明展开依据（「节目包按同公司 <日期> 同类型政策展开：单平台 / 多平台 N 行」，或「节目包按本封点名包并集展开：… N 行（同公司 <日期> 同类型政策为单平台 / 多平台）」，取不到写「未知」，不含包名，#270 G740）与「多档按最短档+多买多送配置（依据：原文多档按比例）」。
不建留痕（G684）：每条不建原因写日志 `approval_not_built code=<归类>:<原因指纹 8 位>`（不写原文），原因文字写台账 `not_built_log` 表（新表幂等建立，旧台账无需迁移）。
登录失效告警（G682）另在台账记 `login-down:<UTC 日期>`（同日至多报一次，重启后不重报；同日恢复后再失效不再告警，靠逐封提示兜底），并写日志 `approval_login_down reported=1|0`（群消息发出 / 未发出）。
逃出一轮的非邮箱类异常连续 3 轮时在群里报一次并 @，恢复后再报一次「已恢复」（不 @）。
建单侧放宽（G686 / G687，产品文档 F4.1c）：影子标签、同名标签多条、历史并列、资费无公司关联、公司与公司ID定位改为「选定 + 自动调整写明依据」。影子标签规律读私有配置 `QIANSHU_SHADOW_TAGS_PATH`（缺省 `.private/history-pairs/packages/shadow_tags.json`，schema `qianshu-shadow-tags/N`），读不到即跳过规律、按申请写法选。

头部索引（0.6.2，G640 / G659）：按 UID 区间取完整头部 `BODY.PEEK[HEADER]`（163 对 `HEADER.FIELDS` 不返回 Date、
并把 From 改写成 ENVELOPE 地址结构，发件人与时刻会全部解析为空）。静默失败检测：本轮新入索引至少 10 封且解析不出发件人的
超过一半时，本轮记 `read_ok=0`、不判同意、不回放、不写演练汇总，清空本轮有新入的文件夹索引、下一轮从头重读，
群里发一次运行提示（只写计数，不 @；某轮检测通过后才会再次提示）。旧台账里某文件夹发件人全空时，每个编号有效期内自动重建一次。
每轮 info 日志按文件夹记 `sent_sender_parsed` / `inbox_sender_parsed`（本轮新入索引中解析出发件人的封数）。

## 守望者命令（只动本地台账）

`python -m qianshu.approval status|clear-stop|reset-test|reset-replay --state PATH [--note 依据]`；
清除 / 重置都记录 UTC 时刻与说明。

### delete-test（0.6.4.3，G696，一次性补删测试单）

0.7.0（G699）起测试单由人工删除，本命令保留不用。只由守望者单次执行；并发执行无条件更新保护（两个实例可能选中同一行），
不得同时跑两个。

```
python -m qianshu --approval <档位私有文件> --env-file <业务私有配置> --mingdao-config <明道云私有配置> delete-test [--id <send 行号>]
```

- 只处理台账 send 表中 `test=1`、`status=delete_failed`、名称以「【测试】」开头、失败原因是删除前置失败（删除请求从未发出，
  如「状态历史无法证明未提交」或以「未删除」结尾的原因）的行；已发过删除请求的（原因含「官方删除被拒」「删除请求未确认」，
  或状态为 deleting / delete_unknown）一律拒绝。
- 一次只处理一条：给 `--id` 处理指定行，不给取第一条可处理行。走与主路相同的 `delete_test`（D15 三项回读，历史只作提示）；
  先登记 `deleting` 再发删除、只发一次，结果写为 `delete_deleted` / `delete_failed` / `delete_unknown`。
- 只连明道云官方接口，不连邮箱、飞书、网页会话与模型；不在群里发消息，删除后由守望者按 D15 在群里告知（不 @）。
- 运行目录 `.private/run/approval-060.pgid` 或 `approval-060.pid` 登记的进程仍存活时拒绝执行，先停常驻主路。
- 输出只有 send 行号、结果、短原因、名称与记录 ID 前 8 位；退出码 0 = 删除成功，1 = 失败或未知，2 = 拒绝或无可处理行。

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
| `status` | str | `parsed` / `parse_failed` / `plan_failed` / `no_body` / `no_reply_time`；另在台账 replay_app 中记 `unreadable`（读不出）/ `attachments`（含附件或图片，交人工）/ `no_separation`（新写部分与原文没有分隔），这三类不产出 json |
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
| `reason_code` / `reason` | str \| null | 不建原因码与原因文字（buildable=false 时）；两侧都有原因时取解析侧（群汇报归类口径不变） |
| `parse_reasons` | list | 0.6.3 F2：解析侧原因 `{field, code}`；`code` 为校验规则号（R5、R8……）或解析 issue 码（取不到记 `uncertain`）；整封类问题 `field` 为 `*`。只有字段名与代码，不含原文 |
| `mingdao` | object | 0.6.3 F2：明道云侧 `{status, reason}`；`status` 为 `buildable` / `blocked` / `not_run`（明道云侧未运行，如解析结果结构异常），`reason` 为明道云侧不建原因 |
| `reason_side` | str \| null | 0.6.3 F2：最终采用哪一侧的原因：`parse` / `mingdao`；可建时为 null |
| `buildable_test` | bool | 0.6.3 F3 引入；0.6.4 起已验证组合清单取消（G673），与 `buildable` 同值，保留字段不改汇总结构 |
| `adjustments` | list | 0.6.4：建单侧「自动调整」，含模型补全项「字段名：值（依据：…）」（只有依据，不含申请原文）；补全后的条目已重走解析校验与明道云侧全部门禁 |
| `category` | str \| null | 不建原因归类：`needs_applicant`（需申请人补充，如「公司不确定：需申请人补充」）/ `needs_configurer`（需配置人先建，如「缺标签：需配置人先建」）/ `rule_blocked`（规则不放行，如互斥组为否）/ `needs_review`（需人工核对，如平台已有同名、申请含附件）/ `system_issue`（运行异常，如存档失败、登录失效）/ `other`（未登记文本兜底，0.7.0 起已知原因都不落这里）；可建时为 null |
| `missing` | list[str] | 缺的前置 |
| `tags` | list | 每个标签 `{name, created_at, status}`：`created_at` 为标签行创建时间（UTC ISO，查不到为 null）；`status` 为 `available`（早于同意回复时间，同意时刻可查到）/ `missing`（当时缺标签）/ `unknown`（回复时间未知） |
| `values` | object | 拟写入值（字段名 → 值） |
| `same_tag` | object \| null | G626：正式档会被同标签门禁拦下的条目（`PlanItem.existing_same_tag` 非空，或不建原因以「平台已有同标签政策」开头）：`{verdict, records, periods}`；`verdict` 为 `renewal`（与现有同标签政策日期都不重叠，实为续期）/ `overlap` / `unknown`（拿不到日期，无法判定）；`records` 为 (记录 ID, 开始, 结束)；日期取 `existing_same_tag`，其次 compare_existing 的 start_date / end_date 现值 |
| `name_check` | object \| null | G624：`{robot, configurator, match}`，机器人政策名 / 对照记录（配置人最终名）/ 按 `name_key`（NFKC、空白折叠）归一后是否一致；对照不到为 null |
| `comparison` | object \| null | 每条都尝试对照（同名命中或其他方式可对照到）；对照不到且非 duplicate 时为 null；`{status, record_id, fields[], reason?}`；`status` 为 `compared` / `not_found` / `failed` / `unknown`；`fields[]` 为 `{field, status, planned, existing}`，`status` 为 `same`（相同）/ `different`（不同）/ `missing`（对照记录缺该字段） |

### `<指纹>.md`

给人读，由 `Engine(markdown=...)` 注入的格式化函数（S-1-3）从上面的 json 对象生成；未注入时用 `drill.default_markdown` 占位。

### `summary.json`（`qianshu.drill-summary.v1`，每轮覆盖写；回放结束时同内容作为「演练汇总」事件发群一次）

群里的演练汇总在首行之后加一行「测试档口径可建 N 条」（取 `totals.buildable_test`，0.6.3 F3）；不建原因归类（`report.BLOCK_REASONS`）不变。

| 字段 | 说明 |
| --- | --- |
| `generated_at` | UTC ISO 时刻 |
| `source` | `window`（回放窗口）/ `targets`（登记目标） |
| `window_days` / `replay_limit` | 本轮参数 |
| `replies` | 回复计数，按逻辑回复（同一 Message-ID 的多份副本算一封）：`logical`（逻辑回复数）、`extra_copies`（多出的副本份数，另列）、`approved`（判同意数）、`unmatched`（判为同意但对不上原申请）、`not_approved`（全部未判同意，含下两项）、`whitelist_missed`（提到「同意」但白名单未命中）、`cut_uncertain`（新写部分切不准）、`not_owner`、`not_unique`（收件箱同一 Message-ID 多份）、`unreadable`（读不出）、`missing_target` |
| `applications` | `parsed`（完成）、`failed`（按 status 计数）、`interrupted`（已占用但中途中断，不重跑） |
| `totals` | 全部条目合计（S-1-4）：`{items, buildable（可建数）, buildable_test（测试档口径可建数，0.6.3 F3）, blocked, reasons{原因码: 计数}, parse_reasons{"字段:码": 次数}, mingdao_reasons{明道云侧原因或「明道云侧未运行」: 条数}, reason_sides{parse, mingdao}}`（后三项 0.6.3 F2；`parse_reasons` 按条目内每个字段码计次，`reason_sides` 只计不建条目） |
| `same_tag` | G626：`{blocked, renewal, overlap, undetermined}`，正式档会被同标签门禁拦下的条数（演练档 plan 不拦，按 existing_same_tag 计），其中续期 / 重叠 / 无法判定 |
| `limit_reached` / `remaining` | 是否达到回放上限、剩余未跑封数；达到时另有 `note`：「已达回放上限，余 N 封未跑」 |
| `preface` | 仅配置了 `QIANSHU_APPROVAL_DRILL_PREFACE` 时出现，原文；群里演练汇总的第一行 |
| `by_country` / `by_combo` / `by_company` | 键为国家（缺省「国家不明」）/「政策类型 × 优惠类型」/ 公司（缺省「公司不明」）；值为 `{items, buildable, buildable_test, blocked, rate, compared, compared_with_diff, names_compared, names_matched, name_match_rate, reasons{原因码: 计数}, categories{needs_applicant, needs_configurer, rule_blocked, needs_review, system_issue, other}, tags_total, tags_available, tags_unknown, tag_rate, parse_reasons, mingdao_reasons, reason_sides}`（新增项口径同 `totals`）；`rate` = buildable / items，对照（duplicate）条目不计入 blocked；`tag_rate` = tags_available / (tags_total − tags_unknown)，即「同意时刻标签可查率」；`name_match_rate` = names_matched / names_compared（G624，按公司看 `by_company`） |

## 台账（sqlite，approval 独占）

头部索引、回复已处理、申请占用（`(档位, 申请 Message-ID)` 至多一次）、建单记录（create 前登记 `sent`）、
停写位（含清除时刻与说明）、每日解析计数、一次性提示、读失败起点、测试额度重置、演练回放进度。

## 判定与日期基准

- 新写部分：`mail.message.authored_reply`；另认 2026-08 起客户端的「---- 回复的原邮件 ----」分隔线（其后整段为原文，
  不带 `>` 前缀）。有纯文本段时只按纯文本段判定。
- 申请正文出站前（解析、存档）先经 `redact.redact` 只遮邮箱地址（守望者 G635）：完整的 local@domain 形态
  替换为「[邮箱已遮盖]」，尖括号里的同样替换；字段名与显示名保留，正文一字不改（单个「<」不是地址）。
  不再识别人名串、不再判「遮盖边界不确定」。群汇报事件与日志不携带申请正文，因此显示名不出现在出口。
- 「今天」（G622）：演练档 = 同意回复发送时刻的 UTC 日期；测试档 = 真实当天，plan 用 `ports.shift_to_today`
  把起止日期整体平移到今天起算后照常判 R1～R8，`Built` 事件带 `shift_days`、`original_start`、`original_end`；
  0.6.4.1（G690）：平移后 Flow 以开始日期现查标签（R8 不过即「测试档：标签已过期」，不建），结束日期晚于最早的
  标签结束日时截到该日并在「自动调整」写「测试档平移后按 R8 截至标签结束日 YYYY-MM-DD」；写入、回读与 `_recheck_r8`
  都用截断后的值，`MingdaoAdapter` 核对平移日期时同样按截断值。正式档 R8 不变。R8 类原因归 `needs_configurer`；
  正式档 = 真实当天，不平移（带平移信息的条目不建）。
- 「已发送」同一 Message-ID 多份副本只处理一次；收件箱同一 Message-ID 多于一份时不建（「申请邮件不唯一，交人工」）。
- 判同意以纯文本段为准：纯文本段必须识别到分隔线、引文头或结构化引文才算切准（完全没有分隔一律切不准）；
  新写部分里出现原申请整行文字（不少于 10 字）另行拦截。
  0.6.3 J1（G673，产品负责人：放宽、尽快跑通）：回到产品文档 6.1 的关键词规则。有纯文本段时只按纯文本段切分与判定，
  HTML 段不参与（撤掉 HTML 与纯文本一致性比对）；没有纯文本段时才用 HTML 段切新写部分，且先做隐藏内容检查：
  script / style 未闭合、head / title 里有任何非空白文字、style 里出现 CSS `content:`、alt / title / value 等属性有内容，
  都判切不准。撤掉 G628 白名单：新写部分含「同意」且不含下列否定 / 疑问 / 条件说法即判同意
  （「同意，请某某协助」也算同意）。
  排除词在附录 A1 的 9 个之外另有「不予同意」「拒绝同意」「不太同意」；条件 / 不确定句式：「待…同意」「如果…同意」
  「同意后再」「(后|才|再|先).{0,3}同意」「同意.{0,6}(前提|条件|之后|以后)」「(核实|确认|核对).{0,8}(后|再).{0,4}同意」。
  任意「… wrote:」「…写道：」行按引文头处理；含「回复的原邮件 / 转发的原邮件」但写法不规范的行判切不准。
  `NotApproved` 事件只带固定原因，不带回复正文。
- 原申请含解析不了的附件或内嵌业务图片：存档前停下，「申请含附件 / 图片未解析，交人工」。签名小图阈值按 #225 离线
  161 封申请统计定为编码后小于 5000 字节（且带 Content-ID 或非附件）；大小不明的按业务图片。
  文本段是否为正文由 `mail.message.is_body_text` 判定（读该段 MIME 头，文件名用标准库 get_filename，
  含 RFC 2231 分段编码），正文读取与附件判定共用；带文件名的文本段按附件处理。
- 单封确定读不出（MIME 解析失败等）：按 Message-ID 登记「邮件读不出，交人工」，提示一次后继续；单封头部解析出错按 UID 登记
  「头部读不出，交人工」，提示一次后跳过、水位照常推进；连接层失败整轮重试。
- 台账带 schema 版本号（`PRAGMA user_version`，当前 5）；旧版本或无版本号的台账拒绝启动（「台账版本不符，请换新路径」），不做迁移。
  5（0.6.3）：`replay_item` 增加 `parse_reasons`（json，字段名与码）、`mingdao_status`、`mingdao_reason`、`reason_side`、
  `buildable_test`。0.6.2 及以前的 4 版台账不迁移：部署改用新台账路径，旧台账留作只读备查。
- 测试档原始起止日期按条目序号（`PlanItem.draft_index`）逐条核对。
- 收尾（第三轮 E 项）：每批先登记全部条目名；不建的条目逐条公告后登记为已公告（先报后记，中断时宁可重报）。
  重启后只在仍有条目既无发送记录、也未公告时补报「重启前本批未处理完」。

### 已知残余（本轮不处理）

- 纯文本段里，「---- 回复的原邮件 ----」分隔线之后再补写的文字不看：这个邮箱的客户端把原文放在分隔线之后、
  不加 `>` 前缀，无法区分补写与原文。HTML 段里 blockquote 结束后又恢复的正文已由 B 项覆盖。
- 地址遮盖的末段（TLD）只认 ASCII 字母，local 段不含汉字 / 全角字符：中文 TLD（如 .中国）的地址、
  local 段含汉字的地址不遮。这样中文正文与地址之间不加空格时，两侧文字（如限制条件）不会被一起遮掉。
- 每轮开头收尾：`sent` 无记录 ID → 按名回读一次报结果未知，不重发；`created` 未回读 → 补回读，不一致置停写位；
  测试单回读一致记 `manual_delete`（待人工删除，0.7.0 G699 起主路不调用删除）；旧版本留下的测试单 `match` → 改记 `manual_delete`，不删；
  `deleting`（旧版本）→ 报删除结果未知，不重发；申请已占用但未完成 → 发一次「申请已占用但未完成：需人工核对」。
  重启后条目从台账还原（`payload=None`），回读端口须能按 `values` 核对，做不到返回 Failed / Unknown（按不一致处理）。
- 测试单回读不一致或无法完成：保留不删，台账状态 `pending_guardian`（待守望者核对，`status` 命令可见），置停写位，群告警只附名称与不一致字段名。
- 测试档平移基准取未经 R1 改写的原始起止日期（`Parsed.original_dates` → `plan(..., original_dates)`），主路核对 `original_start` 属于原始开始日期。
- 测试批与正式批同一条路（G610）：先建存档（测试批标【测试】），任务审批链接填本批存档链接；存档失败或结果未知整批不建，链接为空不调 create。
