# 同程 406 生命周期对照

基线为工作区提交 b16556f。两阶段实现已存在于该提交。历史观测取自 [2026-11-29 审计](../work/audit-20261129/audit-summary.json)，原版按固定提交 5cfa6723f072dffb603724a23b7a2e13cf82c5d1 读取。

## 实际执行链路

| 维度 | 固定版本原版 | 当前项目常规本地往返 | 正式云端联合采集 | 同程单平台手动预览 |
| --- | --- | --- | --- | --- |
| 引擎与启动 | Playwright Chromium，示例配置默认捆绑浏览器和 headless，可配 channel。向持久 context 传原版窗口、浏览器启动参数和配置的代理。具体版本取决于安装。 | 联合配置指定 Edge，往返适配器本地分支使用 headed。沿用移植版的持久启动参数。独立本地登录工具由显式 channel 选项决定。 | Ubuntu runner 安装 Playwright Chromium，强制 channel 为 chromium、headless，使用 Playwright 启动默认值。历史十次 artifact 未保存精确版本。 | 同一 runner 定义、安装步骤与启动配置。手动选择普通或临时持久 context，原来的预览默认仍为临时持久。 |
| 页面参数 | 桌面视口 1366×900。默认 zh-CN、Asia/Shanghai，按配置可覆盖。传配置 UA。开启初始化选项时安装一个脚本。 | 同一取值逻辑。当前配置未指定关闭初始化，适配器默认打开。 | 浏览器原生 UA，默认视口、语言和时区保持一致。站点初始化脚本关闭。 | 与正式云端相同。 |
| context 与恢复 | 打开长期专用 profile，浏览器先加载磁盘档案，再从快照补缺失或到期更早的 Cookie。完整档案承载站点存储。 | 专用目录 user_data/tongcheng-pc。复用原版档案 Cookie 优先逻辑，登录快照路径与搜索一致。 | 解码当前注入的站点范围 Secret，在创建普通 context 时传入最小状态。冷启动，无长期档案。 | 临时目录上的持久 context。在第一次搜索前使用一次 set_storage_state 接收同一最小状态。退出后随临时目录清理。 |
| Cookie 与站点存储 | Cookie 用名称、域和路径匹配。登录快照汇集当前 context 的 Cookie 和弹窗 localStorage。普通快照调用 storage_state()，源码未显式选择 indexed_db=True。 | 登录及常规采集按原有认证 Cookie 判据维护快照。上传工具另开专用档案，调用 storage_state(indexed_db=True)，内存合并 Cookie，再过滤至 ly.com Cookie 与 HTTPS origin。 | 普通和临时持久采用同一到期筛选。保留 expires=-1 会话 Cookie 和不同域、路径的同名 Cookie，交给 Playwright 恢复 Cookie、localStorage 及已有 IndexedDB。 | 同正式输入和筛选逻辑。 |
| 快照及下一轮 | 有原登录时间且仍满足认证判据时更新快照内容，保留原登录时间。下一轮从档案加快照读取。 | 常规本地保持上述维护，受控 A/B/C 使用隔离副本且不回写源档案。 | 每轮从当次注入的 Secret 取状态。无快照回写，新的本地登录不会自动进入下一轮。 | 同一 Secret，单独数据库，跳过正式缓存读写，不启用通知。 |
| 登录、搜索与监听 | 同程登录入口 www.ly.com 首页。国际往返在桌面 book1 页面中填充方向、日期、1 成人，导航前注册列表响应监听。原版导航钩子接入其可选挑战处理。 | 往返登录工具在专用桌面档案打开首页。往返搜索使用固定入口，监听先于 goto。常规本地保留原移植导航钩子，A/B/C 关闭自动处理，遇明确验证或登录中止。 | 同一入口及监听时点，不注册自动挑战处置。记录文档响应及导航分类。 | 同正式导航流程。 |

