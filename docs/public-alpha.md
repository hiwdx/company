# Public Alpha 准备与验收

2026-11-30（北京时间）。基于 v0.1.0-alpha `6e13b804b36abfe3e14b0802c893b09d8e2f7f15`，交付到 GitHub 供审核。当前是部署准备阶段。 [Issue #13](https://github.com/hiwdx/company/issues/13)

## 现有状态与选择

- 旧私人方案停在本机独立工作区。公司 IT 已拦截先前的 Cloudflare 上传。保留本地文件，不重试该传输。本 PR 从已在 GitHub 的稳定提交建独立工作区，只提交重新编写的公开部署代码和配置。远端分支清点未发现旧部署分支；当前 Fly 账户的可见应用中未见 Company。旧 Cloudflare 控制面资源未能只读核实，任何疑似遗留记录均保留待人工核对。
- 复用现有 Fly 账户。可见两个既有应用，MBE 的机器在东京 `nrt` 且已停止，仍关联一个 1 GB 卷。没有访问发票或套餐额度的授权视图，不能确认其实际费用。按公开单价该卷约 US$0.15/月，停止机器 rootfs 另计。两个应用及其现有凭据保持独立。
- `hiwd.com` 的公开权威 NS 当前由 Cloudflare 提供。普通 DNS 查询未见 `company.hiwd.com` 的 A、AAAA 或 CNAME 回答。上线前在获准的 DNS 控制面核对现有记录和 TTL。Cloudflare 在本方案中仅可能继续提供权威 DNS。请求从浏览器经 Fly Proxy 到 Fly Machine，GitHub 管理源码、CI、审批和发布。中国大陆可达性仍需普通网络实测。

## 资源与入口

| 项目 | 拟配置 |
| --- | --- |
| Fly 应用 | 占位名 `hiwd-company-alpha`，独立 app、部署凭据、卷和访问策略。先核实名字可用，优先独立 6PN，MBE 不参与。 |
| 初始地区 | 东京 `nrt` 候选，便于在同地区对照现有运行经验。备选新加坡 `sin`，以实测连通性及费用决定。 |
| 执行环境 | 一台 shared-cpu-1x、1 GB RAM，2 GB 持久卷 `company_public_data`，挂载 `/data`。共享 IPv4 及标准 IPv6。Gunicorn 一进程四线程，最多 12 个连接，短队列，HTTP 健康检查。 |
| 休眠 | Fly Proxy 自动停止与唤醒，最低常驻数为零。一台机器对应单份 SQLite，无读写竞争或自动增加副本。公开流量与爬虫可持续唤醒，应用限流不能约束上游唤醒账单。 |
| HTTPS 测试 | 获批后先用 Fly 自带 `https://hiwd-company-alpha.fly.dev/`。只允许实际选定 Host。动态、静态及错误响应均发送 `X-Robots-Tag: noindex, nofollow`；公开收录须另行确认。 |
| 自定义域名 | Fly 增加 `company.hiwd.com` 证书并核对返回的验证记录。仅修改 `company` 的 DNS-only CNAME，目标为实际 app 的 `<app>.fly.dev.`，建议 TTL 300 秒；Fly 要求时仅增其返回的 `_acme-challenge.company` 或所有权记录。证书与 TLS 验证后才把新 Host 加进允许列表。主站、NS 及其他子域保持原状。 |
| GitHub 发布 | `workflow_dispatch` 仅 main、显式提交 SHA 和仓库启用变量满足时进入。两套主分支 CI 通过后，PO 在受保护环境中人工审批本次运行，可审批本人发起的运行。工作流核对该审批并使用环境内 Company app 限定的短期部署令牌。初始基础设施由获准操作创建。当前准备 PR 不包含发布凭据。 |

[Fly 自动停止](https://docs.fly.io/launch/autostop-autostart) · [Fly 配置](https://docs.fly.io/reference/configuration) · [Fly 自定义域名](https://docs.fly.io/networking/custom-domain) · [GitHub 环境审批](https://docs.github.com/en/actions/managing-workflow-runs-and-deployments/managing-deployments/managing-environments-for-deployment)

## 内容、访问与恢复

候选发布清单固定原有 11 个公开 SEC 样本及新增的 1 份 Adobe 10-Q，并分别绑定报告文件哈希、原文 SHA 与核验记录。Adobe 财报含自动核验的申报身份、日期、会计口径、原文锚点、XBRL 期间和币种；没有把新闻解读或分部信息加入公开数据。PM 在 Issue #23 的验收意见确认其接受所报告的试验结果，但注明未独立读取 Fly 数据库或 SEC 原文；PO 的独立发布指令另存为哈希固定的审批记录，并限定到这个 accession、报告文件哈希和试验记录。该候选语料尚未部署，公开可见性仍须经既有发布审批。SEC 联网保持关闭。SEC 发行人目录的只读缓存搜索尚未与联网开关解耦，当前不能宣称可在开关关闭时搜索该缓存；列入下一独立 PR。Apple、Microsoft、NVIDIA 和 TSM 可从同一 UI 查询，TSM 6-K 仍为官方原文和附件入口。香港/内地无自动读取。本版本仅保留明确允许的上交所主页文字链接样本（贵州茅台、工商银行 A/H）。其他入口待适用公开链接条件核实。没有数据采购、财经媒体服务或付费模型。 [SEC 重用说明](https://www.sec.gov/about/webmaster-frequently-asked-questions) · [SEC 发布政策](https://www.sec.gov/about/privacy-information) · [上交所链接条款](https://www.sse.com.cn/home/legal/)

公开请求只读固定的 URL 和有限查询字段。公网入口与 Fly 测试域名都没有管理路由，带伪造身份字段的请求仍不能执行更新。后端仅信任精确 Host，跨站 Origin 被拒。Fly 标头仅用于流量分桶，需在批准后的 Fly 入口验证代理覆盖同名标头，禁止将 Fly 私网绑定当作公众访问路径。来源 IPv6 按 /64 分组，表最多 2,048 个来源，超出用共享桶。全局平稳 120 请求/分钟、突发 30，单来源 36 请求/分钟、突发 14。超额返回 429。全站共享最多 96 项内存结果，获准公开内容最多缓存 60 秒；数据源日期来自原申报和核验记录。Gunicorn 不启用访问日志，应用不记录请求体、来源 IP 或凭据。 [Fly 代理请求头](https://docs.fly.io/networking/request-headers)

管理入口限定为 app-scoped SSH/CLI，公众的 SEC 预算始终为零。后续单独授权的服务端试测必须在批准的短维护窗口临时保持该机唤醒，再以专用 OS 用户用交互式 CLI 运行。CLI 需要显式启用开关、获准时间窗及真实项目联系地址，由终端提示输入。全机同一把锁，一次一项，队列为零。UTC 每日最多 3 个任务、16 个实际发出的上游请求，同发行人成功 6 小时内合并，失败冷却 30 分钟。复用来源响应缓存；至少 1.1 秒的请求间隔，禁止重定向和代理环境注入，连接到已校验的数字公网地址，保留 TLS 主机名验证。403/429 将拒绝写入持久预算库，下一次启动仍停止。运行预算 120 秒；原文解析使用已有时间/体积限制和 Linux 默认拒绝的 syscall 层。完成或超时后恢复自动停止策略。本 PR 的 web 进程不具备此 CLI 启用配置，维护缓存也没有进入公开清单的自动路径。 [SEC 公平访问](https://www.sec.gov/about/webmaster-frequently-asked-questions) · [EDGAR API](https://www.sec.gov/search-filings/edgar-application-programming-interfaces)

### 备份、恢复及回滚

1. 获批后创建独立加密卷，启用每日快照并保留 5 天。首次运行记录卷 ID、机器 ID、区域、Git SHA 和镜像 digest。镜像内容决定哈希命名的 SQLite；原始 Git 样本包可重建时优先重建。
2. 有维护数据时，在认证操作终端停止新任务并取得运行锁，再在同一个停写窗口针对每个 SQLite 文件用 `sqlite3.Connection.backup` 生成一致备份副本。运行 `PRAGMA quick_check` 后才保存至本 app 的受控存储。备份不上传 GitHub，不扩大已有数据许可。恢复到独立卷，检查确切版本、权限和预算停止标记，再切换 app 机器。严禁用恢复重置当日请求预算或撤销上游拒绝。
3. 代码故障仅在该独立 app 用已验收 digest 回退并保留卷。若退出版包含后来撤销权限的内容，停用入口并用通过审核的清单重建镜像。DNS 故障撤销本次 `company` 记录和额外证书验证记录并按原 TTL 等待。验证重启、匿名内容、管理路径、证书及只读查询。
4. 花费异常先关闭该 app 的公网入口或自动唤醒，再停止该机，确认静态账单和卷快照仍按期计费。账单告警的触发时间与平台延迟待核实。首次试运行由 GitHub 托管运行器到期断开路由并停机，PO 用本人账号复核并清理公开入口。人工核对运行时长、流量和累计费用。 [验收与紧急关停](public-alpha-fly-acceptance.md#po-紧急关停)

## 费用估算

2026-11-30 的税前毛成本，单位 USD；以下不扣除任何免费额度。区域计算价按官方网页当日公布的基础预设 $2.194128、额外内存 $6/GB 月，以及东京 1.307692308、新加坡 1.269230769 的区域乘数估算。最终以投产前所选账号/区域的报价单与实际账单为准。按 30 天、1 GB 停止时 rootfs、2 GB 卷、每月 1 GB 出站。计价采用 Fly 公示的计算价、$0.15/GB 月卷、$0.15/GB 月停止 rootfs、亚太 $0.04/GB 出站、$0.08/GB 月可计费快照。共享 IPv4 免费，独立 IPv4 不在方案内。 [Fly 当前价格](https://fly.io/pricing/) · [2026-10-01 生效说明](https://fly.io/pricing-update/)

| 区域 | 1 GB 计算常驻费 | 每日 1 小时 | 每日 2 小时 | 每日 4 小时 | 常驻 |
| --- | ---: | ---: | ---: | ---: | ---: |
| 基础价地区（IAD） | $6.69 | $0.74 | $1.02 | $1.56 | $7.01 |
| 东京 NRT | $8.75 | $0.85 | $1.21 | $1.92 | $9.09 |
| 新加坡 SIN | $8.50 | $0.84 | $1.19 | $1.88 | $8.84 |

按样例中 2 GB 可计费快照，另加 $0.16，实际依快照占用及同组织的额度。Fly 公布 Free 计划每月 $5、最多 3 台 Machines，到额自动转 PAYG。套餐和同组织剩余额度未知，$0–3 是新项目目标。冷启动和持续探测均会增加计费时长。建议先审批最多一台，验收时记录实际运行时长与区域费用。 [Fly 免费计划](https://fly.io/changelog/introducing-the-free-plan/) · [卷与快照](https://fly.io/volumes/)

## 可复现验收

- 本机 `python3 -m unittest discover -s tests -v` 复跑原有 65 项，另用 `python3 -m unittest discover -s deployment/tests -v` 验证公开路由、共享缓存、匿名管理拒绝、精确版本、备份恢复、预算去重、地址检查和 429 跨重启停止。
- 在 Mac 本机用 Gunicorn 验证匿名 Apple 首屏、390 像素窄屏 TSM 切换和深浅主题、820 像素茅台的上交所链接、未覆盖 COST 显示无匹配。两种移动尺寸为浏览器视口，真机仍待试用。
- GitHub 的原两条工作流继续运行。阅读器工作流增无外网容器验收，验证 Linux 解析限制、启动、健康、匿名数据、安全拒绝和同卷重启。部署工作流仅人工入口，验收没有运行部署。
- 待 PO 批准开通 Fly 测试入口后开展实测。中国大陆普通网络与美国网络各记录首包/成功率、SSL、首次冷启动、连续读取及恢复；PO 用 iPhone/iPad 实机验证深色、窄屏、财报切换、原文和缺失状态。先核实授权与实际出账，再决定自定义域名。大陆不可达则报告阻塞，保持现有本地使用方式。SEC 对 Fly 出站的实际响应、闲置唤醒、峰值内存、卷快照恢复及平台认证仍有待验收。
