import { useState } from "react";
import { Plus, Trash2 } from "lucide-react";
import { id, useSession } from "./api";
import { Action, Modal, field, required } from "./shared";
import {
  limits,
  type Draft,
  type Plan,
  type Revision,
  type Budget,
} from "./types";

export const lists = {
  non_goals: "非目标",
  inputs_outputs: "输入与输出",
  risks: "风险",
  protected_paths: "受保护路径",
  approved_paths: "申请变更的受保护文件（精确路径）",
  verify_commands: "验证命令",
};
export const budgetFields = Object.keys(limits) as (keyof Budget)[];
const defaults: Budget = {
  max_repair_rounds: 2,
  max_infra_retries: 1,
  max_attempt_wall_ms: 600000,
  max_total_wall_ms: 3600000,
  max_tokens: 200000,
  max_concurrent_slots: 2,
  max_cost_amount: null,
  cost_currency: null,
  unit_price_per_1k_tokens: null,
};
const lines = (data: FormData, key: string) =>
  field(data, key)
    .split("\n")
    .map((line) => line.trim())
    .filter(Boolean);
function ListInput({
  name,
  values,
  title,
}: {
  name: string;
  values?: string[];
  title: string;
}) {
  return (
    <label>
      {title}
      <textarea
        name={name}
        rows={2}
        defaultValue={values?.join("\n")}
        placeholder="每行一项"
      />
    </label>
  );
}

