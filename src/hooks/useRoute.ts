import { useEffect, useRef, useState } from 'react';
import { fetchRouteAB, isSampleMode, RouteRequestError } from '../api/routeApi';
import type { Coordinates, RouteResult } from '../api/routeApi';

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

type RouteState = {
  selection: string | null;
  requestId: number;
  phase: 'idle' | 'loading' | 'ready' | 'error';
  result: RouteResult | null;
  message: string | null;
};

export function useRoute(from: Coordinates | null, to: Coordinates | null) {
  const selection = from && to ? JSON.stringify([from, to]) : null;
  const generation = useRef(0);
  const controller = useRef<AbortController | null>(null);
  const [attempt, setAttempt] = useState(0);
  const [state, setState] = useState<RouteState>({
    selection: null, requestId: 0, phase: 'idle', result: null, message: null,
  });

  useEffect(() => {
    const requestId = ++generation.current;
    const abort = new AbortController();
    controller.current = abort;
    if (!selection) {
      setState({ selection, requestId, phase: 'idle', result: null, message: null });
    } else {
      const [start, end] = JSON.parse(selection) as [Coordinates, Coordinates];
      const sample = isSampleMode();
      const backendConfigured = Boolean((import.meta.env.VITE_API_BASE as string | undefined)?.trim().replace(/\/+$/, ''));
      setState({ selection, requestId, phase: 'loading', result: null, message: null });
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
        setState({ selection, requestId, phase: 'ready', result, message: null });
      }).catch(error => {
        if (abort.signal.aborted || requestId !== generation.current) return;
        const code = error instanceof RouteRequestError ? error.code : 'route_failed';
        const diagnostic = error instanceof RouteRequestError ? error.message : 'Could not load the route. Please try again.';
        const message = sample ? diagnostic : code === 'backend_not_configured' && !backendConfigured
          ? 'Live routing is not configured.' : expectedErrors.get(code) ?? routeFailureMessage;
        if (sample || !expectedErrors.has(code)) {
          console.error('[route] Request failed', { code, message: diagnostic });
        }
        setState({ selection, requestId, phase: 'error', result: null,
          message });
      });
    }
    return () => { abort.abort(); };
  }, [selection, attempt]);

  function clear() {
    ++generation.current;
    controller.current?.abort();
    setState({ selection: null, requestId: generation.current, phase: 'idle', result: null, message: null });
  }

  function retry() {
    ++generation.current;
    controller.current?.abort();
    setState({ selection, requestId: generation.current, phase: 'loading', result: null, message: null });
    setAttempt(value => value + 1);
  }

  // Hide the old route during the render before the new selection's effect runs.
  const current: RouteState = state.selection === selection ? state : {
    selection, requestId: generation.current, phase: selection ? 'loading' : 'idle', result: null, message: null,
  };
  return { ...current, clear, retry };
}
