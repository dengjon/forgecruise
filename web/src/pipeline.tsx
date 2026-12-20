import { useState, useEffect, useRef } from "react";
import { AlertTriangle, GitFork, Terminal, ChevronRight } from "lucide-react";
import { id, json, useData, useSession } from "./api";
import {
  Action,
  Empty,
  Modal,
  Problem,
  Status,
  date,
  field,
  label,
  required,
} from "./shared";
import {
  limits,
  type Task,
  type Issue,
  type Run,
  type Logs,
  type RunInfo,
} from "./types";

function Graph({ nodes }: { nodes: Task[] }) {
  // Group independent tasks by topological depth. Keep explicit predecessors for skip edges.
  const layers: Task[][] = [];
  const visited = new Set<string>();
  while (visited.size < nodes.length) {
    const next = nodes.filter(
      (n) =>
        !visited.has(n.node_id) && n.depends_on.every((k) => visited.has(k)),
    );
    if (!next.length)
      return <p className="warning">依赖图存在环或缺失前置节点</p>;
    layers.push(next);
    next.forEach((n) => visited.add(n.node_id));
  }
  return (
    <div className="graph" tabIndex={0} aria-label="只读任务图">
      {layers.map((layer, i) => (
        <div key={i} className="layer">
          {i > 0 && <ChevronRight />}
          <div>
            {layer.map((node) => (
              <details key={node.node_id} className="subcard">
                <summary>
                  {node.node_id} <Status value={node.state} />
                </summary>
                <p>前置 · {node.depends_on.join("、") || "无"}</p>
                <p>条款 · {node.clause_ids.join("、")}</p>
                <p>读 · {node.read_paths.join("、") || "无"}</p>
                <p>写 · {node.write_paths.join("、") || "无"}</p>
              </details>
            ))}
          </div>
        </div>
      ))}
    </div>
  );
}
function Budget({ info }: { info: RunInfo }) {
  const { budget_limits: b, budget_usage: u } = info.run;
  const metrics: [string, number, number][] = [
    ["修复轮数", u.repair_rounds_used, b.max_repair_rounds],
    ["设施重试", u.infra_retries_used, b.max_infra_retries],
    ["总时长 (ms)", u.total_wall_ms, b.max_total_wall_ms],
    ["Token", u.total_tokens, b.max_tokens],
    [
      "单次时长 (ms)",
      info.attempts.at(-1)?.wall_ms ?? 0,
      b.max_attempt_wall_ms,
    ],
    [
      "并发槽位",
      info.attempts.filter((a) => a.state === "Running").length,
      b.max_concurrent_slots,
    ],
  ];
  if (b.max_cost_amount !== null && u.cost_unit === "known")
    metrics.push([
      b.cost_currency || "金额",
      u.total_cost_amount,
      b.max_cost_amount,
    ]);
  return (
    <>
      <h3>预算余量</h3>
      <div className="metrics">
        {metrics.map(([key, used, max]) => (
          <div className="subcard" key={key}>
            <small>{key}</small>
            <div>
              <strong>{Math.max(0, max - used).toLocaleString()}</strong> /{" "}
              {max.toLocaleString()}
            </div>
            <progress
              aria-label={key + "已用"}
              max={max || 1}
              value={Math.min(max, used)}
            />
          </div>
        ))}
      </div>
      {u.cost_unit !== "known" || b.max_cost_amount === null ? (
        <p>金额余量未知 · 未锁定单价或上限</p>
      ) : null}
    </>
  );
}

