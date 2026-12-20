import { useState } from "react";
import { ClipboardCheck, FileSearch, GitMerge } from "lucide-react";
import { id, useData, useSession } from "./api";
import {
  Action,
  Empty,
  Modal,
  Problem,
  Status,
  date,
  label,
  required,
  short,
} from "./shared";
import type {
  Bundle,
  BundleInfo,
  Decision,
  Evidence,
  Revision,
  Run,
} from "./types";

function Artifact({ item }: { item: Evidence }) {
  const { api } = useSession();
  const [text, setText] = useState<string>(),
    [error, setError] = useState<unknown>(),
    [open, setOpen] = useState(false);
  return (
    <div className="subcard">
      <div className="row spread">
        <strong>
          {label(item.kind)} · {item.passed ? "通过" : "未通过"}
        </strong>
        <button
          onClick={async () => {
            setOpen(!open);
            if (open || text !== undefined) return;
            setError(undefined);
            try {
              setText(await api.artifact(item.object_digest));
            } catch (e) {
              setError(e);
            }
          }}
        >
          <FileSearch />
          {open ? "收起" : "查看原文"}
        </button>
      </div>
      <p>{item.summary}</p>
      <code>{item.object_digest}</code>
      {open &&
        (error ? <Problem error={error} /> : <pre>{text ?? "正在读取…"}</pre>)}
    </div>
  );
}
function History({ decisions }: { decisions: Decision[] }) {
  return (
    <>
      {decisions.map((d) => (
        <div className="subcard" key={d.decision_id}>
          <Status value={d.action} /> {d.actor} · {date(d.decided_at)}
          {d.action === "return" && (
            <>
              <p>退回条款 · {d.clauses.join("、")}</p>
              <p>实际 · {d.actual}</p>
              <p>预期 · {d.expected}</p>
              <p>原因 · {d.reason}</p>
            </>
          )}
        </div>
      ))}
    </>
  );
}

