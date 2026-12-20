import { useEffect, useState } from "react";
import {
  Plus,
  Pencil,
  GitCompareArrows,
  MessagesSquare,
  Workflow,
  Send,
  ShieldCheck,
  ArrowLeftRight,
} from "lucide-react";
import { id, json, useData, useSession } from "./api";
import {
  Empty,
  Problem,
  Action,
  Modal,
  date,
  required,
  short,
  Status,
} from "./shared";
import {
  type Plan,
  type Revision,
  type Comment,
  type Draft,
  type Run,
  limits,
} from "./types";
import { Editor, lists, budgetFields } from "./editor";

const fields: Record<keyof Draft, string> = {
  title: "标题",
  summary: "目标",
  clauses: "条款",
  dependencies: "依赖",
  target_branch: "目标分支",
  designated_acceptor: "指定验收人",
  verifier_version: "验证器",
  policy_version: "策略",
  budget_limits: "预算",
  ...lists,
};
function Changes({ base, next }: { base?: Revision; next: Draft }) {
  const changed = (Object.keys(fields) as (keyof Draft)[]).filter(
    (k) => json(base?.[k]) !== json(next[k]),
  );
  return (
    <>
      <p>
        {base ? "相对 " + base.revision_id : "首次提交"} · {changed.length}{" "}
        项变化
      </p>
      {changed.map((k) => (
        <details key={k}>
          <summary>{fields[k]}</summary>
          {base && <pre className="minus">− {json(base[k])}</pre>}
          <pre className="plus">+ {json(next[k])}</pre>
        </details>
      ))}
    </>
  );
}
function Impact({
  root,
  revisions,
  runs,
  draft,
}: {
  root: string | null;
  revisions: Revision[];
  runs: Run[];
  draft: Draft;
}) {
  const paths: string[][] = root ? [[root]] : [];
  const seen = new Set([root]);
  for (const path of paths) {
    for (const r of revisions) {
      if (
        !seen.has(r.revision_id) &&
        r.status === "Approved" &&
        r.dependencies.some((d) => d.upstream_revision_id === path.at(-1))
      ) {
        seen.add(r.revision_id);
        paths.push([...path, r.revision_id]);
      }
    }
  }
  const usage = runs.find((r) => r.revision_id === root)?.budget_usage;
  return (
    <>
      <h3>预计受影响下游</h3>
      {paths.length > 1 ? (
        paths.slice(1).map((p) => <p key={p.at(-1)}>{p.join(" → ")}</p>)
      ) : (
        <p>暂无关联的已批准版本</p>
      )}
      <h3>预算估计</h3>
      <p>
        按上限估算，最多使用 {draft.budget_limits.max_tokens.toLocaleString()}{" "}
        Token，累计 {draft.budget_limits.max_total_wall_ms / 1000} 秒，修复{" "}
        {draft.budget_limits.max_repair_rounds} 轮。
      </p>
      {usage && (
        <p>
          替代后继承已消耗的 {usage.total_tokens} Token、{usage.total_wall_ms}{" "}
          ms 和 {usage.repair_rounds_used} 轮修复。
        </p>
      )}
    </>
  );
}