const increments = [
  "max_repair_rounds",
  "max_infra_retries",
  "max_attempt_wall_ms",
  "max_total_wall_ms",
  "max_tokens",
  "max_cost_amount",
] as const;
function Drawer({
  issue,
  run,
  close,
}: {
  issue: Issue;
  run?: Run;
  close: () => void;
}) {
  const { api, actor } = useSession();
  const [terminate, setTerminate] = useState(false);
  const allowed =
    actor.role === "admin" || (run?.solo_mode && actor.role === "solo");
  async function submit(data: FormData) {
    const values = increments.filter((key) => field(data, key));
    const budget_increment = values.length
      ? Object.fromEntries(
          values.map((k) => [k.slice(4), Number(field(data, k))]),
        )
      : null;
    await api.write(
      "/exceptions/" + id(issue.exception_id) + "/resolve",
      {
        action: terminate ? "close" : "requeue",
        note: required(data, "note"),
        budget_increment,
      },
      issue.exception_id,
    );
    close();
  }
  return (
    <Modal name="异常处置" close={close} drawer>
      <h3>{label(issue.root_cause)}</h3>
      <p>{issue.summary}</p>
      <p>负责角色 · {label(issue.assigned_role)}</p>
      <p>恢复条件 · {issue.recovery_condition || "未提供"}</p>
      <p>受影响运行 · {issue.affected_run_ids.join("、") || issue.run_id}</p>
      <details>
        <summary>异常详情</summary>
        <pre>{json(issue.details)}</pre>
      </details>
      {allowed ? (
        <Action
          text={terminate ? "确认终止" : "确认恢复"}
          danger={terminate}
          submit={submit}
        >
          <label>
            处置方式
            <select
              value={terminate ? "close" : "requeue"}
              onChange={(e) => setTerminate(e.target.value === "close")}
            >
              <option value="requeue">恢复排队</option>
              <option value="close">终止运行</option>
            </select>
          </label>
          {!terminate && (
            <details>
              <summary>增量授权（可选）</summary>
              <div className="grid">
                {increments.map((key) => (
                  <label key={key}>
                    {limits[key]}
                    <input
                      name={key}
                      type="number"
                      placeholder="增加量"
                      min={key === "max_cost_amount" ? 0.000001 : 1}
                      step={key === "max_cost_amount" ? "any" : 1}
                    />
                  </label>
                ))}
              </div>
            </details>
          )}
          <label>
            处置理由
            <textarea name="note" required />
          </label>
        </Action>
      ) : (
        <p className="warning">仅授权人可以恢复、增额或终止运行。</p>
      )}
    </Modal>
  );
}

// Catch up through every page after a gap, retaining a bounded terminal history.
function useLogs(path: string) {
  const { api, tick } = useSession();
  const tail = useRef<Logs>({ events: [], attempts: [] });
  const [logs, setLogs] = useState<{ data?: Logs; error?: unknown }>({});
  useEffect(() => {
    const control = new AbortController();
    async function read() {
      while (!control.signal.aborted) {
        const cursor = tail.current.events.at(-1)?.seq ?? 0;
        const page = await api.get<Logs>(
          path + "/logs?limit=1000&after_seq=" + cursor,
          control.signal,
        );
        if (control.signal.aborted) return;
        tail.current = {
          events: [...tail.current.events, ...page.events].slice(-100),
          attempts: page.attempts,
        };
        setLogs({ data: tail.current });
        if (
          page.events.length < 1000 ||
          tail.current.events.at(-1)!.seq <= cursor
        )
          return;
      }
    }
    read().catch((error) => {
      if (!control.signal.aborted) setLogs({ data: tail.current, error });
    });
    return () => control.abort();
  }, [api, path, tick]);
  return logs;
}

function RunPanel({ info }: { info: RunInfo }) {
  const { api } = useSession();
  const run = info.run;
  const path = "/runs/" + id(run.run_id);
  const logs = useLogs(path);
  const [cancel, setCancel] = useState(false);
  return (
    <article className="card">
      <div className="row spread">
        <h2>{run.revision_id}</h2>
        <Status value={run.state} />
      </div>
      <p>
        {run.run_id} · {run.target_branch} ·{" "}
        {run.solo_mode ? "单人模式" : "团队模式"}
      </p>
      {run.substate && <p>运行详情 · {label(run.substate)}</p>}
      {info.progress && (
        <p className={info.progress.stalled ? "warning" : undefined}>
          {info.progress.stalled && "进度停滞 · "}
          下一步 · {label(info.progress.next_action)}
          {run.retry_at && " · " + date(run.retry_at)}
        </p>
      )}
      {run.remote_pending && <div className="warning">等待远端裁决</div>}
      <div className="row">
        {["Queued", "Running", "Checking", "Repair"].includes(run.state) && (
          <Action
            text={run.state === "Repair" ? "重试运行" : "推进运行"}
            submit={() =>
              api.write(
                path + (run.state === "Repair" ? "/retry" : "/drive"),
                {},
                String(run.version),
              )
            }
          />
        )}
        {(run.remote_pending || run.state === "Accepted") && (
          <Action
            text="远端对账"
            submit={() =>
              api.write(path + "/reconcile", {}, String(run.version))
            }
          />
        )}
        {!["Merged", "Closed", "Blocked"].includes(run.state) && (
          <button onClick={() => setCancel(true)}>撤回运行</button>
        )}
      </div>
      {cancel && (
        <Modal name="撤回运行" close={() => setCancel(false)}>
          <Action
            danger
            text="确认撤回"
            submit={async (data) => {
              await api.write(
                path + "/cancel",
                { reason: required(data, "reason") },
                String(run.version),
              );
              setCancel(false);
            }}
          >
            <label>
              撤回理由
              <textarea name="reason" required />
            </label>
          </Action>
        </Modal>
      )}
      <h3>
        <GitFork />
        任务依赖图
      </h3>
      {info.task_graph ? (
        <Graph nodes={info.task_graph.nodes} />
      ) : (
        <p>等待生成任务图</p>
      )}
      <h3>Worktree 尝试 · {info.attempts.length}</h3>
      {info.attempts.map((a) => (
        <details key={a.attempt_id}>
          <summary>
            {a.node_id} #{a.attempt_seq} <Status value={a.state} /> ·{" "}
            {a.wall_ms} ms · {a.tokens_used} Token
          </summary>
          <p>{a.worktree_path || a.attempt_id}</p>
          <p>变更文件 · {a.changed_paths.join("、") || "无"}</p>
          {a.error && <pre>{a.error}</pre>}
        </details>
      ))}
      <Budget info={info} />
      <h3>
        <Terminal />
        运行日志
      </h3>
      <Problem error={logs.error} />
      <div className="terminal" tabIndex={0} role="log">
        {logs.data?.events
          .slice(-100)
          .reverse()
          .map((ev) => (
            <details key={ev.seq}>
              <summary>
                #{ev.seq} · {date(ev.at)} · {ev.type} · {ev.actor}
              </summary>
              <pre>
                {ev.cause}
                {json(ev.data)}
              </pre>
            </details>
          ))}
        {!logs.data?.events.length && "等待运行事件…"}
      </div>
      {logs.data?.attempts.length ? (
        <details>
          <summary>执行日志摘要</summary>
          <pre>{json(logs.data.attempts)}</pre>
        </details>
      ) : null}
    </article>
  );
}

