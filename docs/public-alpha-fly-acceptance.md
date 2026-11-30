# 东京 Fly.io 公开试运行验收

2026-11-30（北京时间）。本方案回应 PM 的有条件通过意见。部署代码基线为 `f98f47154c8c8347493aff955733a17eade1d1fb`。这份方案列出取得 PO 明确批准后的执行顺序；当前没有创建 Fly 资源、运行部署、变更 DNS 或发起服务器 SEC 请求。公开测试仅面向已审核报告阅读。试运行仅使用获准公开的免费官方资料。 [Issue #13](https://github.com/hiwdx/company/issues/13) · [PM 审核](https://github.com/hiwdx/company/pull/14#pullrequestreview-6106693947) · [部署准备说明](public-alpha.md)

## 启动门槛与责任

| 门槛 | 验收证据 |
| --- | --- |
| PO 另行授权 | 审批记录包含运行时间、独立 app 与 6PN、东京单机器、1 GB 内存、2 GB 卷、测试出口、花费上限和到期关停。首次使用 Fly 自带域名；正式域名和任何 SEC 联网分别审批。 |
| 有效的 GitHub 部署门禁 | 预先检查实际 `public-alpha` environment 的 `required_reviewers`、`prevent_self_review=true`、管理员绕过关闭、只接受 `main`。独立审批人必须具备仓库权限且不同于发起人，实测该角色能看到待审批作业。独立审批人、GitHub 套餐支持或门禁规则有任何一项未能核实，均暂停。禁止使用手动 Fly 发布来替代门禁。 |
| 独立应用和网络 | 匹配已批准 Fly 组织。只读确认目标 app 名可用，MBE 和其他现有 app 的网络、机器、卷和凭据不参与。只为 Company 设置短有效期的 app-scoped 部署令牌，放入 GitHub environment secret `FLY_PUBLIC_ALPHA_DEPLOY_TOKEN`。部署人与关停操作人分别验明权限。 |
| 账单 | 采用现有 PAYG 的毛成本。仅在 Fly 官方明确答复且控制台实际反映后，另列账单豁免影响。若答复仍待定，必须由 PO 指定是否接受毛成本。切换套餐、充值、预订均不属于试运行。 |
| 逐项公开发布权利 | 核对清单里的每个 accession、文件 SHA、原文 URL、申报日期、核验日期和所展示字段。逐项保留证据链接和审阅结论。原始文件哈希只验证版本。授权不能确认的条目先移出发布产物并重新走 CI。首批 11 份为 AAPL、MSFT、NVDA、TSM 的 10 份有结构化财务数据的报告和 1 份仅原文与附件入口的 6-K；仅附获准的上交所主页文字链接。 |
| 数据和部署开关 | 启用 `noindex, nofollow`。确认 `HIWD_SEC_MAINTENANCE=0`、无 SEC 联系凭据、无开放研究路由、镜像及卷内无未经许可的本地数据。准备关停命令、测试时段和接班人后才将 `HIWD_PUBLIC_DEPLOY_ENABLED` 改为 true。 |

只读核查 GitHub 环境时可运行以下查询。此查询需要有权限的 GitHub 登录。规则之外，仍需用控制台确认独立审批人的账号、分支策略和禁止管理员绕过。

```sh
gh api repos/hiwdx/company/environments/public-alpha --jq \
  '{branch_policy: .deployment_branch_policy, rules: [.protection_rules[] | {type, prevent_self_review, reviewer_count: (.reviewers // [] | length)}]}'
```

[GitHub 环境和审批](https://docs.github.com/en/actions/how-tos/deploy/configure-and-manage-deployments/manage-environments) · [Fly 应用范围令牌](https://docs.fly.io/security/tokens) · [Fly 独立网络](https://docs.fly.io/networking/custom-private-networks) · [SEC 重用说明](https://www.sec.gov/about/webmaster-frequently-asked-questions)

## 批准后开通独立测试入口

1. 从 GitHub 拉取当时确切的审核提交，记录完整 SHA 和该提交的两套成功 CI。检查 `fly.toml`，确认东京 `nrt`、一台共享 CPU、1 GB、`/data` 2 GB、`auto_stop_machines="stop"`、`auto_start_machines=true`、`min_machines_running=0`。若东京容量不足、应用名称已被占用或资源配置不同，暂停确认；不临时切换地区或改用现有 app。
2. 运营方按批准参数创建独立 app 和加密卷。先检查实际组织及资源现状，网络名和 app 名须与审批一致。以下是命令模板，执行前设定私下核实的 `ORG` 环境变量。

```sh
: "${ORG:?请输入已核实并获批准的 Fly 组织标识}"
APP='hiwd-company-alpha'
flyctl config validate --strict --config fly.toml
flyctl apps create "$APP" --org "$ORG" --network 'company-alpha-isolated'
flyctl volumes create company_public_data --app "$APP" --region nrt \
  --size 2 --count 1 --scheduled-snapshots --snapshot-retention 5 \
  --vm-cpu-kind shared --vm-cpus 1 --vm-memory 1024
```

3. 仅在获批应用内生成短有效期部署令牌，例如 `flyctl tokens create deploy --app "$APP" --expiry 4h --name company-alpha-window`。操作人将令牌直接存入审批环境，不写入终端日志、命令记录、PR 或验收证据。开启批准变量后，只从 `main` 触发 **Public Alpha deployment (manual approval)**，输入完整审核 SHA，由另一位授权人确认待审批页面和准确提交后审批。已合并工作流会校验 SHA 和规则，并采用 `--ha=false --local-only`。避免远端 builder 及额外副本。
4. 检查 `flyctl status --app "$APP"`、`flyctl machine list --app "$APP"`、`flyctl volumes list --app "$APP"`、`flyctl ips list --app "$APP"`。记录唯一机器和卷、东京区域、挂载目标、镜像 digest、健康检查与共享 IPv4 和标准 IPv6。仅允许 Fly 默认 HTTPS 主机及 80→443 跳转。独立 IPv4、额外公开端口、私网监听和独立定时任务都不在试运行配置内。只对审批后的 `https://hiwd-company-alpha.fly.dev/` 验收。
5. 实测前关闭第三方 uptime 检查、自动脚本和定时流量。域名通过上线门槛后，另行提交 `company` DNS-only CNAME、TTL、证书验证记录和回滚方案。当前阶段不接入 Cloudflare 代理，也不改动主站 DNS。

[Fly 配置与自动停止](https://docs.fly.io/reference/configuration) · [Fly 卷与恢复](https://fly.io/volumes/) · [Fly 自定义域名](https://docs.fly.io/networking/custom-domain)

## 验收矩阵

下列数字是建议的短期试运行标准。实际结果用样本和失败原因记录，样本不足不能标为已验证。

| 检查 | 方法和判定 |
| --- | --- |
| 两地实际访问 | 中国大陆普通家庭或手机网络、美国普通网络各测同一 Fly HTTPS URL。每地记录运营商、时间、TLS/TCP/DNS 阶段和 TTFB，至少 10 次暖请求。记录 HTTP 状态及 p50/p95。两地读取与原文导航应稳定，暖请求建议 p95 ≤ 2 秒。同一域名用 PO 的 iPhone/iPad 实机查阅，验收深浅主题和移动报表。大陆不可达则报告阻塞。 |
| 匿名读与内容 | 首页、静态资源及 `/api/reader` 从空会话返回 200，`noindex` 存在。核对 AAPL 的历史期、MSFT/NVDA 的财年、TSM 的新台币 20-F 和 6-K 仅原文状态。正确 accession 和版本返回对应报告，错误版本为 404。未覆盖证券无结果，页面显示申报/核验日期。选看 SSE 外链仅到上交所首页。 |
| 公开管理拒绝 | 在 Fly 默认域名验证 `/admin`、`/api/admin`、GET/POST `/api/research`、`/.env` 与数据文件 URL 均不暴露信息。添加伪造身份字段仍须拒绝，无任务记录、无来源请求。未知 Host 和跨站 Origin 返回 403。正式域名另获批后复验相同规则。 |
| 代理和直达路径 | 对批准的测试机验证 Fly HTTPS 只通过代理路由；在获得专网访问授权的终端对该独立机器验证 6PN 没有绕过 Gunicorn IPv4 监听。HTTPS 请求中加入测试值与轮换的 `Fly-Client-IP`、非 443 的 `Fly-Forwarded-Port` 和 `X-Forwarded-For`。同一真实网络的 HTTPS 请求不能因此获得第二个来源桶。两张独立网络应分别计数。若仅黑盒结果不足，需经过授权从服务器观察 Fly 写入的这两个字段，只保留覆盖断言，不记访客 IP。管理权限不依赖这些标头。 |
| 两设备及限流 | 从同一 Wi-Fi 同时打开浏览器，连续各搜索两家公司并切两份报告，加入刷新和静态资源初次加载。重做一次分属两网。正常阅读要求无 429。另作有限压力样本，确认 429 和恢复。当前全局 2 req/s、突发 30；每来源 0.6 req/s、突发 14，静态及 API 共用。若真实用法误伤，暂缓扩大发布，另审静态/API 分桶方案并保留总限流。 |
| 冷启动及休眠 | 在 2 小时窗口内，至少 3 次先从控制台确认 `stopped`，再各发一次合法读取并记录 TTFB、首屏和状态转换。建议首个有效响应 ≤ 10 秒，卷和报告版本不变。记录最后请求至停机的时间，避免验收脚本持续唤醒。 |
| 内存与并发 | 在首次冷启动、两设备同网、错误状态和暖读下记录 Fly 内存、CPU、容器重启和 OOM。建议峰值工作集 ≤ 800 MiB，零 OOM/异常重启。维护开关关闭，本轮不测真实服务器 iXBRL 抓取或解析峰值。 |
| 备份和恢复 | 同卷停机再唤醒后核对相同报告版本。用 SQLite `Connection.backup` 写同卷隔离临时路径并执行 `PRAGMA quick_check`，从副本重新核验 TSM 两份文件的访问。真正的 Fly 块级快照恢复须新建隔离卷并另审费用；保留原始卷，校验恢复后才允许切换。公开长期运行前记录这一差异及恢复所需时间。 |

[Fly 代理请求头](https://docs.fly.io/networking/request-headers) · [Fly 机器计费与冷启动](https://docs.fly.io/launch/autostop-autostart) · [Fly 卷快照机制](https://fly.io/volumes/)

## 试运行窗口、费用和关停

建议一个 **2 小时**的公网试运行窗口，开始时记录账单基线，并在 30 分钟、60 分钟及关停后核对控制台。建议累计增量已达 **US$1**、月度外推超过 **US$3**、计费或健康状态不可确认、发现未授权数据或绕过，任何一项立即关停。实际计费可能延迟，即使低于阈值也必须在窗口结束时关停。后续检查次日用量和结算。试运行当天只操作 Company app。

上一估算按 30 天、不扣任何优惠，东京每天运行 1/2/4 小时分别约 **US$0.85/1.21/1.92**，常驻约 **US$9.09**。两小时一次性计算用量约 **US$0.024**。若同月全程保留 2 GB 卷、按 1 GB 停止态 rootfs 和 1 GB 亚太出站估算，该一次性试运行合计约 **US$0.51**，另计税、实际可计费快照和账单差异。预充值余额不构成费用授权。应用限流位于 Fly 唤醒之后，无法限制公开流量导致的唤醒次数或持续运行。 [Fly 价格表](https://fly.io/pricing/) · [费用假设](public-alpha.md#费用估算)

### 到点关停或异常关停

以下为批准窗口内仅操作独立 app 的关停预案。事前确定操作者、获准 app 名和唯一机器 ID。**只停机器而仍允许 Fly Proxy 唤醒不算关停完成。**

1. 先关闭 GitHub 的 `HIWD_PUBLIC_DEPLOY_ENABLED` 并取消排队中的该 app 部署作业。暂停健康监控和测试脚本。应用范围令牌按批准规则撤销或到期后移除；为应急关停保留独立授权的操作者会话。
2. 用 `flyctl ips list --app "$APP"` 获取这个 app 的 IPv4/IPv6。只释放其中已确认属于 Company 的公开入口地址，随后再查列表确认。始终区分私网地址与公开地址。

```sh
flyctl ips list --app "$APP"
# 变量仅取上一条输出核实的此 app 公网地址，每次释放后复查。
flyctl ips release --app "$APP" "$VERIFIED_PUBLIC_IP"
flyctl ips list --app "$APP"
```

3. 确认机器 ID 与批准记录匹配。通过官方 Machines API 的 `GET /v1/apps/{app_name}/machines/{machine_id}` 读取该机配置。把响应中的 `config` 对象保存到仅操作者可读的文件，保留卷、镜像和其他资源设置，仅把对象内的 `services` 设为 `[]` 后应用完整配置，用 `--skip-start`。已停机则不再启动；仍在运行时用 SIGTERM 停机。

```sh
flyctl machine update "$MACHINE_ID" --app "$APP" \
  --machine-config "$NO_PUBLIC_SERVICES_JSON" --skip-start --skip-health-checks
# 仅在只读状态显示仍在运行时执行。
flyctl machine stop "$MACHINE_ID" --app "$APP" --signal SIGTERM --timeout 15
flyctl machine status "$MACHINE_ID" --app "$APP"
```

4. 从独立普通网络请求该 `.fly.dev` 的 HTTPS 和 HTTP，确认均不能读取应用且不会唤醒机器。再次查状态为 `stopped`，没有公开 IP/服务或正在执行的部署。任一检查失败就保持变更冻结，联系有权限的操作者关闭 Fly 入口并告知 PO。保留机器和卷，记录快照和停止态静态费用；任何销毁或再启动另行确认。

首次试运行若无已验收镜像，执行关停并保留原卷等候修复审核。后续回滚仅在入口关闭期间使用记录的最后一个通过验收的镜像 digest，先复核发布权利和 SQLite 兼容性，经批准后再验证同卷读取及重新开放入口。

[Fly Machines API](https://docs.fly.io/machines/api/machines-resource) · [更新机器选项](https://docs.fly.io/flyctl/cmd/fly_machine_update) · [释放公网入口](https://docs.fly.io/flyctl/cmd/fly_ips_release)

## 当前实际验证记录

- PR #14 合入 `f98f471`。两套 CI 在该 `main` 合并提交上真实运行，包括无外网容器匿名阅读、管理拒绝、Linux 解析隔离及同卷重启。 [Phase 0 CI](https://github.com/hiwdx/company/actions/runs/46350095347) · [阅读器 CI](https://github.com/hiwdx/company/actions/runs/46350095368)
- Mac 本地使用 Python 3.12 通过全部 65 项阅读器回归及 11 项部署检查。余下 1 项需要 Linux 内核隔离，已在阅读器 CI 通过。Python、JavaScript 和 Shell 语法检查通过。
- 本轮尚无 Fly 测试入口。服务器转发标头、跨地区和实机体验、真实冷启动、具体账单与 Fly 快照恢复均待上述授权后实测。GitHub environment 的只读查询返回 HTTP 403，实际审批人及门禁待在有权的仓库设置中核对。
