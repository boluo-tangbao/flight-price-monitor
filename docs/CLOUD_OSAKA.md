# 日本行程 GitHub Actions 配置与验收

正式监控为 2027-02-16 上海→大阪、2027-02-23 福冈→上海的多程整单，以及 2027-02-21 大阪→大分的单程。
两组均为 1 成人经济舱，分别展示三个已核实的最低报价。多程要求每段含免费托运，单程按含税票价比较。

`config.monitor.yaml` 是 Actions 正式配置。每轮携程采集结束后，Server 酱汇总两组结果，含失败及覆盖状态报送一次。
原上海大阪往返查询可用 `config.roundtrip.example.yaml` 单独诊断。
`monitor.yml` 使用四条独立 UTC cron，对应北京时间 00:25、08:25、13:25、19:25。每轮在 Actions 的运行标题中保留触发它的 cron。
`Flight Monitor Schedule Audit` 每天北京时间 02:53 核对前一天的四个时段，标记漏跑、超过 90 分钟才启动、重复运行及失败。
结果写入 GitHub Actions 摘要，发现问题时验收标记为失败。验收只读取 Actions 记录，不查机票或发微信；
定时验收同样由 GitHub Actions 触发，平台完全停摆时需要从外部核对。
以新排程生效后的第一个完整北京时间自然日作为验收起点。
该工作流不生成旧泸州北京配置，也不将报价报告公开推到 Pages。

## 用 Cloudflare 定时触发 GitHub Actions

将每天四个时点交给 Cloudflare Worker，Worker 通过 GitHub API 调用 `monitor.yml`。北京时间仍为
00:25、08:25、13:25、19:25。查价、历史数据库、微信推送以及相应密钥都在 GitHub Actions。

1. 将包含 `scheduled_for` 和 `schedule_probe` 两个新输入的 GitHub 工作流合并到 `main`。
2. 在 GitHub 创建细粒度令牌，只选择 `flight-price-monitor` 仓库，赋予 **Actions: Read and write** 权限。
   在已登录 Cloudflare 的终端运行以下命令，第二条会提示输入该令牌。也可通过 Cloudflare 控制台部署
   `scheduler.mjs`，将 `wrangler.json` 中的三个变量和 UTC Cron 填入 Worker 配置，并将令牌存为 Secret。

   ```powershell
   npx wrangler deploy --config deploy/cloudflare-scheduler/wrangler.json
   npx wrangler secret put GITHUB_ACTIONS_TOKEN --config deploy/cloudflare-scheduler/wrangler.json
   ```

3. 先用默认的 `SCHEDULE_PROBE=true` 观察下一次定时。GitHub Actions 应出现标题含 `probe` 的成功记录。
   该测试只校验时点。Cloudflare 的日志可用于对照触发时间和 GitHub 运行 ID。
4. 选在两个时点之间切换。在 GitHub 仓库 **Settings → Secrets and variables → Actions → Variables**
   中设置 `FLIGHT_MONITOR_SCHEDULER=external`。将 Worker 的 `SCHEDULE_PROBE` 设置为 `false` 并重新部署。
   用 Wrangler 管理时修改 `wrangler.json` 后重新部署。`FLIGHT_MONITOR_ENABLED=true` 仍是正式采集的开关。
5. 以切换后的第一个完整北京时间自然日为准，对照四个 `external` 运行标题和各自的 `Server酱 推送成功`
   日志。每日审计会按外部时点核对工作流记录。外部运行最多允许迟到 90 分钟再开始校验，同一时段已有采集开始时，
   后续同名请求会被拒绝。GitHub 仍需分配执行器，推送时间还包含当轮查价耗时。

若需切回，先把 Worker 的 `SCHEDULE_PROBE` 改回 `true`，再删除仓库变量 `FLIGHT_MONITOR_SCHEDULER`。

仓库变量 `FLIGHT_MONITOR_ENABLED=true` 控制正式采集。正式配置更新后，可以先使用下文的云端预览确认两组行程的报价和托运证据。

## 原上海大阪往返诊断

往返示例配置启用 `crawler.round_trip_fare_details`。携程先打开往返列表，从其中已加载的候选选最低起价的去程，
再展开最多三个最低起价的返程及每组最多两个报价，按各自的「行李规定」读取两程托运额度。
当两程都有明确包含的正额度时，使用该方案的含税往返价作为含托运总价。
详情未展示加购价时标为待核实，不把无免费托运误记为免费，也不会触发达标提醒。

