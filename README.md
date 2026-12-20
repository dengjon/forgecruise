# PlanFerry

开源、自托管、可迁移的方案驱动交付平台。团队协同制定并批准方案，Agent 按冻结快照隔离交付，工程师按原条款验收；执行中的方案锁定基线，下一份方案可并行讨论、修订与批准。

**技术基线**　Python 核心模块化单体（FastAPI + Pydantic）+ CLI 一等入口与轻量 TypeScript 严格三视图 Web UI + 本地 Git Worktree 隔离（可选 Docker 增强）+ SQLite (WAL) 默认存储（保留 PostgreSQL 扩展接口）+ 本地内容寻址对象库 + Codex CLI 首个真实执行器 + 一等离线替身（`SimAgent` / `LocalBareGitAdapter`），支持独立仓零外网自验证与 **N-1 驱动 N 受控自举**。

**文档状态**　架构与产品评审稿 0.3（`D1–D8` 全部锁定）。当前仓库为工程设计基准，产品代码按 [实施计划](docs/delivery.md#分阶段实施) 的 `S0–S5` 分阶段落地。开源许可：[MIT](LICENSE)。

## 核心文档索引

| 文档 | 核心覆盖范围 |
| --- | --- |
| [产品需求](docs/product.md) | 产品边界、角色权责、CLI 与严格三视图信息架构、`R01–R18` 需求基线、多维预算、Solo/自举模式与双层 Harness 验效 |
| [技术架构](docs/architecture.md) | 本地单机控制面拓扑、`M1–M8` 职责与接口、实体不变量、执行状态机与原子守卫、Worktree 四条防篡改硬契约、Codex CLI 协议、HTTP/SSE 与 CLI 命令面 |
| [Git 托管兼容方案](docs/platforms.md) | 第 0 环境本地 Bare 替身、GitHub 首发与四平台能力矩阵、Polling-first、M6 八方法契约、D8 两档合入策略与 `C01–C06` 故障注入 |
| [追踪矩阵与实施计划](docs/delivery.md) | `R01–R18` 到 `M*`/`T*`/`S*` 完整追踪矩阵、`L0–L2` 分层自测体系、N-1 驱动 N 受控自举规范、`S0–S5` 里程碑与 `D1–D8` 锁定决策 |

## 约束约定

- **已定**：已锁定的产品边界、`R01–R18` 验收基线与 `D1–D8` 架构决议。
- **建议**：默认阈值、实现细节与可配置策略参数。
- **实测留证**：所有外部托管平台与真实 Agent 集成能力须按 `S2`/`S5` 实测并留存规则快照与凭据范围，设计文档状态不代表已上线。
