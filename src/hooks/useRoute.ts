import { useEffect, useLayoutEffect, useRef, useState } from 'react';
import { fetchRouteAB, isSampleMode, RouteRequestError } from '../api/routeApi';
import type { Coordinates, LiveRouteResult, RouteResult } from '../api/routeApi';

const routeFailureMessage = 'Could not build the route. Please try again later.';
const availabilityMessage = 'Could not check route availability. Please try again later.';
const expectedErrors = new Map([
  ['route_busy', 'Other routes are being built. Please try again shortly.'],
  ['route_rate_limited', 'Too many route requests.'],
  ['quota_check_rate_limited', 'The service is temporarily busy.'],
  ['browser_quota_exhausted', 'You have reached your route request limit.'],
  ['public_quota_exhausted', 'The daily route limit has been reached.'],
  ['quota_store_unavailable', availabilityMessage],
  ['routes_disabled', 'Route planning is currently unavailable.'],
  ['ors_not_configured', 'Route planning is currently unavailable.'],
  ['client_id_required', 'This browser could not be identified for route planning.'],
  ['client_id_unavailable', availabilityMessage],
]);
const countdownCodes = new Set(['route_rate_limited', 'quota_check_rate_limited']);
const dailyCodes = new Set(['browser_quota_exhausted', 'public_quota_exhausted']);

type RouteState = {
  selection: string | null;
  requestId: number;
  phase: 'idle' | 'loading' | 'ready' | 'error';
  result: RouteResult | null;
  message: string | null;
  retryAt: number | null;
  retryKind: 'countdown' | 'daily' | null;
  origin: 'request' | 'history' | null;
};

function localDay(value: Date): string {
  return `${value.getFullYear()}-${value.getMonth()}-${value.getDate()}`;
}

function formatClock(value: Date): string {
  return `${String(value.getHours()).padStart(2, '0')}:${String(value.getMinutes()).padStart(2, '0')}`;
}

function ceilToMinute(retryAt: number): Date {
  const minuteMs = 60_000;
  return new Date(Math.ceil(retryAt / minuteMs) * minuteMs);
}

function formatDailyRetry(retryAt: number, now: number): string {
  const target = ceilToMinute(retryAt);
  const current = new Date(now);
  const time = formatClock(target);
  if (localDay(target) === localDay(current)) return `Try again after ${time}.`;
  const tomorrow = new Date(current);
  tomorrow.setDate(current.getDate() + 1);
  if (localDay(target) === localDay(tomorrow)) return `Try again tomorrow after ${time}.`;
  const date = target.toLocaleDateString('en-GB', { day: 'numeric', month: 'short', year: 'numeric' });
  return `Try again on ${date} after ${time}.`;
}

function retryHint(kind: RouteState['retryKind'], retryAt: number | null, now: number): string | null {
  if (kind === null || retryAt === null || now >= retryAt) return null;
  if (kind === 'daily') return formatDailyRetry(retryAt, now);
  const seconds = Math.max(1, Math.ceil((retryAt - now) / 1000));
  return seconds === 1 ? 'Try again in 1 second.' : `Try again in ${seconds} seconds.`;
}

function retryDeadline(now: number, retryAfterSeconds: number): number | null {
  const retryAt = now + retryAfterSeconds * 1000;
  return Number.isFinite(retryAt) && !Number.isNaN(new Date(retryAt).getTime()) ? retryAt : null;
}

function waitForRetry(code: string, retryAfterSeconds: number | null, now: number): Pick<RouteState, 'retryAt' | 'retryKind'> {
  if (retryAfterSeconds === null) return { retryAt: null, retryKind: null };
  const retryAt = retryDeadline(now, retryAfterSeconds);
  if (retryAt === null) return { retryAt: null, retryKind: null };
  if (countdownCodes.has(code)) return { retryAt, retryKind: 'countdown' };
  if (dailyCodes.has(code)) return { retryAt, retryKind: 'daily' };
  return { retryAt: null, retryKind: null };
}