export function Editor({
  plan,
  revisions,
  close,
  saved,
}: {
  plan?: Plan;
  revisions: Revision[];
  close: () => void;
  saved: (plan: Plan) => void;
}) {
  const { api, project } = useSession();
  const d = plan?.draft;
  const [clauses, setClauses] = useState(
    d?.clauses ?? [
      {
        clause_id: "C1",
        title: "",
        description: "",
        acceptance_criteria: [],
        examples: [],
      },
    ],
  );
  const [deps, setDeps] = useState(d?.dependencies ?? []);
  const options = revisions.filter(
    (r) =>
      r.plan_id !== plan?.plan_id &&
      r.status === "Approved" &&
      !deps.some((dep) => dep.upstream_revision_id === r.revision_id),
  );
  async function save(data: FormData) {
    const budget_limits = { ...(d?.budget_limits ?? defaults) };
    for (const key of budgetFields) {
      const value = field(data, key);
      if (key === "cost_currency") budget_limits[key] = value || null;
      else if (key === "unit_price_per_1k_tokens" || key === "max_cost_amount")
        budget_limits[key] = value ? Number(value) : null;
      else budget_limits[key] = Number(value);
    }
    const draft: Draft = {
      ...d,
      title: required(data, "title"),
      summary: field(data, "summary"),
      target_branch: required(data, "target_branch"),
      designated_acceptor: field(data, "designated_acceptor") || null,
      policy_version: required(data, "policy_version"),
      verifier_version: required(data, "verifier_version"),
      non_goals: lines(data, "non_goals"),
      inputs_outputs: lines(data, "inputs_outputs"),
      risks: lines(data, "risks"),
      protected_paths: lines(data, "protected_paths"),
      approved_paths: lines(data, "approved_paths"),
      verify_commands: lines(data, "verify_commands"),
      budget_limits,
      dependencies: deps,
      clauses: clauses.map((c, i) => ({
        ...c,
        clause_id: required(data, "cid" + i),
        title: required(data, "title" + i),
        description: field(data, "description" + i),
        acceptance_criteria: lines(data, "acceptance" + i),
        examples: lines(data, "examples" + i),
      })),
    };
    const result = plan
      ? await api.write<Plan>(
          "/plans/" + id(plan.plan_id) + "/draft",
          { draft },
          plan.etag,
          "PATCH",
        )
      : await api.write<Plan>(
          "/plans",
          {
            project_id: project.project_id,
            plan_id: required(data, "plan_id"),
            draft,
          },
          "*",
        );
    saved(result);
  }
  return (
    <Modal
      name={plan ? "编辑草稿 · v" + plan.version : "新建方案"}
      close={close}
    >
      <Action submit={save} text="保存草稿">
        <div className="grid">
          {!plan && (
            <label>
              方案 ID
              <input
                name="plan_id"
                pattern="[a-zA-Z0-9_\\-]+"
                placeholder="例 cache-fix"
                required
              />
            </label>
          )}
          <label>
            标题
            <input name="title" defaultValue={d?.title} required />
          </label>
          <label>
            目标分支
            <input
              name="target_branch"
              defaultValue={d?.target_branch ?? project.default_branch}
              required
            />
          </label>
          <label>
            指定验收人
            <input
              name="designated_acceptor"
              defaultValue={d?.designated_acceptor ?? ""}
            />
          </label>
        </div>
        <label>
          目标
          <textarea name="summary" defaultValue={d?.summary} />
        </label>
        <h3>验收条款</h3>
        {clauses.map((clause, i) => (
          <div className="subcard" key={i}>
            <div className="grid">
              <label>
                条款 ID
                <input
                  name={"cid" + i}
                  required
                  defaultValue={clause.clause_id}
                />
              </label>
              <label>
                条款标题
                <input
                  name={"title" + i}
                  required
                  defaultValue={clause.title}
                />
              </label>
            </div>
            <label>
              说明
              <textarea
                name={"description" + i}
                defaultValue={clause.description}
              />
            </label>
            <div className="grid">
              <ListInput
                name={"acceptance" + i}
                title="验收标准"
                values={clause.acceptance_criteria}
              />
              <ListInput
                name={"examples" + i}
                title="验收样例"
                values={clause.examples}
              />
            </div>
            {i === clauses.length - 1 && (
              <button
                type="button"
                onClick={() => setClauses(clauses.slice(0, -1))}
              >
                <Trash2 />
                删除末条
              </button>
            )}
          </div>
        ))}
        <button
          type="button"
          onClick={() =>
            setClauses([
              ...clauses,
              {
                clause_id: "C" + (clauses.length + 1),
                title: "",
                description: "",
                acceptance_criteria: [],
                examples: [],
              },
            ])
          }
        >
          <Plus />
          添加条款
        </button>
        <h3>范围与验证</h3>
        <div className="grid">
          {(Object.keys(lists) as (keyof typeof lists)[]).map((key) => (
            <ListInput
              key={key}
              name={key}
              title={lists[key]}
              values={
                d?.[key] ??
                (key === "protected_paths"
                  ? ["tests/", ".github/", ".forgecruise/"]
                  : key === "verify_commands"
                    ? ["pytest"]
                    : [])
              }
            />
          ))}
          <label>
            策略版本
            <input
              name="policy_version"
              defaultValue={d?.policy_version ?? "policy-v1"}
              required
            />
          </label>
          <label>
            验证器版本
            <input
              name="verifier_version"
              defaultValue={d?.verifier_version ?? "v1"}
              required
            />
          </label>
        </div>
        <h3>上游依赖</h3>
        {deps.map((dep, i) => (
          <div className="row" key={dep.upstream_revision_id}>
            <code>{dep.upstream_revision_id}</code>
            <select
              aria-label="依赖类型"
              value={dep.kind}
              onChange={(e) =>
                setDeps(
                  deps.map((item, j) =>
                    i === j
                      ? {
                          ...item,
                          kind:
                            e.target.value === "contract"
                              ? "contract"
                              : "merge_first",
                        }
                      : item,
                  ),
                )
              }
            >
              <option value="contract">接口契约</option>
              <option value="merge_first">先合入</option>
            </select>
            <button
              type="button"
              onClick={() => setDeps(deps.filter((item) => item !== dep))}
            >
              移除
            </button>
          </div>
        ))}
        <select
          aria-label="添加上游依赖"
          value=""
          disabled={!options.length}
          onChange={(e) => {
            const rev = options.find(
              (item) => item.revision_id === e.target.value,
            )!;
            setDeps([
              ...deps,
              {
                upstream_plan_id: rev.plan_id,
                upstream_revision_id: rev.revision_id,
                contract_digest: rev.contract_digest,
                kind: "contract",
              },
            ]);
          }}
        >
          <option value="" disabled>
            {options.length ? "选择已批准的上游版本" : "暂无其他可选版本"}
          </option>
          {options.map((r) => (
            <option key={r.revision_id} value={r.revision_id}>
              {r.revision_id} · {r.title}
            </option>
          ))}
        </select>
        <h3>预算上限</h3>
        <div className="grid">
          {budgetFields.map((key) => (
            <label key={key}>
              {limits[key]}
              <input
                name={key}
                defaultValue={(d?.budget_limits ?? defaults)[key] ?? ""}
                required={defaults[key] !== null}
                type={key === "cost_currency" ? "text" : "number"}
                min={0}
                step={defaults[key] === null ? "any" : 1}
              />
            </label>
          ))}
        </div>
      </Action>
    </Modal>
  );
}
