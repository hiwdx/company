# company.hiwd.com 正式公开发布

本文件替代试运行文档中的两小时运行限制，只适用于经 PO 批准的正式发布。现有 `deploy-public-alpha.yml` 和 `fly.toml` 原样保留，首次试验已于 2026-11-30 16:36:05 北京时间开始自动关停、16:36:17 成功完成，公网清理与不可唤醒核验通过。不安排第二次限时试运行。[最终关停实证](https://github.com/hiwdx/company/issues/13#issuecomment-7273213489)

[PM 有条件通过](https://github.com/hiwdx/company/issues/13#issuecomment-7272760809) · [试运行阶段报告](https://github.com/hiwdx/company/issues/13#issuecomment-7272718747) · [PO 运行模式决定](https://github.com/hiwdx/company/issues/13#issuecomment-7272734062)

## 固定运行范围

复用 `hiwd-company-alpha` 的东京 nrt 机器 `891165dc674048`、1 个共享 CPU、1024 MiB，以及原加密 2 GB 卷 `vol_40oyy26ggn7zlon4`。不创建新机器或卷，不扩容或修改其他 app。正式配置 `fly.release.toml` 仅比试运行配置增加 `company.hiwd.com` Host，保留原 Fly 域名作为同等权限的备用读取入口。自动休眠 `stop`、访问自动唤醒 `true`、最低常驻 `0`。

维持现有 UI、获准公开的离线财报与原文导航。SEC 保持关闭，匿名研究/管理拒绝，保留 noindex。永久不购买金融数据或研报，不启用付费模型，不使用任何 Cloudflare 运行服务或 CDN。不切换 PAYG、不充值。

## Fly 实际 DNS 记录

2026-11-30 已在 Company app 添加单一 hostname；PO 配置挑战记录后，16:33 Fly 确认 `Issued`、Let’s Encrypt rsa/ecdsa、verified and active。试运行入口清理后证书仍保留。下表 Target 来自实际 `flyctl certs add company.hiwd.com --app hiwd-company-alpha --json` 输出，TTL 300 秒为本项目建议值。只由 PO 在权威 DNS 添加，全部 DNS only。

| Type | Name | Target | TTL |
| --- | --- | --- | --- |
| CNAME | _acme-challenge.company | company.hiwd.com.9myzpwg.flydns.net. | 300 |
| CNAME | company | 9myzpwg.hiwd-company-alpha.fly.dev. | 300 |

先添加 `_acme-challenge.company` 以 DNS-01 预签 HTTPS。2026-11-30 16:27 的实际 DNS 查询显示 `company.hiwd.com CNAME hiwdx.github.io.`，TTL 约 300 秒；挑战 CNAME 尚无回答。因此正式发布获批、入口与发布准备就绪时，应**修改已有 company CNAME** 的 Target 为表中 Fly 目标，不能再添加第二条同名 CNAME。当前不提供即将释放的试运行 A/AAAA 地址作为正式记录。切流前复核权威 DNS，不能叠加冲突记录。不要修改主站、NS 或其他子域。16:36 已核验 PO 将业务 CNAME 改为上述 Fly 目标；试运行公网 IP 随后按计划清理，正式发布前暂不能访问是预期状态。

Fly 也返回可替代的所有权记录 `TXT _fly-ownership.company = app-9myzpwg`，当前选用 DNS-01，不需要额外添加 TXT。如后续 Fly 验证说明发生变化，重新读取 `certs setup`，不臆造或同时添加所有备选方案。挑战 CNAME 应保留供续期使用。[Fly 自定义域名及证书文档](https://docs.fly.io/networking/custom-domain)

```sh
flyctl certs setup company.hiwd.com --app hiwd-company-alpha
flyctl certs check company.hiwd.com --app hiwd-company-alpha
```

签发成功前不宣称 HTTPS 已就绪。正式入口启用前重新读取 Company IP 列表，按获批范围恢复共享 IPv4 和标准 IPv6；不申请付费独立 IPv4，不用已释放的旧地址配置 DNS。证书准备不需要启动机器。

## 正式发布步骤

1. 完成本次试运行最终关停实证并写入 Issue #13，包括原自动任务结论、stopped/services=[]、外部请求不能唤醒、试运行公网 IP 和短期令牌清理，保留原卷。
2. 本 PR 经 PM 审核和 PO 批准合并后，在 main 核验两套 CI，记录完整 SHA。确认 DNS 挑战已验证、HTTPS 证书已签发，PO 确认业务记录切流。实际发布不使用未合并分支。
3. 沿用 `public-alpha` GitHub 环境、PO 唯一审批规则和 `FLY_PUBLIC_ALPHA_DEPLOY_TOKEN` secret 名称，存入新生成的短有效期 Company app-scoped 令牌。令牌不写入代码、日志或报告。新仓库开关 `HIWD_PUBLIC_RELEASE_ENABLED` 默认缺省即关闭，只在这次获批发布时设为 true；旧试运行开关继续为 false。
4. 手动运行 **Public release (manual approval)**，只输入审核通过的 main 完整 SHA。PO 在 Review deployments 核对并批准本次运行。工作流复核环境审批、两套 main push CI 和真实审批记录。与试运行共用并发组且不自动取消其他运行。
5. 发布前核验机器和卷的精确标识、区域、资源大小及 SEC 关闭。使用 `fly.release.toml`、`--ha=false --local-only` 原地更新。发布后再次核验标识、允许 Host、自动休眠/唤醒及端口，访问正式 HTTPS healthz。
6. 发布成功后不执行固定截止关停，保留自动休眠。将发布开关恢复 false，撤销本次短期令牌并移除环境 secret，不影响已发布服务运行。发布尝试失败或取消时调用既有关闭脚本，保留数据；若运行器失联或被强制终止，由 PO 接手。

工作流的 20 分钟 job timeout 和 10 分钟发布命令 timeout 只限制发布动作，不是网站运行时长。失败关停保留，成功后不会因令牌过期而关闭网站。

## 正式发布验收与费用

完成域名 HTTPS/HTTP 跳转、匿名阅读、未知 Host/跨站 Origin 拒绝、管理/研究拒绝，复验四家公司、TSM 20-F/6-K、历史报告和 PR #18 的单结果/多结果/无结果搜索。保留现有 UI。

大陆普通网络、美国普通网络各至少 10 次暖读，记录时间、网络、状态及首响应；补手机实机及双设备同网正常阅读、不同网络限流证据。这些未在首次试运行充分验证，可并入正式发布验收，不再重办两小时试运行。逻辑备份和同卷恢复已测，Fly 块级新卷恢复仍未测，不据此宣称通过，也不新增收费资源补测。

初期由 PO 每日在手机 Fly Usage 核对 Company 的日运行/出站/存储费用；技术负责人在上线验收及后续反馈中对账，不部署持续唤醒的探测器，不新增收费监控。账单延迟时先记录事件与指标估计，实际可归属费用入账后补入 Issue #13，不以预算或组织总账冒充 Company 实际费用。

新增月度目标 US$0–3，沿用超过 US$3/月外推的异常关停阈值；试运行累计 US$1 仅用于那一次试验，不外推为永久预算。原保守模型每天 1/2/4 小时约 US$0.85/1.21/1.92，常驻约 US$9.09，另税及实际快照。自动休眠、应用限流不能阻止持续访问造成常驻，不构成硬费用上限。停止后仍保留卷费用。RootFS 当前控制台提示 2027-02-01 起计费，预算保留未来风险，不假定老账户豁免。[Fly 计费](https://docs.fly.io/about/billing)

## 手机紧急关停与回滚

PO 从手机关闭 GitHub 仓库的 `HIWD_PUBLIC_RELEASE_ENABLED`，取消尚未完成的 Company 发布；若需立即阻止运行中的发布重新开放入口，在 Fly 撤销本次 Company 令牌。进入 Fly 的 **hiwd-company-alpha → IP Addresses**，只释放该 app 的公网 IPv4/IPv6，再在 Machines 停止唯一 Company 机器，保留卷。不得操作另外两个 app。只停止机器而不撤去唤醒路径不算完成。

完整维护关停继续使用 `sh deployment/stop-fly-alpha.sh`，确认 services=[]、stopped，外部 HTTP/HTTPS 不能取得应用，之后机器仍未启动。紧急方法不依赖 Mac 或 Codex 会话持续运行。运行器失联时上述手机操作为接管路径。

回滚先关闭入口、保留卷，核对 SQLite 与最后已验收镜像兼容，再按同一审批流程发布原镜像并复验读取。DNS 回滚只针对本次 company 业务及验证记录，不用单纯 DNS 删除代替关停，不影响主站或其他子域。
