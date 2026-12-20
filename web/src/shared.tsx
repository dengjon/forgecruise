import { useRef, useEffect, useState, type ReactNode } from "react";
import { X, Inbox } from "lucide-react";
import { HttpError, json, useSession } from "./api";

const labels: Record<string, string> = {
  Queued: "排队中",
  Running: "运行中",
  Checking: "验证中",
  Ready: "待验收",
  Repair: "返工中",
  Accepted: "已接受",
  Merged: "已合入",
  Blocked: "已阻塞",
  Closed: "已终止",
  Pending: "等待中",
  Succeeded: "已通过",
  Failed: "失败",
  Cancelled: "已撤回",
  TimedOut: "超时",
  Rejected: "已拒绝",
  Approved: "已批准",
  Proposed: "待批准",
  Superseded: "已替代",
  Withdrawn: "已撤回",
  Unknown: "未知",
  ManualPending: "等待人工合入",
  Enqueued: "已入队",
  budget_exhausted: "预算耗尽",
  auth_denied: "授权不足",
  tamper_detected: "篡改风险",
  semantic_conflict: "语义冲突",
  dependency_invalidated: "依赖失效",
  remote_unknown: "远端未知",
  infra_failure: "设施故障",
  merge_tree_mismatch: "合入树不匹配",
  admin: "管理员",
  solo: "单人操作者",
  engineer: "工程师",
  accept: "已接受",
  return: "已退回",
  protected_auto_merge: "受保护自动合入",
  guided_manual_merge: "受控人工合入",
  diff: "代码差异",
  test: "确定性测试",
  review: "独立审查",
  merge_tree: "合入树",
  approved: "已批准",
  passed: "已通过",
  failed: "失败",
  pending: "等待中",
  waiting_ci: "等待必需检查，已保留验收结果",
  waiting_native_approval: "等待托管平台批准",
  retry_backoff: "等待自动重试",
  patch_conflict: "补丁与基线冲突",
  complete: "已结束",
  await_acceptance: "等待指定验收人决定",
  await_manual_merge: "等待人工合入",
  poll_native_gates: "自动复查合入条件",
  resolve_exception: "处理阻塞异常",
  check_dependencies: "自动检查上游依赖",
  reconcile_remote: "自动核对远端结果",
  retry_after_backoff: "自动重试",
  plan: "生成或恢复任务图",
  execute: "执行开发任务",
  repair: "修复代码",
  verify: "验证并独立审查",
};
export const label = (state: string) => labels[state] ?? state;
export const date = (iso: string) =>
  new Date(iso).toLocaleString("zh-CN", {
    month: "2-digit",
    day: "2-digit",
    hour: "2-digit",
    minute: "2-digit",
  });
export const short = (value: string) =>
  value.replace(/^sha256:/, "").slice(0, 12);
export function Status({ value }: { value: string }) {
  const tone = [
    "Failed",
    "Rejected",
    "Blocked",
    "Repair",
    "TimedOut",
    "return",
    "failed",
  ].includes(value)
    ? "red"
    : [
          "Merged",
          "Approved",
          "Ready",
          "Succeeded",
          "Accepted",
          "accept",
          "passed",
        ].includes(value)
      ? "green"
      : ["Running", "Checking", "Proposed", "Queued"].includes(value)
        ? "blue"
        : "";
  return <span className={"badge " + tone}>{label(value)}</span>;
}
export function Empty({ children }: { children: ReactNode }) {
  return (
    <div className="empty">
      <Inbox size={32} />
      {children}
    </div>
  );
}
export function Problem({ error }: { error: unknown }) {
  if (!error) return null;
  return (
    <div className="warning" role="alert">
      {error instanceof HttpError ? (
        <>
          <b>
            {error.status}{" "}
            {error.status === 412
              ? "版本冲突，请在本地核对差异后重新提交。"
              : error.status === 403
                ? "当前身份无权执行此操作。"
                : ""}
          </b>{" "}
          {error.message}
          {!!error.details && json(error.details) !== "{}" && (
            <pre>{json(error.details)}</pre>
          )}
        </>
      ) : error instanceof Error ? (
        error.message
      ) : (
        "无法访问控制面，请检查连接。"
      )}
    </div>
  );
}
export function Modal({
  name,
  close,
  children,
  drawer = false,
}: {
  name: string;
  close: () => void;
  children: ReactNode;
  drawer?: boolean;
}) {
  const ref = useRef<HTMLDialogElement>(null);
  useEffect(() => {
    const el = ref.current!;
    el.showModal();
    return () => el.close();
  }, []);
  return (
    <dialog
      ref={ref}
      aria-label={name}
      className={drawer ? "drawer" : ""}
      onCancel={(e) => {
        e.preventDefault();
        close();
      }}
    >
      <div className="row spread dialog-head">
        <h2>{name}</h2>
        <button aria-label="关闭" onClick={close}>
          <X />
        </button>
      </div>
      {children}
    </dialog>
  );
}
export function Action({
  submit,
  children,
  text,
  danger = false,
  disabled = false,
}: {
  submit: (data: FormData) => Promise<unknown>;
  children?: ReactNode;
  text: string;
  danger?: boolean;
  disabled?: boolean;
}) {
  const { refresh } = useSession();
  const [busy, setBusy] = useState(false),
    [error, setError] = useState<unknown>();
  return (
    <form
      onSubmit={async (event) => {
        event.preventDefault();
        if (busy || disabled) return;
        const data = new FormData(event.currentTarget);
        setBusy(true);
        setError(undefined);
        try {
          await submit(data);
        } catch (e) {
          setError(e);
        } finally {
          setBusy(false);
          refresh();
        }
      }}
    >
      <fieldset disabled={busy}>
        {children}
        <Problem error={error} />
        <div className="row end">
          <button
            className={danger ? "danger" : "primary"}
            disabled={busy || disabled}
          >
            {busy ? "正在提交…" : text}
          </button>
        </div>
      </fieldset>
    </form>
  );
}
export const field = (data: FormData, key: string) =>
  String(data.get(key) ?? "").trim();
export const required = (data: FormData, key: string) => {
  const value = field(data, key);
  if (!value) throw new Error("请填写所有必填项");
  return value;
};
