# 往返采集证据

Actions 的 **Summary** 显示采集进程是否正常结束，以及每个平台的执行结果、原始状态、报价分类、托运核实量和覆盖情况。进程正常结束时，平台仍可能显示「部分完成」或「完全失败」。

## 字段

| 字段 | 含义 |
| --- | --- |
| `status`、`evidence` | 原采集器的状态和原因，例如 `blocked`、`timeout`、`parse_error` 和 `tongcheng_list_http_406`。 |
| `execution` | `completed` 正常结束，`partial` 有可用数据且遇到中断或未完成的阶段，`failed` 未完成且无可用数据，`not_run` 显式跳过或不支持。平台明确返回无可售结果时可以正常结束。 |
| `data` | `valid_quotes` 为保留的有效记录数。往返按 `list_quotes` 列表报价、`specific_fares` 具体票价、`calendar_references` 日历参考价分别计数。 |
| `data.both_legs_verified`、`data.baggage_unverified` | 两程均已核实与至少一程待核实的记录数。列表报价也参与统计，日历参考价单列。两程规则均已读到时，明确无免费托运也计为已核实。 |
| `data.baggage_purchase_required` | 至少一程已明确需加购托运的记录数。另一程未知时，此字段可与待核实数重叠。榜单仍只将符合原有含两程托运条件的报价纳入严格排名。 |
| `coverage` | `scope` 是查询模式，`planned` 是既有上限和运行中选入样本的数量，`actual` 是实际选航班、尝试组合和进入票价面板的进度，`state` 是完成、未完成、未开始或未知，`termination_reasons` 记录造成覆盖缺口的原因。 |
| `run_id`、`trace_id` | Actions 运行编号加重试编号，以及每次平台查询的关联 ID。一个平台有多个日期时，用状态导出的 `query_key` 区分。 |

联合比价的 `platforms.<平台>.ticket_status` 描述本轮实际取得的价格信息。取得列表价或具体票档时为 `available`，仅取得日历参考价时为 `reference_only`。没有有效报价时，平台明确返回无票才标为 `unavailable`，其他情况为 `no_quote_collected`，具体原因见 `status`、`evidence`。旧版报告曾把仅有日历价记为 `available`，也曾把采集失败且无报价记为 `unavailable`。

有界范围按现有采集逻辑执行。携程选一个去程，最多展开三个返程，每个返程最多检查两个票价。飞猪最多尝试四个去程，每个去程最多两个返程。同程默认最多尝试八个组合，指定组合模式最多一个。各平台原有时限仍适用。覆盖完成表示这个样本已经扫完。样本内仍可有规则待核实，此时 `execution` 可以是 `partial`。旧结果若缺少扫描记录，覆盖显示 `unknown`。

## 云端排查

单平台验收时，在 **Flight Price Monitor → Run workflow** 勾选 `preview_comparison`，然后将 `preview_platform` 设为 `ctrip`、`fliggy` 或 `tongcheng`。每次只查询选定平台，使用独立数据库，关闭微信推送，产出该平台的状态、逐阶段证据和比价结果。`preview_tongcheng_context` 仅适用于同程单测。

1. 打开本次正常运行的 Actions Summary 查看三个平台的状态。仅启用单平台路径时，Summary 显示该次实际配置的查询。
2. 下载本次运行的 `collection-status` artifact。打开 `collection-status.json`，从 `collection_runs` 查看原始 `evidence`、报价数、覆盖范围和 `trace_id`。开启联合比较时，`comparison.json` 同时给出各平台汇总和报价榜单。
3. 用 `trace_id` 在 `collection-evidence.json` 中找到平台查询，按阶段的开始、结束时间检查结果和原因。单次 HTTP 或结构化计数观测可能记录为 0 毫秒。
   - 携程重点检查 `warmup`、`list_parse`、`select_outbound`、`select_return`、`expand_fares` 和 `read_checked_baggage`。预热记录的 Cookie 就绪信号仅反映预热条件。
   - 同程重点检查 `list_response` 的 HTTP 状态和响应类型，再看 `list_parse` 的匹配数。仅收到 406 时不会进入后续详情阶段。
   - 飞猪分别检查 `calendar_response` 和桌面采集阶段。验证出现时，用最后一个失败事件的航班组合、价格及两程规则读取状态定位。

证据只保存白名单化的位置、HTTP 状态、允许的业务码、结构化页面计数和规范化托运规则。原始 DOM、网络包、截图及会话资料不进入 artifact。每次查询最多 96 个事件，紧凑 JSON 最多 24 KiB，证据文件最多 256 KiB。裁剪情况分别由 `dropped_events` 和 `omitted_queries` 表示。新建的 artifact 目录和运行编号筛选隔离历史记录，历史数据库继续保存。

## 脱敏示例

| 情形 | 状态及数据 | 对应证据 |
| --- | --- | --- |
| 完整 | 携程 `ok / completed`。扫完本次入样的三个返程，其中一个 ¥2724 票价去程含 20 kg，返程明确无免费托运。两程已核实和需加购各计一条。 | `coverage.state=complete`，该票价的 `read_checked_baggage` 记录去程重量及返程 `no_free`。 |
| 部分完成 | 飞猪 `blocked / partial`。保留两条具体票价和一条日历参考价，其中 ¥2870 票价的返程规则待核实。 | `coverage.state=incomplete`，对应票价的 `read_checked_baggage` 为 `blocked`。 |
| 完全失败 | 同程 `error / failed`，`evidence=tongcheng_list_http_406`，有效报价为零。 | `list_response` 记录 `http_status=406`、`response_type=text/html` 及 `www.ly.com/miflightapi/ts/list`。 |

同程 406 的服务端成因仍待确认。

## 携程和飞猪详情读取

携程进入详情后等待可见、可操作且能够按航班号唯一定位的去程卡片。点击后等待去程操作区退出和返程卡片出现。展开票价和读取规则均使用页面更新后的航班及票价定位。当前详情总预算为 60 秒，去程 10 秒、返程 12 秒、单个返程展开 8 秒、票价读取 5 秒。单票价托运读取最多 12 秒，正常轮询间隔 150 毫秒，单次操作最多 4 秒。所有等待和带超时的操作均受剩余时间限制。验证、登录要求或搜索上下文丢失会结束详情。

两家均先确认上一弹窗退出，再观察当前票价控件实际收到的浏览器事件。支持独立控件引用、携程票价行内归属，以及共享弹窗在当前控件触发后开启。共享容器复用时仍须排除上一票价留下的托运内容。携程方向标签需要对应可见面板或成人托运内容发生更新。结构化规则优先，文字兜底限于当前弹窗，超过 16,000 字符记为待核实。

在 \`collection-evidence.json\` 中按同一 \`trace_id\` 查看 \`select_outbound\`、\`select_return\`、\`expand_fares\`、\`read_fare_prices\` 和 \`read_checked_baggage\`。后者记录固定枚举 \`popup_binding\`、\`popup_close_ms\`、\`popup_open_ms\`、\`rule_wait_ms\`、\`tab_wait_ms\` 及两程规则读取状态。重点检查 \`previous_popup_not_closed\`、\`current_popup_missing\`、\`popup_ownership_unconfirmed\`、\`direction_content_not_ready\`、\`rule_direction_missing\`、\`rule_conflict\`、\`rule_format_unsupported\` 和 \`rule_text_limit_exceeded\`。

现有运行审计提供失败状态和报价，缺少发生故障时的真实弹窗 DOM。实际规则弹窗入口、方向标签实现及等待时长还需在正常云端运行中核实。遇到无法绑定、成人范围不明确或样式无法识别的内容，保留对应票价和已核实方向。