固定版源码可按 [浏览器启动](https://github.com/dengmeiluan/ticket-monitoring/blob/5cfa6723f072dffb603724a23b7a2e13cf82c5d1/crawlers/base.py#L1398)、[快照恢复](https://github.com/dengmeiluan/ticket-monitoring/blob/5cfa6723f072dffb603724a23b7a2e13cf82c5d1/crawlers/base.py#L1011)、[快照采集与回写条件](https://github.com/dengmeiluan/ticket-monitoring/blob/5cfa6723f072dffb603724a23b7a2e13cf82c5d1/crawlers/base.py#L1086)、[登录入口](https://github.com/dengmeiluan/ticket-monitoring/blob/5cfa6723f072dffb603724a23b7a2e13cf82c5d1/crawlers/tongcheng.py#L107)、[往返监听与导航](https://github.com/dengmeiluan/ticket-monitoring/blob/5cfa6723f072dffb603724a23b7a2e13cf82c5d1/crawlers/tongcheng.py#L723) 和 [默认配置](https://github.com/dengmeiluan/ticket-monitoring/blob/5cfa6723f072dffb603724a23b7a2e13cf82c5d1/config.example.yaml#L138) 查证。

当前分支见 [同程适配器](../crawlers/tongcheng_pc.py)、[context 与会话生命周期](../crawlers/tongcheng_upstream/browser.py)、[搜索循环](../crawlers/tongcheng_upstream/roundtrip.py)、[上传工具](../scripts/upload_ctrip_session.py)、[Secret 净化与解码](../core/cloud_session.py)、[主入口](../main.py)及 [Actions 条件](../.github/workflows/monitor.yml)。

## 有界对照结果

2026-11-30，固定上海 SHA 至大阪 OSA，去程 2027-02-15、返程 2027-02-22，一位成人；日期仍有效。A、B、C 串行在同一台 Windows 机器上运行，Edge 149.0.4022.52、headless、原生 UA、1366×900、zh-CN、Asia/Shanghai、无额外初始化脚本。每组一次搜索导航，列表的两条 POST 由网站页面自身发出。A 使用项目专用档案完整隔离副本，B、C 共用 A 导航前导出的同一份内存状态。

| 组 | 条件 | 结果 | 脱敏记录 |
| --- | --- | --- | --- |
| A | 项目专用完整档案副本，持久 context | 搜索 200；列表 406 × 2；有效报价 0 | [A](../work/tongcheng-phase3/A.json) |
| B | A 导出的状态，普通 context | 搜索 200；列表 406 × 2；有效报价 0 | [B](../work/tongcheng-phase3/B.json) |
| C | 与 B 相同的状态，全新临时持久档案 | 搜索 200；列表 406 × 2；有效报价 0 | [C](../work/tongcheng-phase3/C.json) |
| D | 同程云端手动预览，希望在同一代码版本比较两种 context | 待审阅发布此工作区改动后运行。旧版只有持久预览入口，不能拿来验证当前补丁。 | 下一轮的 collection-status artifact |

离线预检从专用档案副本读到 38 条 ly.com Cookie，搜索和列表 URL 均匹配 cnUser，目录没有 session-state.json。三组实际列表请求均携带 cnUser，响应均声明 text/html。实时对照当时的诊断没有安全可用的正文长度，未归类响应正文。三组只见到初始搜索文档的 200，结束时都在其他 iflight 页面，原搜索参数消失。每组还记录到 passport.ly.com 的文档请求 ERR_ABORTED；它只表明该次请求被取消。

## 结论与修复

2026-11-29 的十次历史运行和本地三组均收到列表 HTTP 406，且没有可用列表负载进入报价解析。初始搜索参数正确，三组本地请求实际携带已知认证 Cookie。普通 context、导出状态缺少完整档案、本地与 Linux runner 的差异都不是本次复现 406 的必要条件。三组共享当前账户会话并在同一出口顺序运行；服务端是否接受会话、是否要求其他状态、拒绝页面的具体内容及服务端策略仍未知。

- 固定原版的 load_session_cookies 会在生成恢复计划前过滤到期值，本地移植版漏掉了这一段。已在恢复计划入口统一过滤，并让普通与临时持久模式使用相同的输入。临时持久模式改为一次恢复 Cookie 与站点存储。离线 Chromium 夹具验证两种 context 均恢复 localStorage、IndexedDB 及按域、路径区分的会话 Cookie。A 组未依赖快照且同样返回 406，因此不能把该遗漏归为这次 406 的原因。
- 增加 list_request_completed、navigation_observed、请求方法、资源类型、Content-Type、业务码、可用的数字响应头、认证 Cookie 名称或未知状态，并记录网络和脚本错误的类别。已完成且可确认尺寸的未编码小响应可在内存分类为 HTML 错误、登录或验证标志、空响应、非预期 JSON 或业务拒绝。其余记录正文读取限制。真实样本 A/B/C 生成之后补齐了尺寸回退及导航顺序字段。
- 云端及受控对照等待期间持续检查页面登录或验证要求，保留中断前已读到的列表报价。当列表全部返回 406 时，即使页面显示空态，结果仍记录 tongcheng_list_http_406。

下一次只在发布同一版本后使用手动运行，选择 preview_comparison=true、preview_platform=tongcheng。先选 preview_tongcheng_context=ephemeral 并查看结果，再决定是否用同一版本、同一 Secret、同一行程运行 persistent。对照 comparison.json 的 browser_config、list_network_evidence、document_trail、navigation_trail、final_destination，以及 collection-evidence.json 的对应阶段事件。单次结果只代表该次会话和当时的运行条件。