export function useRoute(from: Coordinates | null, to: Coordinates | null) {
  const selection = from && to ? JSON.stringify([from, to]) : null;
  const generation = useRef(0);
  const controller = useRef<AbortController | null>(null);
  const savedSelection = useRef<string | null>(null);
  const [attempt, setAttempt] = useState(0);
  const [now, setNow] = useState(() => Date.now());
  const [state, setState] = useState<RouteState>({
    selection: null, requestId: 0, phase: 'idle', result: null, message: null, retryAt: null, retryKind: null, origin: null,
  });

  useLayoutEffect(() => {
    if (state.retryAt === null) return;
    const retryAt = state.retryAt;
    const stopIfDue = () => {
      const current = Date.now();
      setNow(current);
      return current >= retryAt;
    };
    if (stopIfDue()) return;
    const timer = window.setInterval(() => {
      if (stopIfDue()) window.clearInterval(timer);
    }, 1000);
    const timeout = window.setTimeout(() => {
      stopIfDue();
      window.clearInterval(timer);
    }, Math.max(0, retryAt - Date.now()));
    return () => {
      window.clearInterval(timer);
      window.clearTimeout(timeout);
    };
  }, [state.retryAt]);

  useEffect(() => {
    if (selection !== null && savedSelection.current === selection) return;
    savedSelection.current = null;
    const requestId = ++generation.current;
    const abort = new AbortController();
    controller.current = abort;
    if (!selection) {
      setState({ selection, requestId, phase: 'idle', result: null, message: null, retryAt: null, retryKind: null, origin: null });
    } else {
      const [start, end] = JSON.parse(selection) as [Coordinates, Coordinates];
      const sample = isSampleMode();
      const backendConfigured = Boolean((import.meta.env.VITE_API_BASE as string | undefined)?.trim().replace(/\/+$/, ''));
      setState({ selection, requestId, phase: 'loading', result: null, message: null, retryAt: null, retryKind: null, origin: null });
      fetchRouteAB(start, end, abort.signal).then(result => {
        if (abort.signal.aborted || requestId !== generation.current) return;
        if (result.status === 'partial') {
          console.warn('[route] Surface unavailable', { code: result.error.code, message: result.error.message });
        }
        if (result.status === 'ok') {
          console.groupCollapsed('[route] Surface breakdown (ORS)');
          console.table(result.surface.summary.map(row => ({
            code: row.surface_code,
            surface: row.surface,
            distance_km: Number((row.distance_m / 1000).toFixed(3)),
            percent: row.percent,
          })));
          console.info(`Route surface segments: ${result.surface.segments.length}`);
          console.groupEnd();
        }
        setState({ selection, requestId, phase: 'ready', result, message: null, retryAt: null, retryKind: null, origin: 'request' });
      }).catch(error => {
        if (abort.signal.aborted || requestId !== generation.current) return;
        const code = error instanceof RouteRequestError ? error.code : 'route_failed';
        const diagnostic = error instanceof RouteRequestError ? error.message : 'Could not load the route. Please try again.';
        const message = sample ? diagnostic : code === 'backend_not_configured' && !backendConfigured
          ? 'Live routing is not configured.' : expectedErrors.get(code) ?? routeFailureMessage;
        if (sample || !expectedErrors.has(code)) {
          console.error('[route] Request failed', { code, message: diagnostic });
        }
        const receivedAt = Date.now();
        const retryAfterSeconds = error instanceof RouteRequestError ? error.retryAfterSeconds : null;
        setNow(receivedAt);
        setState({ selection, requestId, phase: 'error', result: null, message, origin: null,
          ...waitForRetry(sample ? '' : code, sample ? null : retryAfterSeconds, receivedAt) });
      });
    }
    return () => { abort.abort(); };
  }, [selection, attempt]);

  function clear() {
    ++generation.current;
    controller.current?.abort();
    savedSelection.current = null;
    setState({ selection: null, requestId: generation.current, phase: 'idle', result: null, message: null,
      retryAt: null, retryKind: null, origin: null });
  }

  function openSaved(from: Coordinates, to: Coordinates, result: LiveRouteResult) {
    ++generation.current;
    controller.current?.abort();
    const saved = JSON.stringify([from, to]);
    savedSelection.current = saved;
    setState({ selection: saved, requestId: generation.current, phase: 'ready', result, message: null,
      retryAt: null, retryKind: null, origin: 'history' });
  }

  function retry() {
    if (state.phase === 'error' && state.retryAt !== null && Date.now() < state.retryAt) return;
    ++generation.current;
    controller.current?.abort();
    setState({ selection, requestId: generation.current, phase: 'loading', result: null, message: null,
      retryAt: null, retryKind: null, origin: null });
    setAttempt(value => value + 1);
  }

  // Hide the old route during the render before the new selection's effect runs.
  const current: RouteState = state.selection === selection ? state : {
    selection, requestId: generation.current, phase: selection ? 'loading' : 'idle', result: null, message: null,
    retryAt: null, retryKind: null, origin: null,
  };
  const hint = current.phase === 'error' ? retryHint(current.retryKind, current.retryAt, now) : null;
  return {
    ...current,
    message: hint && current.message ? `${current.message} ${hint}` : current.message,
    retryReady: current.retryAt === null || now >= current.retryAt,
    clear,
    openSaved,
    retry,
  };
}
