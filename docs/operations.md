# 离线维护

所有维护命令使用与守护进程相同的独占锁。先停止守护进程，再用实例所有者运行。通过 `--state-dir` 选择实例，目录须为 0700。以下命令的环境变量由操作者设置。

## 从 PlanFerry 迁移

首次切换前，先用旧版排空任务、核对远端结果、停止守护进程并备份状态目录和独立 Git 仓库。保留原目录和签名密钥。旧冻结包的升级脚本绑定旧包名，跨名称切换请使用独立环境安装 ForgeCruise，后续同名版本再使用下文的自升级流程。

1. 将 Python 导入、服务启动命令和自动化脚本中的 `planferry` 改为 `forgecruise`。环境变量前缀改用 `FORGECRUISE_`。重新核对托管写权限和凭据。可选的身份校验头改为 `X-ForgeCruise-Actor` 和 `X-ForgeCruise-Role`。
2. 新实例默认使用 `~/.local/state/forgecruise/forgecruise.db`。沿用旧实例时，将 `FORGECRUISE_STATE_DIR` 指向原目录（旧默认值为 `~/.local/state/planferry`），无需重新初始化。系统直接打开原有的 `planferry.db`，若两种库名同时存在则停止。旧版备份也可恢复到空目录，恢复后使用新库名。
3. 新项目使用 `.forgecruise/plans/`。已有项目沿用数据库记录的 `.planferry/plans/`，冻结新方案时同时保护两个目录。原有证据保留版本 1 的签名格式。
4. 按[执行环境](execution.md)重新构建镜像或显式配置镜像名，更新 Antigravity 专用资源的标签。检查新候选分支前缀 `forgecruise/` 的权限，再运行 `forgecruise doctor --json` 和 `forgecruise daemon --check-only`。

## 备份与恢复

先排空执行队列，完成或关闭所有运行，完成远端对账。备份拒绝未终结运行、未结清预占、待发布候选和未终结合入意图。

```sh
forgecruise --state-dir "$SOURCE" backup "$ARCHIVE" --json
forgecruise --state-dir "$DESTINATION" restore "$ARCHIVE" --sha256 "$CHECKSUM" --json
```

独立保存备份输出中的完整 `sha256:…` 校验值。仅导入可信来源并核对预期值。校验值只用于完整性检查。归档含当前 schema 的 SQLite 快照、配置白名单、已引用对象和摘要清单，采用 0600 权限，没有加密。包含源码补丁和评审记录，按源仓库保密等级保管。归档在内存构建，适用于小规模单机实例。

导出移除成员及凭据校验值，压实数据库，排除密钥文件、Git 仓库、侧车和工作目录，扫描常见令牌、私钥、当前配置密钥。任意文本和二进制中的未知敏感内容仍须单独审查。密钥应由部署环境重新提供。

恢复目标必须为空。恢复检查压缩包摘要、条目清单、对象地址、SQLite 完整性、外键、schema 和证据包摘要。成功后写入 `paused`，未重新注册管理员前守护进程拒绝启动。先在配置记录的同一路径独立恢复 Git 仓库和目标分支，核对其他分支历史。local-bare 的合入只在独立 bare 仓库上推进，迁移时应从该仓库取得最新目标历史。托管认证见 [VCS 接入](vcs.md)。

```sh
forgecruise --state-dir "$DESTINATION" resume --confirm-project "$PROJECT" \
  --expect-head "$TARGET_SHA" --admin "$ADMIN" --git-identity "$IDENTITY" --json
```

恢复派发前再次检查证据、项目、默认目标 HEAD 和上次默认目标合入提交的祖先关系。新管理员凭据写入 `admin.token`，需重新注册其他成员。历史签名保留为审计记录，新实例使用新签名密钥。此流程面向实际 Git 仓库，内存仿真环境应直接重建。

## 留存与告警

- `forgecruise pin RUN_ID` 保留运行引用的对象。加 `--remove` 取消。已清除对象不能重新 Pin。
- `forgecruise gc` 保留所有活动运行、待对账运行、Pin、最近 N 次和保留期内的运行。默认 N 为 50，保留期 90 天。共享对象在最后一个保留引用消失后开始计算宽限，至少 7 天后再次执行才删除。数据库保留摘要和删除时间。
- 在线检查使用 `GET /healthz`。字段与阈值见[运行进度与恢复](unattended.md)。
- `forgecruise monitor --json` 检查运行停滞、数据库、管理员、90 天凭据轮换提醒、未解异常、未知合入和未收回的预占及发布记录。有告警时退出码为 5。由部署方在停机维护窗口调用。

