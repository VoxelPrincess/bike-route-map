import { useCallback, useRef, useState } from 'react';
import { isLiveRouteResult } from '../api/routeApi';
import type { LiveRouteResult } from '../api/routeApi';
import type { Place } from '../types/place';

const HISTORY_KEY = 'bike-route-history';
const HISTORY_LIMIT = 3;
const unavailableMessage = 'Route history is unavailable in this browser.';

export type SavedRoute = { from: Place; to: Place; result: LiveRouteResult };
type HistoryState = { routes: SavedRoute[]; message: string | null };

function isPlace(value: unknown): value is Place {
  if (value === null || typeof value !== 'object' || !('coordinates' in value) || !('label' in value)) return false;
  const { coordinates, label } = value;
  return Array.isArray(coordinates) && coordinates.length === 2
    && coordinates.every((coordinate: unknown) => typeof coordinate === 'number' && Number.isFinite(coordinate))
    && Math.abs(coordinates[0]) <= 180 && Math.abs(coordinates[1]) <= 90
    && (label === null || typeof label === 'string');
}

function isSavedRoute(value: unknown): value is SavedRoute {
  return value !== null && typeof value === 'object'
    && 'from' in value && isPlace(value.from) && 'to' in value && isPlace(value.to)
    && 'result' in value && isLiveRouteResult(value.result);
}

function readHistory(): HistoryState {
  try {
    const stored = window.localStorage.getItem(HISTORY_KEY);
    if (stored === null) return { routes: [], message: null };
    const parsed: unknown = JSON.parse(stored);
    if (!Array.isArray(parsed) || !parsed.every(isSavedRoute)) {
      throw new Error('Invalid route history');
    }
    return { routes: parsed.slice(0, HISTORY_LIMIT), message: null };
  } catch {
    console.warn('[route] Could not read route history');
    return { routes: [], message: unavailableMessage };
  }
}

export function useRouteHistory() {
  const [history, setHistory] = useState(readHistory);
  const routes = useRef(history.routes);

  const save = useCallback((route: SavedRoute) => {
    const next = [route, ...routes.current].slice(0, HISTORY_LIMIT);
    try {
      const serialized = JSON.stringify(next);
      window.localStorage.setItem(HISTORY_KEY, serialized);
      if (window.localStorage.getItem(HISTORY_KEY) !== serialized) throw new Error('Route history was not saved');
      routes.current = next;
      setHistory({ routes: next, message: null });
    } catch {
      console.warn('[route] Could not save route history');
      setHistory({ routes: routes.current, message: unavailableMessage });
    }
  }, []);

  const clearHistory = useCallback(() => {
    try {
      window.localStorage.removeItem(HISTORY_KEY);
      routes.current = [];
      setHistory({ routes: [], message: null });
    } catch {
      console.warn('[route] Could not clear route history');
      setHistory({ routes: routes.current, message: unavailableMessage });
    }
  }, []);

  return { ...history, save, clearHistory };
}