function Gates({ info }: { info: BundleInfo }) {
  const intent = info.merge_intent,
    snapshot = info.remote_snapshot;
  return (
    <div className="grid">
      <section className="subcard">
        <h3>
          <ClipboardCheck />
          平台验收
        </h3>
        {info.decisions.length ? (
          <History decisions={info.decisions} />
        ) : (
          <p>{info.bundle.valid ? "尚无裁决" : "验收包已失效"}</p>
        )}
        <p>
          独立审查 · {info.bundle.reviewer_id} ·{" "}
          {info.bundle.review_passed ? "通过" : "未通过"}
        </p>
        <p>确定性测试 · {info.bundle.tests_passed ? "通过" : "未通过"}</p>
      </section>
      <section className="subcard">
        <h3>
          <GitMerge />
          远端审批与检查
        </h3>
        {snapshot ? (
          <>
            <p>
              审批 ·{" "}
              {snapshot.approvals
                .map(
                  (a) =>
                    a.reviewer +
                    " " +
                    label(a.state) +
                    " @" +
                    short(a.commit_sha),
                )
                .join("、") || "无记录"}
            </p>
            <p>
              检查 ·{" "}
              {snapshot.checks
                .map(
                  (c) =>
                    c.name + " " + label(c.status) + " @" + short(c.commit_sha),
                )
                .join("、") || "无记录"}
            </p>
          </>
        ) : (
          <p>远端状态未知</p>
        )}
        {intent && (
          <p>
            合入状态 · {label(intent.state)} {intent.remote_handle}{" "}
            {intent.error}
          </p>
        )}
        <p>
          合入凭据 ·{" "}
          <code>
            {intent?.merge_commit_sha || snapshot?.merge_commit_sha || "暂无"}
          </code>
        </p>
        {intent?.actual_merge_tree_sha && (
          <p>
            实际合入树 · <code>{intent.actual_merge_tree_sha}</code>
          </p>
        )}
      </section>
    </div>
  );
}
function Delivery({
  info,
  revision,
  run,
}: {
  info: BundleInfo;
  revision: Revision;
  run: Run;
}) {
  const { api, actor } = useSession();
  const b = info.bundle;
  const [action, setAction] = useState("");
  const [checked, setChecked] = useState<string[]>([]);
  const missing = revision.clauses.filter((c) => {
    const items = b.items.filter((item) => item.clause_id === c.clause_id);
    return (
      items.some((i) => !i.passed) ||
      ["diff", "test", "review", "merge_tree"].some(
        (kind) => !items.some((i) => i.kind === kind),
      )
    );
  });
  const pass =
    b.review_passed &&
    b.tests_passed &&
    !missing.length &&
    revision.clauses.length > 0;
  const live =
    b.valid &&
    b.bundle_id === run.active_bundle_id &&
    run.state === "Ready" &&
    !info.decisions.length &&
    b.quad.plan_version === revision.content_digest;
  const allowed =
    run.solo_mode ||
    (actor.actor_id !== revision.author &&
      (!revision.designated_acceptor ||
        actor.actor_id === revision.designated_acceptor));
  const returning = action === "return";
  async function decide(data: FormData) {
    const payload = {
      digest: b.bundle_digest,
      action,
      ...(returning
        ? {
            clauses: checked,
            actual: required(data, "actual"),
            expected: required(data, "expected"),
            reason: required(data, "reason"),
          }
        : {}),
    };
    await api.write(
      "/bundles/" + id(b.bundle_id) + "/decisions",
      payload,
      b.bundle_digest,
    );
    setAction("");
  }
  const target = (
    <>
      <p>
        候选提交 · <code>{b.quad.candidate_commit}</code>
      </p>
      <p>
        目标分支 · {run.target_branch} · {label(info.merge_tier)}
      </p>
      <p>
        包摘要 · <code>{b.bundle_digest}</code>
      </p>
    </>
  );
  return (
    <article className="card">
      <div className="row spread">
        <h2>{revision.title}</h2>
        <Status value={run.state} />
      </div>
      <p>
        {revision.revision_id} ·{" "}
        {run.solo_mode
          ? "单人模式"
          : "指定验收人 " + (revision.designated_acceptor || "未指定")}
      </p>
      <div className={pass && b.valid ? "notice" : "warning"}>
        {b.valid
          ? pass
            ? "所有条款证据通过"
            : "存在未满足条款或未通过的检查"
          : "证据失效 · " + (b.invalidation_reason || "请重新验证")}{" "}
        · {revision.clauses.length - missing.length}/{revision.clauses.length}{" "}
        项
        {missing.map((c) => (
          <p key={c.clause_id}>
            {c.clause_id} · {c.title}
          </p>
        ))}
      </div>
      {target}
      {live && allowed ? (
        <div className="row actions">
          <button
            className="primary"
            disabled={!pass}
            onClick={() => setAction("accept")}
          >
            接受交付
          </button>
          <button
            onClick={() => {
              setChecked([]);
              setAction("return");
            }}
          >
            按条款退回
          </button>
        </div>
      ) : (
        <p>
          {live ? "仅指定验收人可以裁决，团队模式禁止自验。" : "此验收包只读。"}
        </p>
      )}
      <Gates info={info} />
      <h3>条款证据</h3>
      {revision.clauses.map((c) => (
        <details key={c.clause_id}>
          <summary>
            {c.clause_id} · {c.title}{" "}
            <Status value={missing.includes(c) ? "Failed" : "Succeeded"} />
          </summary>
          <p>{c.description}</p>
          <p>验收标准 · {c.acceptance_criteria.join("、") || "未填写"}</p>
          <p>验收样例 · {c.examples.join("、") || "未填写"}</p>
          <p>复现命令</p>
          <pre>{b.verify_commands.join("\n")}</pre>
          {b.items
            .filter((e) => e.clause_id === c.clause_id)
            .map((e) => (
              <Artifact key={e.evidence_id} item={e} />
            ))}
          <h3>历史反例</h3>
          {b.prior_returns.some((d) => d.clauses.includes(c.clause_id)) ? (
            <History
              decisions={b.prior_returns.filter((d) =>
                d.clauses.includes(c.clause_id),
              )}
            />
          ) : (
            <p>暂无退回记录</p>
          )}
        </details>
      ))}
      <details>
        <summary>输入摘要与合入树</summary>
        <p>方案版本 · {b.quad.plan_version}</p>
        <p>目标基线 · {b.quad.target_baseline}</p>
        <p>验证器 · {b.quad.verifier_version}</p>
        <p>本地合入树 · {b.local_merge_tree_sha}</p>
      </details>
      {action && (
        <Modal
          name={returning ? "按条款退回" : "确认接受整项交付"}
          close={() => setAction("")}
        >
          <Action
            submit={decide}
            text={returning ? "确认退回" : "确认接受"}
            disabled={
              !live || !allowed || (returning ? !checked.length : !pass)
            }
            danger={returning}
          >
            {target}
            {returning && (
              <>
                <h3>选择未满足的条款</h3>
                {revision.clauses.map((c) => (
                  <label key={c.clause_id}>
                    <input
                      type="checkbox"
                      checked={checked.includes(c.clause_id)}
                      onChange={(e) =>
                        setChecked(
                          e.target.checked
                            ? [...checked, c.clause_id]
                            : checked.filter((k) => k !== c.clause_id),
                        )
                      }
                    />
                    {c.clause_id} · {c.title}
                  </label>
                ))}
                <label>
                  实际结果
                  <textarea name="actual" required />
                </label>
                <label>
                  预期结果
                  <textarea name="expected" required />
                </label>
                <label>
                  退回理由
                  <textarea name="reason" required />
                </label>
              </>
            )}
          </Action>
        </Modal>
      )}
    </article>
  );
}