## 受控升级

### 准备发行目录

用旧版与候选版各自经审查的源码、已构建的 `web/dist` 和独立依赖目录生成两个发行目录。依赖目录必须按目标解释器与平台准备，包含 pyproject 声明的运行依赖、pytest 及传递依赖。可在离线环境中按部署方审核的哈希锁文件和本地 wheel 库准备依赖。不要传入包含其他项目、凭据、符号链接或可编辑安装的工作目录。

```sh
python3 -m pip install --no-index --find-links "$WHEELS" --require-hashes \
  -r "$LOCK" --target "$VENDOR"
python3 tools/package_release.py "$RELEASE" --vendor "$VENDOR"
"$RELEASE/bin/forgecruise" self-host digest "$RELEASE"
```

新建的发行目录只读，包含 `bin/forgecruise` 和 `bin/verify-upgrade`。启动器使用隔离 Python 和包内源码及依赖，不读取用户 site-packages。目标环境的系统 Python 需满足 pyproject 版本要求并兼容 wheel。将摘要交由独立审批。部署时，状态目录下的 `active` 链接须指向冻结旧版。通过 `active/bin/forgecruise` 启动服务。控制面与构建工作区使用分离的操作系统身份和权限，不允许开发任务修改控制面。

### 晋升与回退

先排空队列、停止守护进程并确认本地 Docker 运行环境和默认离线工作镜像就绪。不要在仍需执行远端写入时升级。

```sh
"$STATE/active/bin/forgecruise" --state-dir "$STATE" self-host promote "$RELEASE" \
  --sha256 "$APPROVED_DIGEST"
```

旧版钩子依次接收候选发行路径及只含 SQLite 副本与配置的临时目录。两个独立测试进程均加载候选版。第一个进程运行旧版锁定的 L0、L1 测试，跳过或预期失败也会阻断。第二个进程运行候选版完整测试目录。两个进程使用独立临时目录、HOME 和受限变量，强制启用 Docker 测试。迁移进程在副本上连续两次应用候选 schema，检查版本连续性、SQLite 完整性、外键及原有列的逐表有序内容摘要。只允许兼容性增量迁移，改写历史数据需要单独评审和演练。

升级保留旧库与发行摘要，切换链接后在临时状态运行 doctor 和 sim l1，成功后安装已验证的数据库。失败自动回退并归档现场。若要手动恢复旧版，执行以下命令。

```sh
"$STATE/active/bin/forgecruise" --state-dir "$STATE" self-host rollback
```

中断时检查 `paused` 标记及 `rollback` 检查点。如果成员或事件有变化，先人工对账，避免撤销有效操作或恢复已撤销权限。下一次升级前妥善归档旧检查点。

脚本用于已审批的可信发行物，不提供同一系统用户之间的强制文件访问隔离。部署方仍须隔离构建、验收和生产权限并保护 Docker 访问。包级测试用合成发行夹具覆盖锁定基线失败、候选新增测试失败、破坏性迁移及正常升级。同一源码的两个独立冻结包已完成 Docker 晋升和回退演练。历史 N-1 实例驱动实际后继版本仍待验证。

## PostgreSQL 兼容性原型

默认继续使用 SQLite。独立原型 `forgecruise.storage.postgres.PostgresPrototype` 通过可选的 psycopg 3 连接，未接入守护进程，也未覆盖完整仓储。试验只使用隔离数据库。每个并发工作进程使用独立连接，在派发前执行一次 `initialize()`。

- `claim` 对租约代数做条件更新，初次领取使用代数 0。带租约写事件会复核属主与代数。
- `run_once` 先预占项目、操作者、操作和幂等键，回调仅允许本事务内数据库操作。同请求回放旧结果，摘要冲突拒绝。远端调用须另行使用持久化意图。
- `append_event` 在同一事务锁定全局游标并写事件，避免读者跳过尚未提交的较早事件。全局锁限制吞吐，需要在团队负载下评估。

运行 `pytest -q tests/test_postgres.py`。默认用本地 SQLite 运行可移植 SQL 契约，未模拟 PostgreSQL 行锁。仅在已授权的专用测试库安装 psycopg 3 并从环境注入 `FORGECRUISE_TEST_POSTGRES_DSN` 后执行真实并发测试。测试会为每例创建随机 schema 并在结束后清除该 schema。可选驱动可通过 Python 包的 `postgres` 依赖组安装。原型已通过临时独立 PostgreSQL 实例的并发契约测试。生产切换还需完整仓储、维护互斥、对象库共享、预算与租约联合事务、迁移恢复及压力验收。