function ReviewPanel({
  plan,
  revisions,
  runs,
  edit,
}: {
  plan: Plan;
  revisions: Revision[];
  runs: Run[];
  edit: () => void;
}) {
  const { api, actor, project } = useSession();
  const path = "/plans/" + id(plan.plan_id);
  const comments = useData<Comment[]>(path + "/comments");
  const history = revisions
    .filter((r) => r.plan_id === plan.plan_id)
    .sort((a, b) => b.seq - a.seq);
  const [selected, select] = useState("");
  const revision = history.find((r) => r.revision_id === selected);
  const draft = revision ?? plan.draft;
  const base = history.find((r) => !revision || r.seq < revision.seq);
  const [modal, setModal] = useState("");
  const close = () => setModal("");
  const [supersede, setSupersede] = useState(false);
  const [solo, setSolo] = useState(false);
  const blocker = comments.data?.filter(
    (c) => c.blocking && !c.resolved,
  ).length;
  const canSolo =
    project.solo_mode_allowed && ["admin", "solo"].includes(actor.role);
  const self = actor.actor_id === revision?.author;
  async function post(url: string, data: unknown, match: string) {
    await api.write(url, data, match);
    close();
  }
  return (
    <article className="card">
      <div className="row spread">
        <div className="row">
          <code>{plan.plan_id}</code>
          {revision ? (
            <Status value={revision.status} />
          ) : (
            <span className="badge">草稿 v{plan.version}</span>
          )}
        </div>
        <select
          aria-label="切换方案版本"
          value={selected}
          onChange={(e) => select(e.target.value)}
        >
          <option value="">草稿 v{plan.version}</option>
          {history.map((r) => (
            <option key={r.revision_id} value={r.revision_id}>
              {r.revision_id} · {r.author}
            </option>
          ))}
        </select>
      </div>
      <h2>{draft.title}</h2>
      <p>
        {revision?.author ?? plan.author} · {draft.target_branch} · 验收人{" "}
        {draft.designated_acceptor || "未指定"} · {date(plan.updated_at)}
      </p>
      <div className="row actions">
        {!revision && (
          <>
            <button onClick={edit}>
              <Pencil />
              编辑草稿
            </button>
            <button onClick={() => setModal("同步方案")}>
              <ArrowLeftRight />
              Git 同步
            </button>
          </>
        )}
        <button onClick={() => setModal("版本差异")}>
          <GitCompareArrows />
          版本差异
        </button>
        {!revision && (
          <button
            className="primary"
            onClick={() => {
              setSupersede(false);
              setModal("提交前预览");
            }}
          >
            <Send />
            提交评审
          </button>
        )}
        {revision?.status === "Proposed" && (
          <>
            {actor.role === "admin" && !!revision.approved_paths.length && (
              <button onClick={() => setModal("授权受保护路径")}>
                授权路径
              </button>
            )}
            <button
              className="primary"
              disabled={!!blocker || !comments.data || (self && !canSolo)}
              onClick={() => {
                setSolo(false);
                setModal("批准方案");
              }}
            >
              <ShieldCheck />
              批准方案
            </button>
            {self && !canSolo && (
              <span className="muted">团队模式禁止自批</span>
            )}
          </>
        )}
      </div>
      {!revision && history[0]?.status === "Proposed" && (
        <button className="link" onClick={() => select(history[0].revision_id)}>
          查看待批准版本 {history[0].revision_id} →
        </button>
      )}
      {!!blocker && (
        <div className="warning">仍有 {blocker} 条阻断评论待解决</div>
      )}
      <h3>目标</h3>
      <p>{draft.summary || "未填写"}</p>
      <h3>验收条款 · {draft.clauses.length}</h3>
      {draft.clauses.map((c) => (
        <div className="subcard" key={c.clause_id}>
          <strong>
            <code>{c.clause_id}</code> {c.title}
          </strong>
          <p>{c.description}</p>
          {c.acceptance_criteria.map((line, i) => (
            <div key={i}>✓ {line}</div>
          ))}
          {c.examples.map((line, i) => (
            <p key={i}>样例 · {line}</p>
          ))}
        </div>
      ))}
      <div className="grid">
        {(Object.keys(lists) as (keyof typeof lists)[]).map((k) => (
          <div key={k}>
            <h3>{lists[k]}</h3>
            <p>{draft[k].join("\n") || "无"}</p>
          </div>
        ))}
      </div>
      <h3>上游依赖</h3>
      {draft.dependencies.length ? (
        draft.dependencies.map((d) => (
          <p key={d.upstream_revision_id}>
            {d.kind === "contract" ? "契约" : "先合入"} ·{" "}
            {d.upstream_revision_id} · <code>{d.contract_digest}</code>
          </p>
        ))
      ) : (
        <p>无</p>
      )}
      <details>
        <summary>预算与版本信息</summary>
        {budgetFields.map((key) => (
          <p key={key}>
            {limits[key]} · {draft.budget_limits[key] ?? "未设置"}
          </p>
        ))}
        <p>
          验证器 {draft.verifier_version} · 策略 {draft.policy_version}
        </p>
        {revision && <code>{revision.content_digest}</code>}
      </details>
      <h3>条款评论</h3>
      <Problem error={comments.error} />
      {comments.data?.map((c) => (
        <div className="subcard" key={c.comment_id}>
          <div className="row">
            <strong>{c.author}</strong>
            <code title={c.clause_digest}>
              {c.clause_id} · {short(c.clause_digest)}
            </code>
            {c.resolved ? (
              <span className="badge">已由 {c.resolved_by} 解决</span>
            ) : c.blocking ? (
              <span className="badge red">阻断</span>
            ) : null}
          </div>
          <p>{c.body}</p>
          {!c.resolved &&
            (c.author === actor.actor_id || actor.role === "admin") && (
              <Action
                text="标记解决"
                submit={() =>
                  api.write(
                    "/comments/" + id(c.comment_id) + "/resolve",
                    {},
                    c.clause_digest,
                  )
                }
              />
            )}
        </div>
      ))}
      {!revision && !!draft.clauses.length && (
        <button onClick={() => setModal("添加条款评论")}>评论当前草稿</button>
      )}
      {modal && (
        <Modal name={modal} close={close}>
          {modal === "添加条款评论" && (
            <Action
              text="发布评论"
              submit={(data) =>
                post(
                  path + "/comments",
                  {
                    clause_id: required(data, "clause"),
                    body: required(data, "body"),
                    blocking: data.has("blocking"),
                  },
                  plan.etag,
                )
              }
            >
              <label>
                条款
                <select name="clause">
                  {draft.clauses.map((c) => (
                    <option key={c.clause_id} value={c.clause_id}>
                      {c.clause_id} · {c.title}
                    </option>
                  ))}
                </select>
              </label>
              <label>
                评论
                <textarea required name="body" />
              </label>
              <label>
                <input type="checkbox" name="blocking" />
                阻断批准
              </label>
            </Action>
          )}
          {modal === "同步方案" && (
            <Action
              text="执行同步"
              submit={(data) =>
                post(
                  path + "/sync",
                  {
                    path: required(data, "path"),
                    direction: required(data, "direction"),
                    project_id: project.project_id,
                  },
                  plan.etag,
                )
              }
            >
              <label>
                仓库相对路径
                <input
                  name="path"
                  required
                  defaultValue={
                    (project.sync_dir || ".forgecruise/plans") +
                    "/" +
                    plan.plan_id +
                    ".yaml"
                  }
                />
              </label>
              <label>
                同步方向
                <select name="direction">
                  <option value="export">导出草稿到文件</option>
                  <option value="import">从文件导入草稿</option>
                </select>
              </label>
            </Action>
          )}
          {modal === "版本差异" && <Changes base={base} next={draft} />}
          {modal === "提交前预览" && (
            <Action
              text="确认提交"
              submit={async () => {
                const r = await api.write<Revision>(
                  path + "/revisions",
                  {
                    supersedes_revision_id: supersede
                      ? plan.active_revision_id
                      : null,
                  },
                  plan.etag,
                );
                select(r.revision_id);
                close();
              }}
            >
              <Changes base={base} next={draft} />
              {plan.active_revision_id && (
                <label>
                  <input
                    type="checkbox"
                    checked={supersede}
                    onChange={(e) => setSupersede(e.target.checked)}
                  />
                  批准后替代 {plan.active_revision_id}
                </label>
              )}
              <Impact
                root={supersede ? plan.active_revision_id : null}
                revisions={revisions}
                runs={runs}
                draft={draft}
              />
            </Action>
          )}
          {revision && (modal === "批准方案" || modal === "授权受保护路径") && (
            <Action
              text={modal === "批准方案" ? "确认批准并启动" : "确认授权"}
              disabled={modal === "批准方案" && ((self && !solo) || !!blocker)}
              submit={() =>
                modal === "批准方案"
                  ? post(
                      "/revisions/" + id(revision.revision_id) + "/approve",
                      {
                        expected_digest: revision.content_digest,
                        solo_mode: solo,
                        supersedes_revision_id: revision.supersedes_revision_id,
                      },
                      revision.content_digest,
                    )
                  : post(
                      "/revisions/" + id(revision.revision_id) + "/paths",
                      { paths: revision.approved_paths },
                      revision.content_digest,
                    )
              }
            >
              <h3>待冻结摘要 · {revision.revision_id}</h3>
              <code>{revision.content_digest}</code>
              <p>目标分支 · {revision.target_branch}</p>
              <h3>受保护路径</h3>
              <pre>{revision.protected_paths.join("\n") || "无"}</pre>
              <h3>精确变更申请</h3>
              <pre>{revision.approved_paths.join("\n") || "无"}</pre>
              {modal === "批准方案" && (
                <>
                  <p>
                    {revision.supersedes_revision_id
                      ? "将替代 " + revision.supersedes_revision_id
                      : "不替代其他版本"}
                  </p>
                  <Impact
                    root={revision.supersedes_revision_id}
                    revisions={revisions}
                    runs={runs}
                    draft={draft}
                  />
                  {canSolo && (
                    <label>
                      <input
                        type="checkbox"
                        checked={solo}
                        onChange={(e) => setSolo(e.target.checked)}
                      />
                      启用单人模式，记录 solo_mode=true
                    </label>
                  )}
                </>
              )}
            </Action>
          )}
        </Modal>
      )}
    </article>
  );
}

