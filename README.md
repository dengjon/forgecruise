# ForgeCruise

ForgeCruise 是一个自托管的自主软件工程平台。工程师先定义方案、验收标准和执行边界。方案批准后，ForgeCruise 自动拆分任务，在隔离工作区编写代码、独立审查、构建和测试，并在预算内修复问题。工程师在合入前按条款验收，遇到需要授权或判断的异常时介入。系统检查仓库原生合入条件，并核对最终合入的代码。

**0.5 Alpha** 提供 Python 控制面、CLI、TypeScript 三视图、SQLite WAL、内容寻址对象库、Docker 工作区和离线靶场。真实执行器为 Codex CLI 和 Antigravity CLI。外部托管默认断开。开发和契约测试状态见[验收矩阵](docs/acceptance.md)。

**0.5 的无人值守流程**会在验收后等待 CI 和仓库审批，条件满足后自动继续。临时故障在预算内重试，真实 Git 冲突回到修复环节。运行 `forgecruise status --json` 可查看每项任务的下一步和停滞告警。升级前请阅读[恢复、计量与升级说明](docs/unattended.md)。

从 PlanFerry 升级的用户请先阅读[更名与迁移说明](docs/operations.md#从-planferry-迁移)。

## 云端开发

Codex Web 连接仓库后，运行 `bash tools/setup-cloud.sh` 初始化，再执行 `bash tools/verify.sh cloud`。GitHub Actions 在推送、PR 和手动触发时运行含 Docker、PostgreSQL 的完整检查并构建发行物。详见[云环境、PR 审查与发布](docs/cloud.md)。

## 从源码启动

使用 Python 3.11 或更新版本、Git 和已具备 Docker 权限的普通 Linux 用户。先在独立虚拟环境中安装，以下命令从源码根目录运行。构建依赖和镜像需要软件源，离线部署可预先准备依赖和镜像。

```sh
python3 -m venv .venv
. .venv/bin/activate
python -m pip install -e '.[dev]'
forgecruise sim run --iterations 120 --seed 42 --json
docker build --target worker -t forgecruise-worker:local docker
forgecruise sim l1 --json
(cd web && npm ci && npm run build)
```

选择一个已有提交的测试仓库，将 `REPO` 设为仓库路径，`STATE` 设为仓库外独立、私有的状态目录，`BRANCH` 设为已存在的目标分支。每个实例管理一个项目。

```sh
export FORGECRUISE_STATE_DIR="$STATE"
forgecruise init --repo-path "$REPO" --default-branch "$BRANCH" --project-id demo --admin alice --git-identity alice
forgecruise doctor --json
forgecruise daemon
```

新终端使用同一实例配置。管理员为第二人签发独立凭据，`PEER_FILE` 应为仓库外尚不存在的私有文件。通过受控方式交付给成员。成员使用自己的 `FORGECRUISE_TOKEN_FILE`，无需读取服务端状态目录。

```sh
forgecruise member issue bob --git-identity bob --output "$PEER_FILE"
forgecruise plan new example --title "交付示例" --acceptor bob --target-branch "$BRANCH"
forgecruise plan freeze example
FORGECRUISE_TOKEN_FILE="$PEER_FILE" forgecruise approve example@r1
forgecruise status --watch
```

默认 `local-bare` 仅更新实例内独立的 Git 仓。默认 `offline` 执行器产生合成变更，验证镜像需包含方案所要求的命令和项目依赖。仅需演示界面时，可在独立新实例初始化时指定 `--adapter simulation`，其模拟远端仅在进程内有效。单人演练须在初始化时指定 `--allow-solo` 并在批准时显式指定 `--solo`。使用 Web 时访问 [本地工作台](http://127.0.0.1:8787/)，使用个人令牌登录。

## 使用与设计

| 文档 | 内容 |
| --- | --- |
| [执行环境](docs/execution.md) | Docker、离线任务、Codex CLI、Antigravity CLI 与网络边界 |
| [托管配置](docs/vcs.md) | 本地 Bare、GitHub、GitLab、Bitbucket Cloud 和 Data Center |
| [Web 工作台](docs/web.md) | 三视图、类型生成、键盘与浏览器回归 |
| [维护和升级](docs/operations.md) | 备份、留存、恢复、冻结发行、升级与回滚 |
| [产品需求](docs/product.md) · [技术架构](docs/architecture.md) | 角色、R01–R18、M1–M8 及接口 |
| [托管兼容](docs/platforms.md) · [实施计划](docs/delivery.md) | D1–D8、C01–C06、S0–S5 和分层验证 |

[MIT 许可证](LICENSE) · [来源说明](PROVENANCE.md)
