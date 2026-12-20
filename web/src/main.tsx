import { createRoot } from "react-dom/client";
import { useState, useEffect } from "react";
import {
  PanelsTopLeft,
  Workflow,
  ClipboardCheck,
  RefreshCw,
  LogOut,
  Ship,
  ArrowRight,
  GitBranch,
} from "lucide-react";
import { Client, Context } from "./api";
import type { Actor, Project } from "./types";
import { Problem, label, required } from "./shared";
import { Review } from "./review";
import { Pipeline } from "./pipeline";
import { Acceptance } from "./acceptance";
import "./style.css";

const views = [
  ["方案评审", PanelsTopLeft, Review],
  ["流水线态势", Workflow, Pipeline],
  ["交付验收单", ClipboardCheck, Acceptance],
] as const;
function Brand() {
  return (
    <div className="brand">
      <span>
        <Ship size={23} />
      </span>
      ForgeCruise
    </div>
  );
}
type Login = { api: Client; actor: Actor; project: Project };
function App() {
  const [session, setSession] = useState<Login>(),
    [error, setError] = useState<unknown>(),
    [busy, setBusy] = useState(false);
  if (session)
    return <Workspace {...session} leave={() => setSession(undefined)} />;
  return (
    <main className="login">
      <div className="card">
        <Brand />
        <h1>连接本地控制面</h1>
        <p>
          使用个人令牌进入项目。令牌仅在此页面内存中保留，刷新后需重新连接。
        </p>
        <form
          onSubmit={async (e) => {
            e.preventDefault();
            setError(undefined);
            setBusy(true);
            try {
              const api = new Client(
                required(new FormData(e.currentTarget), "token"),
              );
              const actor = await api.get<Actor>("/me");
              const project = (await api.get<Project[]>("/projects")).find(
                (p) => p.project_id === actor.project_id,
              );
              if (!project)
                throw new Error("未找到授权项目，请先通过 CLI 初始化项目。");
              setSession({ api, actor, project });
            } catch (error) {
              setError(error);
            } finally {
              setBusy(false);
            }
          }}
        >
          <label>
            个人令牌
            <input
              autoFocus
              required
              autoComplete="off"
              type="password"
              name="token"
            />
          </label>
          <Problem error={error} />
          <button disabled={busy} className="primary">
            {busy ? "正在连接…" : "连接项目"} <ArrowRight />
          </button>
        </form>
      </div>
    </main>
  );
}
function Workspace({
  api,
  actor,
  project,
  leave,
}: Login & { leave: () => void }) {
  const [view, setView] = useState(0),
    [tick, setTick] = useState(0),
    [online, setOnline] = useState(false),
    [seq, setSeq] = useState(0);
  const refresh = () => setTick((n) => n + 1);
  useEffect(() => {
    const controller = new AbortController();
    let last = 0,
      retry: number,
      update: number | undefined;
    async function connect() {
      try {
        await api.follow(last, controller.signal, (n) => {
          last = n;
          setSeq(n);
          setOnline(true);
          update ??= window.setTimeout(() => {
            refresh();
            update = undefined;
          }, 350);
        });
      } catch {
        /* Fetch may fail while the daemon restarts. */
      }
      if (controller.signal.aborted) return;
      setOnline(false);
      retry = window.setTimeout(connect, 2000);
    }
    void connect();
    const fallback = window.setInterval(refresh, 30000);
    return () => {
      controller.abort();
      clearTimeout(retry);
      clearTimeout(update);
      clearInterval(fallback);
    };
  }, [api]);
  const [title, , View] = views[view];
  useEffect(() => {
    document.title = "ForgeCruise · " + title;
  }, [title]);
  return (
    <Context.Provider value={{ api, actor, project, tick, refresh }}>
      <header>
        <div className="wrap row">
          <Brand />
          <nav aria-label="项目视图">
            {views.map(([name, Icon], i) => (
              <button
                key={name}
                aria-current={i === view ? "page" : undefined}
                onClick={() => setView(i)}
              >
                <Icon />
                {name}
              </button>
            ))}
          </nav>
          <div className="identity row">
            <span>
              {actor.actor_id} · {label(actor.role)}
            </span>
            <button aria-label="断开连接" onClick={leave}>
              <LogOut />
            </button>
          </div>
        </div>
      </header>
      <main className="wrap">
        <div className="row spread heading">
          <div>
            <div className="row muted">
              <GitBranch />
              {project.name} / {project.vcs_adapter}
            </div>
            <h1>{title}</h1>
          </div>
          <div className="row">
            <span className={"signal " + (online ? "live" : "")}>
              {online ? "已同步 #" + seq : "实时连接重试中"}
            </span>
            <button aria-label="刷新" onClick={refresh}>
              <RefreshCw />
            </button>
          </div>
        </div>
        <View />
      </main>
    </Context.Provider>
  );
}
createRoot(document.getElementById("root")!).render(<App />);