export function Review() {
  const { api, tick } = useSession();
  const plans = useData<Plan[]>("/plans"),
    runs = useData<Run[]>("/runs");
  const [revisions, setRevisions] = useState<Revision[]>([]),
    [error, setError] = useState<unknown>();
  const planIds = json(plans.data?.map((p) => p.plan_id) ?? []);
  useEffect(() => {
    const controller = new AbortController();
    const ids: string[] = JSON.parse(planIds);
    Promise.all(
      ids.map((pid) =>
        api.get<Revision[]>(
          "/plans/" + id(pid) + "/revisions",
          controller.signal,
        ),
      ),
    ).then(
      (result) => {
        if (!controller.signal.aborted) {
          setRevisions(result.flat());
          setError(undefined);
        }
      },
      (err) => {
        if (!controller.signal.aborted) setError(err);
      },
    );
    return () => controller.abort();
  }, [api, planIds, tick]);
  const [selected, setSelected] = useState("");
  const [editing, edit] = useState<Plan | "new">();
  const all = plans.data ?? [];
  const current = all.find((p) => p.plan_id === selected) ?? all[0];
  const running =
    runs.data?.filter((r) => !["Merged", "Closed"].includes(r.state)) ?? [];
  return (
    <>
      <Problem error={plans.error ?? runs.error ?? error} />
      <div className="grid board">
        <section className="card">
          <div className="row spread">
            <h2>
              <MessagesSquare />
              讨论中 <small>{all.length}</small>
            </h2>
            <button className="primary" onClick={() => edit("new")}>
              <Plus />
              新建方案
            </button>
          </div>
          <div className="scroll">
            {all.map((p) => (
              <button
                className="item"
                key={p.plan_id}
                aria-pressed={p === current}
                onClick={() => setSelected(p.plan_id)}
              >
                <strong>{p.draft.title}</strong>
                <small>
                  {p.plan_id} · v{p.version} · {p.author}
                </small>
              </button>
            ))}
          </div>
          {!all.length && <Empty>从一份新方案开始评审</Empty>}
        </section>
        <section className="card">
          <h2>
            <Workflow />
            执行中 <small>{running.length}</small>
          </h2>
          <div className="scroll">
            {running.map((r) => (
              <button
                key={r.run_id}
                className="item"
                onClick={() => setSelected(r.plan_id)}
              >
                <strong>
                  {revisions.find((rev) => rev.revision_id === r.revision_id)
                    ?.title || r.plan_id}
                </strong>
                <small>
                  {r.revision_id} · <Status value={r.state} />
                </small>
              </button>
            ))}
          </div>
          {!running.length && <Empty>批准后的运行将在这里显示</Empty>}
        </section>
      </div>
      {current && (
        <ReviewPanel
          key={current.plan_id + "-" + current.etag}
          plan={current}
          revisions={revisions}
          runs={runs.data ?? []}
          edit={() => edit(current)}
        />
      )}
      {editing && (
        <Editor
          plan={editing === "new" ? undefined : editing}
          revisions={revisions}
          close={() => edit(undefined)}
          saved={(p) => {
            setSelected(p.plan_id);
            edit(undefined);
          }}
        />
      )}
    </>
  );
}
