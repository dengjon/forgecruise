# Linux 执行与隔离

真实执行、L1 离线回归、确定性验证和审查都需要本机 Linux Docker。L0 仿真使用虚拟时钟。守护进程以普通用户访问本机 Docker Unix 套接字，所需镜像必须已在本地，缺失时拒绝执行。Docker 权限敏感，只给受信任的控制面账户。构建时需要访问软件源，离线机器可预先导入组织审计过的兼容镜像。

```sh
docker build --target worker -t forgecruise-worker:local docker
export FORGECRUISE_IMAGE=forgecruise-worker:local
FORGECRUISE_DOCKER_TEST=1 pytest -q tests/test_execution.py tests/test_l1.py
```

验证镜像需包含 Python 3、项目依赖和全部冻结命令。按需扩展 worker 镜像，禁止挂载宿主依赖缓存、凭据、控制面状态和 Docker 套接字。生产使用经审查的不可变镜像 ID。每次运行解析并使用本地镜像 ID，拒绝隐式匿名卷。验证命令以 POSIX 参数分词后直接执行，每条都有新的只读工作区挂载和独立临时卷。需要可写缓存时将路径指定到 /tmp。请使用绝对路径指定受信任测试入口，避免依赖候选提供的同名可执行文件。

## 提供方

- offline 通过独立容器写入 src/forgecruise_delivery.json，内容为版本和条款。可设置 FORGECRUISE_OFFLINE_FILES 为文件名到文本的 JSON 对象用于合成测试。离线审查检查变更的 Python 文件语法。仅供离线测试，不能证明语义正确。
- codex 使用独立 CLI 镜像。启用前由管理员选择已验证版本，配置 FORGECRUISE_AGENT_IMAGE、FORGECRUISE_MODEL 和可选的 FORGECRUISE_REVIEW_MODEL。从密钥管理器注入 FORGECRUISE_OPENAI_API_KEY，仅控制面使用。不要把密钥写入方案、镜像或仓库。

```sh
docker build --target agents -t forgecruise-agents:local \
  --build-arg CODEX_VERSION="$CODEX_VERSION" \
  docker
```

Codex 容器禁用外部网络。容器内的回环 HTTP 服务通过标准流将 POST 交给控制面，控制面只允许 OpenAI Responses 接口。请求重建认证头，禁用重定向与环境代理。选择真实模型意味着提示、相关源代码与补丁可发送给所选供应商并发生费用。仓库本身须经过密钥扫描。模型输出和项目内容均按不可信输入处理。仅收到 CLI 的结构化用量事件后才有准确 Token 计量，因此服务端仍应配置硬配额。无用量、无有效审查结论、超时均不可放行。FORGECRUISE_SILENCE_MS 默认 120000。

## Antigravity CLI

第二提供方使用 antigravity，命令为 agy。提供包含经审核的 agy 和 Python 3 的 FORGECRUISE_AGENT_IMAGE 即可检查 CLI 版本。适配器使用 --sandbox、--disable-slash-commands 和 --output-format stream-json，开发采用 accept-edits，规划与审查采用 plan。按 conversation_id 检查会话一致性，仅对最终结果中的 usage.total_tokens 记账。

[Antigravity 官方无界面执行文档](https://antigravity.google/docs/cli/headless/)要求事先缓存登录凭据。不导入宿主登录状态。真实执行只支持管理员专门配置的以下资源，任一缺失或校验失败即停止。测试和 Codex 容器不能访问这些资源。

- FORGECRUISE_AGY_AUTH_VOLUME 指向管理员预置的专用 Docker 卷。要求 local 驱动、无挂载选项、标签 net.forgecruise.purpose=agy-auth。以只读方式挂载到 /run/agy-auth，设置 XDG_DATA_HOME 和 FORGECRUISE_AGY_AUTH_DIR。镜像必须提供能从该目录读取专用凭据的 agy 或受信任的密钥环启动程序。禁止内置凭据、完整个人配置或会话。登录和轮换由管理员在独立环境完成。
- FORGECRUISE_AGY_NETWORK 指向专用 IPv4 Docker 内部 bridge，要求 Internal 开启、gateway_mode_ipv4 为 isolated、标签 net.forgecruise.purpose=agy-egress。启动前网络只允许一个代理端点。为避免并行容器进入同一隔离域，应为该配置选用单槽。
- FORGECRUISE_AGY_PROXY 使用 http://代理IPv4地址:端口，地址必须匹配网络中唯一的代理。代理须由管理员配置为仅放行供应商模型与登录服务，拒绝其他目的地和私网转发。控制面能检查网络拓扑与配置，无法替代对代理访问策略的审计。禁止同时接入其他服务。

预检只检查资源和 CLI 版本，不能证明实际登录、模型调用或代理规则有效。认证失败、未收到有效结果时执行失败，不切换供应商。

## 工作区与证据

每个节点创建独立的临时 Git 仓库和 detached worktree，仅共享 Git 对象目录。控制面删除工作区中的 .git 指针后才挂载文件。宿主 Git 禁止 hooks、网络协议、凭据助手和文件系统监视器，不继承用户 Git 配置。拒绝符号链接、子模块、硬链接、特殊文件、常见凭据路径、二进制补丁及超过 8 MiB 的文件或补丁。控制面校验实际变更集，再写入候选提交对象，不移动项目分支。

M4 重新应用补丁，核对摘要、父提交和树。批准精确受保护路径变更后，先恢复这些路径至基线并运行全部命令，再对完整候选执行全部命令，两轮都必须成功。独立审查另起只读工作区和会话。每次使用新的网络命名空间、只读根、独立临时文件系统、非 root 身份，限制 CPU、内存及进程数。

agent.preflight() 检查镜像、挂载、网络及身份。agent.cleanup_orphans() 仅能在独占实例锁后、开始调度前调用，只清理带同一状态目录标签并符合生成名称的容器。守护进程崩溃后需核对在途计量和临时工作区，禁止在工作进程尚存时自动复用。
