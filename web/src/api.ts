import { createContext, useContext, useEffect, useState } from "react";
import type { Actor, Project } from "./types";

export const id = encodeURIComponent;
export const json = (value: unknown) => JSON.stringify(value, null, 2);
export class HttpError extends Error {
  constructor(
    public status: number,
    message: string,
    public details: unknown,
  ) {
    super(message);
  }
}

export class Client {
  private uncertain = new Map<string, string>();
  constructor(private token: string) {}
  private async request(path: string, options: RequestInit = {}) {
    const response = await fetch("/v1" + path, {
      ...options,
      redirect: "error",
      cache: "no-store",
      headers: { Authorization: "Bearer " + this.token, ...options.headers },
    });
    if (!response.ok) {
      const problem = await response.json().catch(() => ({}));
      throw new HttpError(
        response.status,
        problem.message || response.statusText,
        problem.details ?? problem.detail,
      );
    }
    return response;
  }
  async get<T>(path: string, signal?: AbortSignal): Promise<T> {
    const response = await this.request(path, { signal });
    return response.json();
  }
  async artifact(digest: string) {
    return (await this.request("/artifacts/" + id(digest))).text();
  }
  async write<T = unknown>(
    path: string,
    payload: unknown,
    match: string,
    method = "POST",
  ): Promise<T> {
    const body = JSON.stringify(payload);
    const signature = json([method, path, match, body]);
    const key = this.uncertain.get(signature) ?? crypto.randomUUID();
    this.uncertain.set(signature, key);
    try {
      const response = await this.request(path, {
        method,
        body,
        headers: {
          "Content-Type": "application/json",
          "If-Match": match,
          "Idempotency-Key": key,
        },
      });
      const data = await response.json();
      this.uncertain.delete(signature);
      return data;
    } catch (error) {
      if (error instanceof HttpError && error.status < 500)
        this.uncertain.delete(signature);
      throw error;
    }
  }
  // A snapshot signals a full read. Only consumed IDs advance the reconnect cursor.
  async follow(
    last: number,
    signal: AbortSignal,
    onEvent: (seq: number) => void,
  ) {
    const response = await this.request("/events?follow=true", {
      signal,
      headers: {
        Accept: "text/event-stream",
        ...(last ? { "Last-Event-ID": String(last) } : {}),
      },
    });
    if (!response.body) throw new Error("没有事件流");
    const reader = response.body
      .pipeThrough(new TextDecoderStream())
      .getReader();
    let buffer = "";
    try {
      while (!signal.aborted) {
        const { value, done } = await reader.read();
        if (done) break;
        const frames = (buffer + value).split(/\r?\n\r?\n/);
        buffer = frames.pop()!;
        for (const frame of frames) {
          const seq = frame.match(/^id:\s*(\d+)\s*$/m);
          if (!seq) continue;
          if (/^event:\s*snapshot\s*$/m.test(frame)) {
            const snapshot = JSON.parse(
              frame.match(/^data:\s*(.+)$/m)?.[1] ?? "{}",
            );
            last = Math.min(
              Number(seq[1]),
              snapshot.latest_seq ?? Number(seq[1]),
            );
          } else if (Number(seq[1]) > last) last = Number(seq[1]);
          else continue;
          onEvent(last);
        }
      }
    } finally {
      await reader.cancel();
    }
  }
}

type Session = {
  api: Client;
  actor: Actor;
  project: Project;
  tick: number;
  refresh: () => void;
};
export const Context = createContext<Session | null>(null);
export function useSession() {
  return useContext(Context)!;
}

export function useData<T>(path: string | null): { data?: T; error?: unknown } {
  const { api, tick } = useSession();
  const [state, set] = useState<{ path: string; data?: T; error?: unknown }>();
  useEffect(() => {
    if (!path) return;
    const control = new AbortController();
    api.get<T>(path, control.signal).then(
      (data) => {
        if (!control.signal.aborted) set({ path, data });
      },
      (error) => {
        if (!control.signal.aborted) set({ path, error });
      },
    );
    return () => control.abort();
  }, [api, path, tick]);
  return state && state.path === path ? state : {};
}