export function Acceptance() {
  const runs = useData<Run[]>("/runs");
  const bundles = useData<Bundle[]>("/bundles");
  const [selected, select] = useState("");
  const list =
    bundles.data
      ?.slice()
      .sort((a, b) => b.created_at.localeCompare(a.created_at)) ?? [];
  const bundle = list.find((b) => b.bundle_id === selected) ?? list[0];
  const run = runs.data?.find((r) => r.run_id === bundle?.run_id);
  const info = useData<BundleInfo>(
    bundle ? "/bundles/" + id(bundle.bundle_id) : null,
  );
  const history = useData<Revision[]>(
    run ? "/plans/" + id(run.plan_id) + "/revisions" : null,
  );
  const revision = history.data?.find(
    (r) => r.revision_id === run?.revision_id,
  );
  return (
    <>
      <Problem
        error={runs.error ?? bundles.error ?? info.error ?? history.error}
      />
      <div className="layout">
        <aside className="card">
          <h2>
            交付包 <small>{list.length}</small>
          </h2>
          <div className="scroll">
            {list.map((b) => (
              <button
                className="item"
                key={b.bundle_id}
                aria-pressed={b === bundle}
                onClick={() => select(b.bundle_id)}
              >
                <strong>
                  {runs.data?.find((r) => r.run_id === b.run_id)?.revision_id ||
                    b.run_id}
                </strong>
                <small>
                  {short(b.bundle_digest)} · {date(b.created_at)}
                </small>
                <small>
                  {b.valid ? "" : "已失效 · "}
                  {b.bundle_id}
                </small>
              </button>
            ))}
          </div>
        </aside>
        {run && revision && info.data ? (
          <Delivery
            info={info.data}
            key={info.data.bundle.bundle_digest}
            run={run}
            revision={revision}
          />
        ) : (
          <Empty>
            {bundle ? "读取交付包…" : "暂无交付包，验证通过后可在此验收。"}
          </Empty>
        )}
      </div>
    </>
  );
}
