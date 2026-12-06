import { useEffect, useRef, useState } from "react";
import { api } from "../services/api";
import type { Job, PathPending } from "../types/api";
import { JOB_POLL } from "./config";
import { useApi, type ApiState } from "./useApi";

export const jobFinished = (job: Job) => job.status === "succeeded" || job.status === "failed" || job.status === "cancelled";

const MAX_FAILED_POLLS = 5;

interface Polled {
  id: number;
  job: Job | null;
  error: Error | null;
}

/**
 * Follows a backend job until it finishes, polling GET /jobs/{id}: soon at first, then less often.
 * ``onFinish`` runs once when it has finished. Returns the latest state (``start`` until the first poll).
 */
export function useJob(start: Job | null, onFinish?: (job: Job) => void): { job: Job | null; error: Error | null } {
  const [polled, setPolled] = useState<Polled | null>(null);
  const finish = useRef(onFinish);
  useEffect(() => {
    finish.current = onFinish;
  });
  const id = start?.id ?? null;

  useEffect(() => {
    if (start === null) return;
    if (jobFinished(start)) {
      const done = setTimeout(() => finish.current?.(start), 0);
      return () => clearTimeout(done);
    }
    const ctrl = new AbortController();
    let delay: number = JOB_POLL.firstMs;
    let failures = 0;
    let timer: ReturnType<typeof setTimeout> | undefined;
    const next = () => {
      delay = Math.min(delay * 2, JOB_POLL.maxMs);
      timer = setTimeout(poll, delay);
    };
    const poll = () => {
      api.getJob(start.id, ctrl.signal)
        .then((job) => {
          if (ctrl.signal.aborted) return;
          failures = 0;
          setPolled({ id: start.id, job, error: null });
          if (jobFinished(job)) finish.current?.(job);
          else next();
        })
        .catch((e: unknown) => {
          if (ctrl.signal.aborted) return;
          if (++failures < MAX_FAILED_POLLS) next();
          else setPolled({ id: start.id, job: null, error: e instanceof Error ? e : new Error("Unexpected error") });
        });
    };
    timer = setTimeout(poll, delay);
    return () => {
      ctrl.abort();
      clearTimeout(timer);
    };
    // ``start`` is identified by its id; a new job starts a new poll.
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [id]);

  const current = polled !== null && polled.id === id ? polled : null;
  return { job: current?.job ?? start, error: current?.error ?? null };
}

export function isPending<T extends object>(data: T | PathPending): data is PathPending {
  return "job" in data;
}

const MAX_RELOADS = 3;

/**
 * Loads something the backend may still be calculating: a 202 response carries the job, which is
 * followed until it finishes, then the data is loaded again. ``calculating`` is true meanwhile.
 */
export function usePathOrJob<T extends object>(load: (signal: AbortSignal) => Promise<T | PathPending>, key: string):
  ApiState<T> & { calculating: boolean; jobFailed: boolean } {
  // reloads after a finished job, counted per key (claim and data version)
  const [counted, setCounted] = useState({ key, n: 0 });
  const reloads = counted.key === key ? counted.n : 0;
  const res = useApi(load, `${key}#${reloads}`);
  const pending = res.data !== null && isPending(res.data) ? res.data.job : null;
  const { job, error } = useJob(pending, (j) => {
    if (j.status !== "succeeded") return;
    setCounted((c) => {
      const n = c.key === key ? c.n : 0;
      return { key, n: n < MAX_RELOADS ? n + 1 : n };
    });
  });
  // still 202 after the job succeeded MAX_RELOADS times: give up rather than poll forever
  const gaveUp = pending !== null && job?.status === "succeeded" && reloads >= MAX_RELOADS && !res.loading;
  const jobFailed = Boolean(error) || gaveUp || (job !== null && (job.status === "failed" || job.status === "cancelled"));
  const calculating = pending !== null && !jobFailed;
  const data = res.data !== null && !isPending(res.data) ? res.data : null;
  return { data, error: res.error, loading: res.loading, reload: res.reload, calculating, jobFailed };
}
