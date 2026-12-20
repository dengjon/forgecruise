# 云端开发、验证与发布

## Codex Web

在云环境中连接有仓库访问权的 GitHub 账号，选择此仓库和开发分支。使用 Linux x86_64、CPython 3.12、Node.js 22 和 Git。在配置阶段允许访问 Python、npm 与 Playwright 安装源，运行以下命令并保存环境。日常开发不需要模型密钥和 Git 托管令牌。

```bash
bash tools/setup-cloud.sh
bash tools/verify.sh cloud
```

默认创建并复用仓库根目录的 `.venv`。新终端运行 `source .venv/bin/activate`。设置 `PYTHON` 可选定解释器，`FORGECRUISE_VENV` 可指定独立的虚拟环境。锁文件变更后重新运行初始化。浏览器默认安装 Chromium。系统缺少共享库且环境允许安装时，在初始化前设置 `FORGECRUISE_BROWSER=with-deps`。已有兼容浏览器时可设置 `FORGECRUISE_BROWSER=skip` 和 `CHROMIUM_PATH`。不具备浏览器运行条件时可单独执行 Python 测试和 `(cd web && npm run build)`，并在任务报告中列明未执行项。

云端验证主动取消 Docker 与 PostgreSQL 的测试开关，避免接触已有服务。包含 Ruff、300 次仿真、普通 pytest、类型同步、前端构建和 Chromium 回归。浏览器使用回环测试服务。业务执行器仍然遵守 [Docker 隔离要求](execution.md)。

## GitHub Actions

推送、PR 和 Actions → Offline checks → Run workflow 均可触发 `verify`。工作流在临时 runner 上创建独立 PostgreSQL 16 服务，使用动态端口，构建 worker，在设置 `FORGECRUISE_DOCKER_TEST=1` 的情况下执行完整验证。任何 pytest 跳过项均使完整验证失败。无需配置数据库仓库密钥。本地复现使用专属测试数据库，账户须能创建和删除临时 schema。

```bash
docker build --target worker -t forgecruise-worker:local docker
FORGECRUISE_TEST_POSTGRES_DSN="$TEST_DSN" bash tools/verify.sh full
```

PR 在只读权限下比较合并候选和目标提交，检查空白问题、疑似凭据及隔离、权限、发布等敏感改动，生成文件注释与检查摘要。Ruff 执行静态安全规则。规则审查不能代替人工签字。需要 Codex 模型审查时，在有权限的 Codex 账号中为该仓库启用自动审查并确认用量策略。仓库中的 AGENTS.md 提供审查重点。

### 分支保护

`.github/master-protection.json` 是供支持该功能的仓库使用的模板。文件本身不会启用 GitHub 设置。管理员应先核对现有规则和检查名称，仅在没有既有规则时按模板配置。已有规则请逐项合并，避免覆盖额外要求。

模板要求 PR、最新基线、成功的 `verify` 检查、解决所有讨论，禁止强推和删除，对管理员生效。单人维护默认不要求其他人批准。加入第二位独立审查者后建议至少一次有效批准。此模板不授予 ForgeCruise 自动合入权限。保护功能不可用期间，直接推送无法由 Actions 事前拦截，请通过 PR 检查后再合入。

## 依赖与发行物

`requirements/dev.txt` 锁定开发、测试、构建及 PostgreSQL 依赖，`requirements/release.txt` 锁定离线发行运行依赖和验证工具，`docker/worker.txt` 独立锁定 worker 测试依赖。更新声明后使用 uv 0.14.0 运行 `python tools/lock-deps.py`，审查版本与散列差异。锁文件适用 Linux x86_64 与 Python 3.12。其他平台仍可按 pyproject.toml 从源码安装。Web 使用 npm ci 和已提交的 lockfile。

完整验证后自动构建 Wheel 和 Linux 离线包，上传到本次运行的 `distribution`，保留 14 天。手动构建时先编译 Web，选择空输出目录。

```bash
source .venv/bin/activate
(cd web && npm run build)
python tools/build-dist.py --out dist
(cd dist && sha256sum -c SHA256SUMS)
```

Wheel 包含三视图静态资源，使用 `python -m pip install dist/*.whl` 安装。离线包含独立启动器、运行依赖和验证基线。请按[运维指南](operations.md)验证并使用冻结发行目录。发布归档的 SHA-256 与解包后发行目录摘要用途不同。

## 发布条件

仅在推送与项目版本精确匹配的 `v<版本>` 标签且提交位于默认分支历史、所有验证通过时，独立发布任务才会获得 GitHub Releases 与 GHCR 写权限。普通分支、PR 和手动运行均不会发布。预发行标签使用 GitHub 预发行标记。首次使用前核对组织对 Actions、Packages 的授权和包可见性，建议为版本标签配置独立保护。

发布任务复用实测过的两个镜像，使用版本标签，不移动 latest。GitHub Release 附带发行物、镜像摘要和校验清单。

- `ghcr.io/<owner>/<repo>-worker:<tag>` 供 Linux 守护进程运行隔离任务。
- `ghcr.io/<owner>/<repo>-cli:<tag>` 提供 CLI 与离线仿真，可运行 `sim run --iterations 5 --json`。实际控制面和完整 Docker 验证建议在 Linux 宿主机上使用发行包。不要向 CLI 容器挂载宿主 Docker 套接字。

版本发布不会部署生产服务，也不会发布到 PyPI。不要为测试构建创建版本标签。