`RoundTripQuote.baggage_offer` 定义了后续适配器所需证据：
已确认去返组合、含税票价，两程均确认存在至少正重量/件数的托运，并明确额外费用（免费时为 0）。
判定将已核实的两程额外费用加到票价。低于或等于预算时沿用低价提醒。
本轮没有确认达标的方案时，发送一条已查方案摘要，最多三条，排序优先比较已核实的含托运总价，
不足三条时补充托运待确认的票价或起价。详情读不到时仍保留已查到的价格，且只展示实际取得的条数。
名单限于本轮展开的候选，不能代表整个平台的最低三项。如果连列表也无法读取，则记录采集状态，
沿用原健康告警。整个读取流程停在行李规则，未进入下单。

## 原往返诊断的云端验收

`cloud-acceptance.yml` 在专用验收分支 push 时查询一次同一行程：无账号、无本机登录态、无通知密钥、无重试。
结果附件 `osaka-cloud-acceptance` 中为 `data/cloud-acceptance.json`。
验收工作流在取得报价或明确无票时正常结束。预算结论看 `budget_result`，托运核实看 `baggage_verified`。已查方案全部超预算时为 `over_budget`；仍有可能达标的方案缺少托运费用时为 `unverified`。
被拦截、需登录、解析失败也明确报告，不当成无票，不自动重试。

本机 Edge 会话不会自动复制到 GitHub。跨操作系统/出口地址的会话可用性未经验证；
本方案没有读取或上传 Cookie，也没有上传整个浏览器档案。
如果匿名云端查询被拦，应先记录结果并暂停，不反复请求或自动切换账号/出口。

## 原往返诊断的离线测试

77 项离线测试通过（其中健康验收使用本机模拟 HTTP 通知网关，不给真实微信发送消息）。
新增测试覆盖付费加购计入两程、未知托运不匹配、无正额度不匹配、组合未确认不匹配、超预算不推送、
恰好 2800 可提醒、正式日期与原查询时刻。

数据库缓存为 data/prices.db；缓存不包含会话文件。当前没有在用户电脑建立定时任务。

## 正式多程与单程汇总

`config.monitor.yaml` 配置了 2027-02-16 上海→大阪、2027-02-23 福冈→上海。云端复用携程登录快照和 PC 首页验证，再展开具体票档。GitHub Actions 的运行摘要和 `itinerary-summary.json` 同时显示多程含托运和大阪→大分单程含税价，各列已核实的前三。同价比较各段当地起飞时间。已读数量不足三时，只展示已核实项目。

携程航班列表会在滚动后继续加载。采集器先发现后续候选，优先覆盖不同航司，再逐票档核实托运和整单价格。列表起价只用于安排检查顺序。达到采集上限、页面受阻或规则无法核实时，摘要会标明覆盖未完成。

同一行程下次扫描时，数据库上一轮已核实的组合只用于安排优先检查，当轮重新读取票价和托运。一个组合确认了最便宜的含托运票档后停止检查同组合的更贵票档。达到三个已核实组合后，其余组合仍会展开，票档整单实价明确高于本轮第三名时省去对应行李弹层读取。同价票档可以通过时间排序进入前三。运行日志即时报告首条核实和前三条首次齐备，云端摘要记录这两个时间点及最终总耗时。

切换去程后列表无法恢复时，同一已验证浏览器会话内最多重新打开两次原查询，仍受整轮票档查验时限约束。出现访问拒绝、登录提示或验证时终止采集，保留本轮此前已核实的报价。

要求各段含托运时，匹配行程的普通航班列表就绪即可开始核验，页面顶部的促销组合卡缺席时仍可读取已展开票档。

用现有 `preview_comparison` 选项并指定 `preview_platform=all` 或 `ctrip` 可以预览正式汇总。预览使用独立数据库且关闭微信通知。飞猪和同程的单平台预览继续使用往返示例配置。
正式采集使用现有 `SERVERCHAN_SEND_KEY`（兼容 `SERVERCHAN_KEY`），每轮只发送一次汇总。即使其中一组查询遇到登录或验证问题，摘要仍展示另一组已取得的结果，并注明受影响行程的采集状态。
