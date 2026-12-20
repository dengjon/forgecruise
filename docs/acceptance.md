# 0.5 验收矩阵与已知边界

0.5 Alpha 保留 R01–R18、D1–D8 的编号。下表列出可运行的证据入口。**离线**表示合成输入、仿真或隔离的本地服务。**待实测**表示还需要外部账号、仓库规则、真实样本或独立发行物。两者不能互相替代。

| 阶段 | 需求与用例 | 实现 | 自动化及限制 |
| --- | --- | --- | --- |
| S0 | R01/T01、R02/T02 | planning、api、storage | test_t01_t02_t07_core_guards、test_api_and_sse、test_governance 覆盖版本冲突、双签、唯一 Run、独立身份和受保护授权 |
| S0 | R07/T07 | budget、scheduler、engine | test_l0_simulation、test_t01_t02_t07_core_guards 覆盖五维、重启和重复结算。真实模型计量粒度待实测 |
| S1 | R03/T03、R04/T04 | planning、scheduler | test_state_machine_and_propagation、test_governance、test_l1 覆盖依赖传播、菱形汇合及双槽运行 |
| S1 | R05/T05、R06/T06 | execution、delivery | test_execution、test_l1 覆盖真实 Git、Docker 隔离、冻结测试与独立审查。真实模型审查待实测 |
| S1 | R08/T08、R09/T09 | evidence、delivery、merging | test_failure_boundaries、test_governance、test_cli_contract 覆盖清单签名、损坏对象、退回重做与历史 |
| S1 | R11/T11 | engine、api/auth | test_state_machine_and_propagation、浏览器用例覆盖异常权限、旧租约及撤回 |
| S2 | R10/T10a、T10b | merging、vcs | test_vcs_local 覆盖本地 Bare 与托管 HTTP 夹具。外部 A/B 双档均待实测 |
| S2 | R12/T12、R14/T14 | delivery、merging、vcs、execution | test_failure_boundaries、test_governance、test_vcs_local 验证中断后重开数据库、发布查询、缺失合入树、重复回调与平台契约。真实平台待实测 |
| S3 | R17/T17 | cli、api、git_native、web | test_cli_contract、test_api_and_sse、test_invariants_and_storage、web/tests 覆盖 CLI、同步与三视图 |
| S4 | R13/T13 | operations、storage | test_operations 覆盖归档校验、暂停恢复、Pin 与 GC。Git 仓库须独立迁移 |
| S4 | R15/T15 | harness、l1 | test_governance、test_l1 验证策略审批、对照靶场、样本门槛及退化回退。真实七日观察待完成 |
| S4 | R18/T18 | tools、operations | test_upgrade、test_operations 覆盖冻结包、迁移和回滚。独立历史版本驱动实际后继版本待实测 |
| S5 | R16/T16 | execution、provider、storage/postgres | test_execution_antigravity、test_execution、test_postgres 覆盖协议、隔离与并发原型。真实跨执行器接续待实测 |

## 0.5 无人值守回归

运行 `python -m pytest -q tests/test_unattended.py tests/test_execution.py tests/test_vcs_local.py tests/test_api_and_sse.py`。断电用例会重新打开临时 SQLite 数据库。真实 Docker 靶场另由完整验证启用。

| 场景 | 通过条件 |
| --- | --- |
| CI 等待、检查重跑、进程重启 | 同一份证据只有一次发布、一次验收、一次成功合入。撤回、变更或签名损坏时不合入 |
| 两类依赖、聚合异常 | 关闭上游使下游退出等待，聚合处置覆盖每个成员，旧孤立阻塞能重新进入异常列表 |
| Git 与授权 | 真实补丁冲突可消耗修复预算重做，非法补丁和越权写入仍被拒绝 |
| 失败计量与恢复 | 失败调用按已知用量记账。重试用尽后熔断。用量不明或进程中断时预占保留且不重发 |
| 运维与统计 | 区分人工等待、调度停滞与外部等待。重复接受和共享异常按实际决策计数 |

## 本地验收

使用独立虚拟环境，按[执行说明](execution.md)准备测试镜像。Web 先生成类型，再执行测试。常规测试不需要平台账户。Docker 测试和独立 PostgreSQL 测试分别显式启用，未配置时 pytest 报告跳过。

```sh
python -m pip install -e '.[dev]'
ruff check .
ruff format --check .
forgecruise sim run --seed 42 --iterations 300 --json
FORGECRUISE_DOCKER_TEST=1 pytest -q
forgecruise sim l1 --json
(cd web && npm ci && npm run generate && npm test)
```

L0 失败报告给出迭代对应的子种子。使用 `forgecruise sim replay --seed "$SEED" --json` 复现单次事件顺序。L1 需要本地镜像和 Docker，使用独立临时仓库、SQLite WAL 和模拟开发行为，实际执行测试命令。CLI 的 `--json` 输出和 SSE 均适用于自动化。长连接日志按行输出 JSON。

## 角色与项目

- 实例管理员通过 `member issue` 绑定唯一 Git 身份。成员可在另一个终端用 `FORGECRUISE_TOKEN_FILE` 选择自己的凭据。`--actor` 仅核对已认证身份。角色在服务端生效。
- 轮换时使用 `member rotate`，指定原身份、角色和新的凭据文件路径。撤销使用 `member revoke`。不得将凭据、工作区状态或对象库放入源码仓库。
- 管理员只可在初始化时显式启用 Solo，批准还需附 `--solo`。团队默认验收人为批准人，可在冻结前指定其他非作者成员。
- 受保护文件变更必须在草稿 `approved_paths` 中逐一列明。管理员以 `approve "$REVISION" --grant-paths "$FILE"` 单独授权，再按正常流程批准。原冻结测试始终作为额外基线。
- 停机并核清预占后可执行 `forgecruise provider antigravity` 或 `forgecruise provider codex`。通过预检后新尝试使用新适配器。原尝试记录及证据保留。

## 实验

`harness propose` 生成待批的标准方案。只允许对照单槽与双槽的两种预审策略，受项目上限约束。批准后运行 `harness eval-l1 "$EXPERIMENT" --seed 42`。同种子两组黄金场景全部通过、首验率不降、修复轮数不增、正常交付场景耗时缩短才进入观察。耗时会受机器负载影响，报告保留原始值。

观察按风险组分组，不以纯仿真填充样本。确认七日内回归或至少三个新样本的平均修复次数超过基线 0.5 轮时回退。前后各至少十个合入样本完成观察、协调均值下降至少 20%、首验率和回归率达标后结项。使用 `harness report` 查询，管理员可执行 `harness rollback`。对外部模型费用另设供应商上限，事件流存在延迟。

## 发布前

按[托管验收计划](platforms.md)在指定隔离仓记录各平台规则、权限范围、最终树与拒绝原因，保留脱敏实测证据。暂停、降级或缺失凭据均不可标为真实通过。禁止在普通测试命令中自动使用外部账户或生产仓库。
