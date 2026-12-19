import type { Feature, LineString } from 'geojson';

export type Coordinates = [number, number];
export type RouteFeature = Feature<LineString, {
  distance_m: number;
  duration_s: number;
  source: 'ors';
}>;
export type SurfaceData = {
  source: 'ors.extra_info.surface';
  summary: { surface_code: number; surface: string; distance_m: number; percent: number }[];
  segments: { surface_code: number; surface: string; index_start: number; index_end: number }[];
};
export type ApiError = { code: string; message: string };
export type LiveRouteResult =
  | { status: 'ok'; mode: 'live'; route: RouteFeature; surface: SurfaceData; error: null }
  | { status: 'partial'; mode: 'live'; route: RouteFeature; surface: null; error: ApiError };
export type SampleRouteResult = {
  status: 'sample'; mode: 'sample';
  route: Feature<LineString, { distance_m: number | null; duration_s: number | null; source: 'sample' }>;
  surface: null; error: null;
};
export type RouteResult = LiveRouteResult | SampleRouteResult;

export class RouteRequestError extends Error {
  readonly code: string;
  readonly retryAfterSeconds: number | null;
  constructor(code: string, message: string, retryAfterSeconds: number | null = null) {
    super(message);
    this.name = 'RouteRequestError';
    this.code = code;
    this.retryAfterSeconds = retryAfterSeconds;
  }
}

export function parseRetryAfterSeconds(value: string | null): number | null {
  if (value === null) return null;
  const trimmed = value.trim();
  if (!/^[1-9]\d*$/.test(trimmed)) return null;
  const seconds = Number(trimmed);
  return Number.isSafeInteger(seconds) ? seconds : null;
}

const record = (value: unknown): value is Record<string, unknown> =>
  value !== null && typeof value === 'object' && !Array.isArray(value);
const finite = (value: unknown): value is number => typeof value === 'number' && Number.isFinite(value);
const nonnegative = (value: unknown): value is number => finite(value) && value >= 0;
const integer = (value: unknown): value is number => finite(value) && Number.isInteger(value);

function isGeometry(value: unknown): value is LineString {
  return record(value) && value.type === 'LineString' && Array.isArray(value.coordinates)
    && value.coordinates.length >= 2 && value.coordinates.every(point =>
      Array.isArray(point) && point.length >= 2 && point.every(finite)
      && Math.abs(point[0]) <= 180 && Math.abs(point[1]) <= 90);
}

function isRoute(value: unknown): value is RouteFeature {
  return record(value) && value.type === 'Feature' && isGeometry(value.geometry)
    && record(value.properties) && value.properties.source === 'ors'
    && finite(value.properties.distance_m) && value.properties.distance_m > 0
    && nonnegative(value.properties.duration_s);
}

function isError(value: unknown): value is ApiError {
  return record(value) && typeof value.code === 'string' && value.code.length > 0
    && typeof value.message === 'string' && value.message.length > 0;
}

function isSurfaceSummaryRow(value: unknown): value is SurfaceData['summary'][number] {
  return record(value) && integer(value.surface_code)
    && typeof value.surface === 'string' && nonnegative(value.distance_m)
    && nonnegative(value.percent) && value.percent <= 100;
}

function isSurfaceSegment(value: unknown): value is SurfaceData['segments'][number] {
  return record(value) && integer(value.surface_code)
    && typeof value.surface === 'string' && integer(value.index_start) && value.index_start >= 0
    && integer(value.index_end) && value.index_end > value.index_start;
}

function isSurface(value: unknown, pointCount: number): value is SurfaceData {
  if (!record(value) || value.source !== 'ors.extra_info.surface'
    || !Array.isArray(value.summary) || value.summary.length === 0
    || !value.summary.every(isSurfaceSummaryRow)
    || !Array.isArray(value.segments) || value.segments.length === 0
    || !value.segments.every(isSurfaceSegment)) return false;

  const summaryCodes = new Set(value.summary.map(row => row.surface_code));
  if (summaryCodes.size !== value.summary.length) return false;

  let nextStart = 0;
  const segmentCodes = new Set<number>();
  for (const segment of value.segments) {
    if (segment.index_start !== nextStart || segment.index_end >= pointCount) return false;
    nextStart = segment.index_end;
    segmentCodes.add(segment.surface_code);
  }

  return nextStart === pointCount - 1
    && segmentCodes.size === summaryCodes.size
    && [...summaryCodes].every(code => segmentCodes.has(code));
}

function invalidResponse(): never {
  throw new RouteRequestError('invalid_response', 'The routing service returned an invalid response. Please try again.');
}

