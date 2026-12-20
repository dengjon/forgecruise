# M6 接入与验证边界

默认使用 `local-bare`。项目必须有 Git 提交和目标分支。首次读取从本地分支初始化状态目录中的独立 bare 仓库。后续合入仅快进该仓库，通过 Git 引用事务同时校验源头与目标。源仓库工作区不会自动切换。模拟审批、检查、PR 与意图凭据保存在同目录的 SQLite 侧车。测试中可通过 `complete_async_merge(project=..., intent=...)` 确认异步或人工合入。

外部托管默认断开。确认出网、数据驻留、隔离仓、专用身份和保护策略后，仅为守护进程设置以下变量。

| 变量 | 取值 |
| --- | --- |
| FORGECRUISE_VCS_PROJECT | 本机项目 ID |
| FORGECRUISE_VCS_PROVIDER | 与项目一致的 github、gitlab、bitbucket-cloud 或 bitbucket-dc |
| FORGECRUISE_VCS_REPOSITORY | owner/repo，GitLab 可含子组，DC 使用 PROJECT/slug |
| FORGECRUISE_VCS_ORIGIN | 仅 DC，HTTPS 根地址，可含端口 |
| FORGECRUISE_VCS_TOKEN | 兼容 REST Bearer 和 Git HTTPS 的短期令牌 |
| FORGECRUISE_VCS_WRITE | 仅显式设置为 1 才能推送隔离分支、新建变更、评论或执行受保护合入 |
| FORGECRUISE_VCS_WEBHOOK_SECRET | 可选 HMAC-SHA256 密钥。normalize 接受原始 body 字节、signature、event、delivery。未提供公网接收端。 |

Git 访问经私有 bare 中转库。读取基线会把提交对象导入源仓库。写入需要候选分支及 PR/MR、评论权限。检查权限应包括分支保护只读、评审、检查与状态读取。禁用管理员和绕过权限。工作进程不应继承这些变量。

GitHub.com 在 [分支保护探测](https://docs.github.com/en/rest/branches/branch-protection) 确认严格更新、非管理员写身份、管理员受限、过期批准清理及绑定 App 的必需检查时才尝试条件合入。验证前后规则摘要须一致。缺失权限、分页不全或规则不明会降级或阻断。未实现 Merge Queue、GHES 和自托管 GitLab。其他三家实现了发布、状态读取、摘要及人工合入后核对，未证明强制策略前不发自动合入，亦不创建异步合入任务。详情见 [GitLab](https://docs.gitlab.com/api/merge_requests/)、[Bitbucket Cloud](https://developer.atlassian.com/cloud/bitbucket/rest/api-group-pullrequests/) 与 [DC](https://developer.atlassian.com/server/bitbucket/rest/v814/api-group-pull-requests/)。

发布或合入中断后保留状态目录和同一账户配置。按意图查询，同名候选缺失、身份不符、历史不明或服务不可达均需先核查，禁止直接删除侧车重试。仅在远端变更显示已合入、提交可达、父提交符合预期且树摘要匹配后结单。请求使用条件缓存与限流退避。通知验签及去重仅提供重读提示。

运行 `pytest -q tests/test_vcs_local.py`。本地 Bare 和 HTTP 契约夹具覆盖 C01–C06 中的重放、抢跑、撤销、降级、断线与正常核对。202 和取消在本地模拟。外部 Git 传输及真实账号、套餐、实例版本、权限与竞态验收均未实测。