export function Pipeline() {
  const runs = useData<Run[]>("/runs");
  const issues = useData<Issue[]>("/exceptions");
  const [selected, select] = useState(""),
    [filter, setFilter] = useState(""),
    [open, setOpen] = useState("");
  const active = issues.data?.filter((i) => i.state === "Open") ?? [];
  const currentIssue = active.find((i) => i.exception_id === open);
  const matches = active.filter(
    (i) => !filter || filter === "all" || i.root_cause === filter,
  );
  const list =
    runs.data
      ?.filter(
        (r) =>
          !filter ||
          matches.some(
            (i) =>
              i.run_id === r.run_id || i.affected_run_ids.includes(r.run_id),
          ),
      )
      .sort((a, b) => b.updated_at.localeCompare(a.updated_at)) ?? [];
  const current = list.find((r) => r.run_id === selected) ?? list[0];
  const info = useData<RunInfo>(current ? "/runs/" + id(current.run_id) : null);
  const causes = Array.from(new Set(active.map((i) => i.root_cause)));
  return (
    <>
      <Problem error={runs.error ?? issues.error ?? info.error} />
      <div className="layout">
        <aside className="card">
          <div className="row spread">
            <h2>运行记录</h2>
            <small>{list.length} 项</small>
          </div>
          <label>
            异常筛选
            <select value={filter} onChange={(e) => setFilter(e.target.value)}>
              <option value="">全部运行</option>
              <option value="all">待处置异常 ({active.length})</option>
              {causes.map((c) => (
                <option key={c} value={c}>
                  {label(c)} ({active.filter((i) => i.root_cause === c).length})
                </option>
              ))}
            </select>
          </label>
          {matches.map((i) => (
            <button
              className="issue"
              key={i.exception_id}
              onClick={() => {
                setOpen(i.exception_id);
                select(i.run_id);
              }}
            >
              <AlertTriangle />
              {label(i.root_cause)} · {i.run_id}
            </button>
          ))}
          <div className="scroll">
            {list.map((r) => (
              <button
                key={r.run_id}
                className="item"
                aria-pressed={r === current}
                onClick={() => select(r.run_id)}
              >
                <strong>{r.revision_id}</strong>
                <small>{r.run_id}</small>
                <span className="row spread">
                  <Status value={r.state} />
                  <small>{date(r.updated_at)}</small>
                </span>
              </button>
            ))}
          </div>
        </aside>
        {info.data ? (
          <RunPanel
            key={info.data.run.run_id + "-" + info.data.run.version}
            info={info.data}
          />
        ) : (
          <Empty>{current ? "读取运行详情…" : "暂无匹配运行"}</Empty>
        )}
      </div>
      {currentIssue && (
        <Drawer
          key={currentIssue.exception_id}
          issue={currentIssue}
          run={runs.data?.find((r) => r.run_id === currentIssue.run_id)}
          close={() => setOpen("")}
        />
      )}
    </>
  );
}