export function isLiveRouteResult(value: unknown): value is LiveRouteResult {
  if (!record(value) || value.mode !== 'live' || !isRoute(value.route)) return false;
  if (value.status === 'partial') return value.surface === null && isError(value.error);
  return value.status === 'ok' && value.error === null
    && isSurface(value.surface, value.route.geometry.coordinates.length);
}

function parseLiveResult(value: unknown, response: Response): LiveRouteResult {
  if (!record(value) || value.mode !== 'live') return invalidResponse();
  if (!response.ok) {
    if (value.status === 'error' && value.route === null && value.surface === null && isError(value.error)) {
      throw new RouteRequestError(
        value.error.code,
        value.error.message,
        parseRetryAfterSeconds(response.headers.get('Retry-After')),
      );
    }
    return invalidResponse();
  }
  if (response.status !== 200 || !isLiveRouteResult(value)) return invalidResponse();
  if (value.status === 'partial') {
    return { status: 'partial', mode: 'live', route: value.route, surface: null, error: value.error };
  }
  if (value.status === 'ok') {
    return { status: 'ok', mode: 'live', route: value.route, surface: value.surface, error: null };
  }
  return invalidResponse();
}

function parseSample(value: unknown): SampleRouteResult {
  const feature = record(value) && value.type === 'FeatureCollection'
    && Array.isArray(value.features) ? value.features[0] : null;
  if (!record(feature) || feature.type !== 'Feature' || !isGeometry(feature.geometry)) {
    throw new RouteRequestError('sample_invalid', 'The demo route is invalid. Please reload the page.');
  }
  const summary = record(feature.properties) && record(feature.properties.summary)
    ? feature.properties.summary : {};
  return {
    status: 'sample', mode: 'sample', surface: null, error: null,
    route: { type: 'Feature', geometry: feature.geometry, properties: {
      source: 'sample',
      distance_m: finite(summary.distance) && summary.distance > 0 ? summary.distance : null,
      duration_s: nonnegative(summary.duration) ? summary.duration : null,
    } },
  };
}

export function isSampleMode(): boolean {
  return import.meta.env.VITE_USE_SAMPLE === '1';
}

function normalizeClientId(value: string): string | null {
  const trimmed = value.trim();
  const normalized = (trimmed.startsWith('{') && trimmed.endsWith('}')
    ? trimmed.slice(1, -1) : trimmed).toLowerCase();
  return normalized.length === 36
    && /^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$/.test(normalized)
    ? normalized : null;
}

function routeClientId(): string {
  const unavailable = () => new RouteRequestError(
    'client_id_unavailable',
    'This browser could not store its route client ID. Please allow site data and try again.',
  );
  let stored: string | null;
  try {
    stored = window.localStorage.getItem('bike-route-client-id');
    if (stored === null) {
      const generated = crypto.randomUUID();
      window.localStorage.setItem('bike-route-client-id', generated);
      stored = window.localStorage.getItem('bike-route-client-id');
      if (stored !== generated) throw unavailable();
    }
  } catch {
    throw unavailable();
  }
  const normalized = normalizeClientId(stored);
  if (normalized === null) throw unavailable();
  return normalized;
}

export async function fetchRouteAB(start: Coordinates, end: Coordinates, signal: AbortSignal): Promise<RouteResult> {
  const sample = isSampleMode();
  const base = (import.meta.env.VITE_API_BASE as string | undefined)?.trim().replace(/\/+$/, '');
  if (!sample && !base) {
    throw new RouteRequestError('backend_not_configured', 'Live routing is not configured.');
  }
  const clientId = sample ? '' : routeClientId();
  try {
    const response = sample
      ? await fetch('/sample-route.json', { signal, cache: 'no-store' })
      : await fetch(`${base}/api/v1/route`, {
        method: 'POST', signal, headers: { 'Content-Type': 'application/json', 'X-Route-Client': clientId },
        body: JSON.stringify({ start, end, profile: 'cycling-regular' }),
      });
    if (sample && !response.ok) {
      throw new RouteRequestError('sample_unavailable', 'The demo route could not be loaded. Please try again.');
    }
    const payload: unknown = await response.json().catch(() => {
      throw new RouteRequestError('invalid_response', sample
        ? 'The demo route could not be read.'
        : 'The routing service returned an unreadable response. Please try again.');
    });
    return sample ? parseSample(payload) : parseLiveResult(payload, response);
  } catch (error) {
    if (signal.aborted) throw new DOMException('Request cancelled', 'AbortError');
    if (error instanceof RouteRequestError) throw error;
    throw new RouteRequestError('network_error', sample
      ? 'The demo route could not be loaded. Please try again.'
      : 'Cannot reach the routing service. Please try again.');
  }
}
