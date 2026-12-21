import type { ReactNode } from 'react';
import { useState } from 'react';
import { act, fireEvent, render, screen, waitFor, within } from '@testing-library/react';
import { beforeEach, expect, it, vi } from 'vitest';
import Map from './Map';
import type { Place } from '../types/place';
import { deferred, jsonResponse, liveResult, partialResult, sampleRoute } from '../test/routeFixtures';

// Simulate Leaflet's immutable GeoJSON data: updates require a new component key.
vi.mock('react-leaflet', () => ({
  MapContainer: ({ children }: { children: ReactNode }) => <div>{children}</div>,
  Pane: ({ children }: { children: ReactNode }) => <div>{children}</div>,
  TileLayer: ({ attribution, url, eventHandlers }: {
    attribution: string;
    url: string;
    eventHandlers?: {
      loading?: () => void;
      tileerror?: (event: { coords: { x: number; y: number; z: number } }) => void;
      tileload?: (event: { coords: { x: number; y: number; z: number } }) => void;
      tileunload?: (event: { coords: { x: number; y: number; z: number } }) => void;
      load?: () => void;
    };
  }) => {
    const tileA = { coords: { x: 1, y: 2, z: 3 } };
    const tileB = { coords: { x: 4, y: 5, z: 6 } };
    return (
      <>
        <div data-testid="tile-layer" data-attribution={attribution} data-url={url} />
        <button onClick={() => eventHandlers?.loading?.()}>Layer loading</button>
        <button onClick={() => eventHandlers?.tileerror?.(tileA)}>Fail tile A</button>
        <button onClick={() => eventHandlers?.tileerror?.(tileB)}>Fail tile B</button>
        <button onClick={() => eventHandlers?.tileunload?.(tileA)}>Unload tile A</button>
        <button onClick={() => eventHandlers?.tileload?.(tileA)}>Load tile A</button>
        <button onClick={() => eventHandlers?.tileload?.(tileB)}>Load tile B</button>
        <button onClick={() => eventHandlers?.load?.()}>Layer loaded</button>
      </>
    );
  },
  Marker: ({ children, position }: { children: ReactNode; position: [number, number] }) => (
    <div data-testid="map-marker" data-position={JSON.stringify(position)}>{children}</div>
  ),
  Tooltip: ({ children, pane }: { children: ReactNode; pane?: string }) => <div data-pane={pane}>{children}</div>,
  GeoJSON: ({ data }: { data: unknown }) => {
    const [initial] = useState(data);
    return <div data-testid="route-line">{JSON.stringify(initial)}</div>;
  },
  Polyline: ({ children, positions, pathOptions }: { children?: ReactNode; positions: [number, number][]; pathOptions: { className?: string; color?: string; dashArray?: string; weight?: number } }) => (
    <div
      data-testid={pathOptions.className === 'route-halo' ? 'route-halo' : pathOptions.className === 'route-outline' ? 'route-outline' : 'route-line'}
      data-color={pathOptions.color}
      data-dasharray={pathOptions.dashArray}
      data-weight={pathOptions.weight}
      data-positions={JSON.stringify(positions)}
    >
      {children}
    </div>
  ),
}));

vi.mock('./MapClickHandler', () => ({
  default: ({ setFrom, setTo }: { setFrom: (place: Place) => void; setTo: (place: Place) => void }) => (
    <>
      <button onClick={() => setFrom({ coordinates: [24.94, 60.17], label: null })}>Select A</button>
      <button onClick={() => setTo({ coordinates: [24.96, 60.20], label: null })}>Select B</button>
      <button onClick={() => setTo({ coordinates: [24.97, 60.21], label: null })}>Change B</button>
    </>
  ),
}));

beforeEach(() => {
  window.localStorage.clear();
  vi.stubEnv('VITE_USE_SAMPLE', '0');
  vi.stubEnv('VITE_API_BASE', 'http://localhost:8000');
  vi.stubEnv('VITE_CARTO_API_KEY', 'test-carto-key');
});
const selectRoute = () => {
  fireEvent.click(screen.getByText('Select A'));
  fireEvent.click(screen.getByText('Select B'));
};

const savedRouteButtons = () => within(screen.getByRole('region', { name: 'Your routes' }))
  .queryAllByRole('listitem').map(item => within(item).getByRole('button'));

it('preserves sequential saves from two already open tabs after reload', async () => {
  const fetch = vi.fn().mockResolvedValueOnce(jsonResponse(liveResult(1000)))
    .mockResolvedValueOnce(jsonResponse(liveResult(2000)));
  vi.stubGlobal('fetch', fetch);
  const first = render(<Map />);
  const second = render(<Map />);
  const firstTab = within(first.container);
  const secondTab = within(second.container);

  fireEvent.click(firstTab.getByText('Select A'));
  fireEvent.click(firstTab.getByText('Select B'));
  await waitFor(() => expect(within(firstTab.getByRole('region', { name: 'Your routes' }))
    .getAllByRole('listitem')).toHaveLength(1));

  fireEvent.click(secondTab.getByText('Select A'));
  fireEvent.click(secondTab.getByText('Select B'));
  await waitFor(() => expect(within(secondTab.getByRole('region', { name: 'Your routes' }))
    .getAllByRole('listitem')).toHaveLength(2));

  first.unmount();
  second.unmount();
  fetch.mockClear();
  render(<Map />);
  expect(savedRouteButtons().map(button => button.textContent?.match(/\d\.\d{2} km/)?.[0]))
    .toEqual(['2.00 km', '1.00 km']);
  expect(fetch).not.toHaveBeenCalled();
});

it('keeps the latest three live routes, restores the list without fetching, and opens and resets a route', async () => {
  const fetch = vi.fn()
    .mockResolvedValueOnce(jsonResponse(liveResult(1000)))
    .mockResolvedValueOnce(jsonResponse(liveResult(2000)))
    .mockResolvedValueOnce(jsonResponse(liveResult(3000)))
    .mockResolvedValueOnce(jsonResponse(liveResult(4000)))
    .mockResolvedValueOnce(jsonResponse(liveResult(5000)))
    .mockResolvedValueOnce(jsonResponse(liveResult(6000)));
  vi.stubGlobal('fetch', fetch);
  const { unmount } = render(<Map />);
  expect(screen.getByText('Routes are saved in this browser.')).toBeTruthy();

  selectRoute();
  await waitFor(() => expect(savedRouteButtons()).toHaveLength(1));
  fireEvent.click(screen.getByText('Change B'));
  await waitFor(() => expect(savedRouteButtons()).toHaveLength(2));
  fireEvent.click(screen.getByText('Select B'));
  await waitFor(() => expect(savedRouteButtons()).toHaveLength(3));
  fireEvent.click(screen.getByText('Change B'));
  await waitFor(() => expect(savedRouteButtons()[0].textContent).toContain('4.00 km'));
  expect(savedRouteButtons().map(button => button.textContent?.match(/\d\.\d{2} km/)?.[0]))
    .toEqual(['4.00 km', '3.00 km', '2.00 km']);
  const stored = window.localStorage.getItem('bike-route-history');

  unmount();
  fetch.mockClear();
  render(<Map />);
  expect(savedRouteButtons()).toHaveLength(3);
  expect(screen.queryAllByTestId('map-marker')).toHaveLength(0);
  expect(screen.queryByTestId('route-line')).toBeNull();
  expect(screen.getByLabelText('Point A').textContent).toContain('Select point A');
  expect(screen.getByLabelText('Point B').textContent).toContain('Select point B');
  expect(fetch).not.toHaveBeenCalled();

  fireEvent.click(savedRouteButtons()[0]);
  expect(screen.getByLabelText('Route details').textContent).toBe('4.00 km·7 min');
  expect(screen.getAllByTestId('map-marker').map(marker => marker.dataset.position))
    .toEqual(['[60.17,24.94]', '[60.21,24.97]']);
  expect(screen.getByTestId('route-line')).toBeTruthy();
  expect(screen.getByRole('heading', { name: 'Surface breakdown' })).toBeTruthy();
  expect(fetch).not.toHaveBeenCalled();
  expect(window.localStorage.getItem('bike-route-history')).toBe(stored);

  fireEvent.click(screen.getByText('Select B'));
  await waitFor(() => expect(screen.getByLabelText('Route details').textContent).toBe('5.00 km·7 min'));
  expect(fetch).toHaveBeenCalledTimes(1);
  const updated = window.localStorage.getItem('bike-route-history');
  fireEvent.click(screen.getByRole('button', { name: 'Reset' }));
  expect(screen.queryByTestId('route-line')).toBeNull();
  expect(savedRouteButtons()).toHaveLength(3);
  expect(window.localStorage.getItem('bike-route-history')).toBe(updated);
  selectRoute();
  await waitFor(() => expect(screen.getByLabelText('Route details').textContent).toBe('6.00 km·7 min'));
  expect(fetch).toHaveBeenCalledTimes(2);
});

it('restores a partial route without fetching or adding a duplicate', async () => {
  vi.spyOn(console, 'warn').mockImplementation(() => {});
  const fetch = vi.fn().mockResolvedValue(jsonResponse(partialResult()));
  vi.stubGlobal('fetch', fetch);
  const { unmount } = render(<Map />);
  selectRoute();
  await waitFor(() => expect(savedRouteButtons()).toHaveLength(1));
  const stored = window.localStorage.getItem('bike-route-history');
  unmount();
  fetch.mockClear();

  render(<Map />);
  fireEvent.click(savedRouteButtons()[0]);
  expect(screen.getByLabelText('Route details').textContent).toBe('1.20 km·7 min');
  expect(screen.getByTestId('route-line')).toBeTruthy();
  expect(screen.getAllByTestId('map-marker')).toHaveLength(2);
  expect(screen.queryByRole('heading', { name: 'Surface breakdown' })).toBeNull();
  expect(screen.getByText(/Surface coverage unavailable/)).toBeTruthy();
  expect(fetch).not.toHaveBeenCalled();
  expect(window.localStorage.getItem('bike-route-history')).toBe(stored);
});

it('ignores a late response from an earlier request after opening history', async () => {
  const pending = deferred<Response>();
  const fetch = vi.fn().mockResolvedValueOnce(jsonResponse(liveResult(1200))).mockReturnValueOnce(pending.promise);
  vi.stubGlobal('fetch', fetch);
  render(<Map />); selectRoute();
  await waitFor(() => expect(savedRouteButtons()).toHaveLength(1));
  const stored = window.localStorage.getItem('bike-route-history');
  fireEvent.click(screen.getByRole('button', { name: 'Reset' }));
  selectRoute();
  expect(fetch).toHaveBeenCalledTimes(2);
  fireEvent.click(savedRouteButtons()[0]);
  expect(fetch.mock.calls[1][1].signal.aborted).toBe(true);
  await act(async () => { pending.resolve(jsonResponse(liveResult(9000))); });

  expect(screen.getByLabelText('Route details').textContent).toBe('1.20 km·7 min');
  expect(screen.getAllByTestId('map-marker').map(marker => marker.dataset.position))
    .toEqual(['[60.17,24.94]', '[60.2,24.96]']);
  expect(fetch).toHaveBeenCalledTimes(2);
  expect(window.localStorage.getItem('bike-route-history')).toBe(stored);
});

it('clears a retry countdown when a saved route is opened', async () => {
  const fetch = vi.fn().mockResolvedValueOnce(jsonResponse(liveResult()))
    .mockResolvedValueOnce(new Response(JSON.stringify({
      status: 'error', mode: 'live', route: null, surface: null,
      error: { code: 'route_rate_limited', message: 'Too many requests' },
    }), { status: 429, headers: { 'Retry-After': '60' } }));
  vi.stubGlobal('fetch', fetch);
  render(<Map />); selectRoute();
  await waitFor(() => expect(savedRouteButtons()).toHaveLength(1));
  fireEvent.click(screen.getByText('Change B'));
  expect((await screen.findByRole('alert')).textContent).toContain('Try again in');
  fireEvent.click(savedRouteButtons()[0]);
  expect(screen.queryByRole('alert')).toBeNull();
  expect(screen.queryByText(/Try again in/)).toBeNull();
  expect(screen.getByLabelText('Route details')).toBeTruthy();
  expect(fetch).toHaveBeenCalledTimes(2);
});

it('clears only route history and keeps the current route and client ID', async () => {
  const clientId = '12345678-1234-4abc-8def-123456789abc';
  window.localStorage.setItem('bike-route-client-id', clientId);
  vi.stubGlobal('fetch', vi.fn().mockResolvedValue(jsonResponse(liveResult())));
  render(<Map />); selectRoute();
  await waitFor(() => expect(savedRouteButtons()).toHaveLength(1));
  fireEvent.click(screen.getByRole('button', { name: 'Clear history' }));
  expect(window.localStorage.getItem('bike-route-history')).toBeNull();
  expect(window.localStorage.getItem('bike-route-client-id')).toBe(clientId);
  expect(savedRouteButtons()).toHaveLength(0);
  expect(screen.getByLabelText('Route details')).toBeTruthy();
  expect(screen.getByTestId('route-line')).toBeTruthy();
});

it('keeps saved history visible if it cannot be cleared', async () => {
  vi.stubGlobal('fetch', vi.fn().mockResolvedValue(jsonResponse(liveResult())));
  render(<Map />); selectRoute();
  await waitFor(() => expect(savedRouteButtons()).toHaveLength(1));
  const stored = window.localStorage.getItem('bike-route-history');
  vi.spyOn(Storage.prototype, 'removeItem').mockImplementation(() => { throw new Error('Storage unavailable'); });
  const warning = vi.spyOn(console, 'warn').mockImplementation(() => {});
  fireEvent.click(screen.getByRole('button', { name: 'Clear history' }));
  expect(savedRouteButtons()).toHaveLength(1);
  expect(window.localStorage.getItem('bike-route-history')).toBe(stored);
  expect(screen.getByRole('alert').textContent).toBe('Route history is unavailable in this browser.');
  expect(warning).toHaveBeenCalledWith('[route] Could not clear route history');
});

it('leaves the route visible and reports a history write failure', async () => {
  window.localStorage.setItem('bike-route-client-id', '12345678-1234-4abc-8def-123456789abc');
  vi.stubGlobal('fetch', vi.fn().mockResolvedValueOnce(jsonResponse(liveResult()))
    .mockResolvedValueOnce(jsonResponse(liveResult(2400))));
  render(<Map />); selectRoute();
  await waitFor(() => expect(savedRouteButtons()).toHaveLength(1));
  const stored = window.localStorage.getItem('bike-route-history');
  const setItem = Storage.prototype.setItem;
  vi.spyOn(Storage.prototype, 'setItem').mockImplementation(function (this: Storage, key, value) {
    if (key === 'bike-route-history') throw new Error('Storage full');
    return setItem.call(this, key, value);
  });
  const warning = vi.spyOn(console, 'warn').mockImplementation(() => {});
  fireEvent.click(screen.getByText('Change B'));
  await waitFor(() => expect(screen.getByLabelText('Route details').textContent).toBe('2.40 km·7 min'));
  expect((await screen.findByRole('alert')).textContent).toBe('Route history is unavailable in this browser.');
  expect(screen.getByTestId('route-line')).toBeTruthy();
  expect(savedRouteButtons()).toHaveLength(1);
  expect(savedRouteButtons()[0].textContent).toContain('1.20 km');
  expect(window.localStorage.getItem('bike-route-history')).toBe(stored);
  expect(warning).toHaveBeenCalledWith('[route] Could not save route history');
});

it('reports when a history write does not persist', async () => {
  window.localStorage.setItem('bike-route-client-id', '12345678-1234-4abc-8def-123456789abc');
  vi.spyOn(Storage.prototype, 'setItem').mockImplementation(() => {});
  vi.spyOn(console, 'warn').mockImplementation(() => {});
  vi.stubGlobal('fetch', vi.fn().mockResolvedValue(jsonResponse(liveResult())));
  render(<Map />); selectRoute();
  expect(await screen.findByLabelText('Route details')).toBeTruthy();
  expect((await screen.findByRole('alert')).textContent).toBe('Route history is unavailable in this browser.');
  expect(screen.getByTestId('route-line')).toBeTruthy();
  expect(savedRouteButtons()).toHaveLength(0);
});

it('does not add demo routes or failed requests to history', async () => {
  const fetch = vi.fn().mockResolvedValueOnce(jsonResponse(liveResult()))
    .mockResolvedValueOnce(jsonResponse({
      status: 'error', mode: 'live', route: null, surface: null,
      error: { code: 'route_busy', message: 'Busy' },
    }, 429));
  vi.stubGlobal('fetch', fetch);
  const { unmount } = render(<Map />); selectRoute();
  await waitFor(() => expect(savedRouteButtons()).toHaveLength(1));
  const stored = window.localStorage.getItem('bike-route-history');
  fireEvent.click(screen.getByText('Change B'));
  await screen.findByRole('alert');
  expect(window.localStorage.getItem('bike-route-history')).toBe(stored);
  expect(savedRouteButtons()).toHaveLength(1);
  unmount();

  vi.stubEnv('VITE_USE_SAMPLE', '1');
  fetch.mockResolvedValueOnce(jsonResponse(sampleRoute));
  render(<Map />); selectRoute();
  await screen.findByTestId('route-line');
  expect(window.localStorage.getItem('bike-route-history')).toBe(stored);
  expect(savedRouteButtons()).toHaveLength(1);
  fireEvent.click(savedRouteButtons()[0]);
  expect(screen.getByLabelText('Route details').textContent).toBe('1.20 km·7 min');
  expect(screen.getAllByTestId('map-marker').map(marker => marker.dataset.position))
    .toEqual(['[60.17,24.94]', '[60.2,24.96]']);
  expect(fetch).toHaveBeenCalledTimes(3);
  expect(window.localStorage.getItem('bike-route-history')).toBe(stored);
});

it.each([
  '{broken',
  JSON.stringify([{ from: {}, to: {}, result: {} }]),
  JSON.stringify([{
    from: { coordinates: [24.94, 60.17], label: null },
    to: { coordinates: [24.96, 60.2], label: null },
    result: { ...liveResult(), surface: {} },
  }]),
])(
  'handles corrupted history without breaking routing', async stored => {
    window.localStorage.setItem('bike-route-history', stored);
    const warning = vi.spyOn(console, 'warn').mockImplementation(() => {});
    vi.stubGlobal('fetch', vi.fn().mockResolvedValue(jsonResponse(liveResult())));
    render(<Map />);
    expect(screen.getByRole('alert').textContent).toBe('Route history is unavailable in this browser.');
    expect(savedRouteButtons()).toHaveLength(0);
    selectRoute();
    expect(await screen.findByLabelText('Route details')).toBeTruthy();
    await waitFor(() => expect(savedRouteButtons()).toHaveLength(1));
    expect(warning).toHaveBeenCalledWith('[route] Could not read route history');
  },
);

it('handles history read errors without breaking routing', async () => {
  const getItem = Storage.prototype.getItem;
  vi.spyOn(Storage.prototype, 'getItem').mockImplementation(function (this: Storage, key) {
    if (key === 'bike-route-history') throw new Error('Storage unavailable');
    return getItem.call(this, key);
  });
  vi.spyOn(console, 'warn').mockImplementation(() => {});
  vi.stubGlobal('fetch', vi.fn().mockResolvedValue(jsonResponse(liveResult())));
  render(<Map />);
  expect(screen.getByRole('alert').textContent).toBe('Route history is unavailable in this browser.');
  selectRoute();
  expect(await screen.findByLabelText('Route details')).toBeTruthy();
});

it('does not overwrite stored history if reading fails before a save', async () => {
  const fetch = vi.fn().mockResolvedValueOnce(jsonResponse(liveResult()))
    .mockResolvedValueOnce(jsonResponse(liveResult(2400)));
  vi.stubGlobal('fetch', fetch);
  render(<Map />); selectRoute();
  await waitFor(() => expect(savedRouteButtons()).toHaveLength(1));
  const stored = window.localStorage.getItem('bike-route-history');
  const getItem = Storage.prototype.getItem;
  const read = vi.spyOn(Storage.prototype, 'getItem').mockImplementation(function (this: Storage, key) {
    if (key === 'bike-route-history') throw new Error('Storage unavailable');
    return getItem.call(this, key);
  });
  const write = vi.spyOn(Storage.prototype, 'setItem');
  vi.spyOn(console, 'warn').mockImplementation(() => {});

  fireEvent.click(screen.getByText('Change B'));
  await waitFor(() => expect(screen.getByLabelText('Route details').textContent).toBe('2.40 km·7 min'));
  expect((await screen.findByRole('alert')).textContent).toBe('Route history is unavailable in this browser.');
  expect(write).not.toHaveBeenCalled();
  expect(savedRouteButtons()).toHaveLength(1);
  read.mockRestore();
  expect(window.localStorage.getItem('bike-route-history')).toBe(stored);
});

it.each([
  ['missing', undefined],
  ['empty', ''],
  ['whitespace-only', '   '],
])('does not request tiles when the CARTO key is %s', async (_label, key) => {
  vi.stubEnv('VITE_CARTO_API_KEY', key);
  const logError = vi.spyOn(console, 'error').mockImplementation(() => {});
  render(<Map />);

  expect(screen.queryByTestId('tile-layer')).toBeNull();
  expect((await screen.findByRole('alert')).textContent)
    .toBe('The background map is unavailable. Map configuration is incomplete.');
  expect(logError).toHaveBeenCalledTimes(1);
  expect(logError).toHaveBeenCalledWith(
    '[map] Missing VITE_CARTO_API_KEY. Configure it in the frontend build environment and rebuild.',
  );
  logError.mockRestore();
});

it('reports one tile failure episode, waits for recovery, and preserves route state', async () => {
  const logError = vi.spyOn(console, 'error').mockImplementation(() => {});
  const fetch = vi.fn().mockResolvedValue(jsonResponse(liveResult()));
  vi.stubGlobal('fetch', fetch);
  render(<Map />);

  const tileLayer = screen.getByTestId('tile-layer');
  expect(tileLayer.getAttribute('data-url')).toBe(
    'https://basemaps.cartocdn.com/rastertiles/voyager/{z}/{x}/{y}{r}.png?key=test-carto-key',
  );
  expect(tileLayer.getAttribute('data-attribution')).toContain('OpenStreetMap');
  expect(tileLayer.getAttribute('data-attribution')).toContain('CARTO');

  selectRoute();
  await screen.findByLabelText('Route details');
  fireEvent.click(screen.getByText('Layer loading'));
  fireEvent.click(screen.getByText('Fail tile A'));
  fireEvent.click(screen.getByText('Fail tile A'));
  fireEvent.click(screen.getByText('Unload tile A'));
  expect(screen.getByRole('alert')).toBeTruthy();
  fireEvent.click(screen.getByText('Fail tile B'));
  fireEvent.click(screen.getByText('Layer loaded'));

  expect((screen.getByRole('alert')).textContent)
    .toBe('Some map tiles could not be loaded. Try reloading the page.');
  expect(logError).toHaveBeenCalledTimes(1);
  expect(logError).toHaveBeenCalledWith('[map] Tile loading failed', { provider: 'CARTO' });

  fireEvent.click(screen.getByText('Layer loading'));
  fireEvent.click(screen.getByText('Load tile B'));
  expect(screen.getByRole('alert')).toBeTruthy();
  fireEvent.click(screen.getByText('Layer loaded'));
  expect(screen.queryByRole('alert')).toBeNull();

  fireEvent.click(screen.getByText('Layer loading'));
  fireEvent.click(screen.getByText('Fail tile A'));
  expect(screen.getByRole('alert')).toBeTruthy();
  expect(logError).toHaveBeenCalledTimes(2);
  expect(screen.getByLabelText('Route details')).toBeTruthy();
  expect(screen.getByTestId('route-line')).toBeTruthy();
  expect(screen.getAllByTestId('map-marker')).toHaveLength(2);
  expect(screen.getByRole('heading', { name: 'Surface breakdown' })).toBeTruthy();
  expect(fetch).toHaveBeenCalledTimes(1);
  logError.mockRestore();
});

it('keeps the warning until the clean cycle finishes loading', () => {
  const logError = vi.spyOn(console, 'error').mockImplementation(() => {});
  render(<Map />);

  fireEvent.click(screen.getByText('Layer loading'));
  fireEvent.click(screen.getByText('Fail tile A'));
  fireEvent.click(screen.getByText('Layer loaded'));

  fireEvent.click(screen.getByText('Layer loading'));
  fireEvent.click(screen.getByText('Load tile A'));
  expect(screen.getByRole('alert').textContent)
    .toBe('Some map tiles could not be loaded. Try reloading the page.');
  expect(logError).toHaveBeenCalledTimes(1);

  fireEvent.click(screen.getByText('Load tile B'));
  fireEvent.click(screen.getByText('Layer loaded'));
  expect(screen.queryByRole('alert')).toBeNull();
  logError.mockRestore();
});

it('clears the warning when an old failed tile unloads after a clean cycle', () => {
  const logError = vi.spyOn(console, 'error').mockImplementation(() => {});
  render(<Map />);

  fireEvent.click(screen.getByText('Layer loading'));
  fireEvent.click(screen.getByText('Fail tile A'));
  fireEvent.click(screen.getByText('Layer loaded'));

  fireEvent.click(screen.getByText('Layer loading'));
  fireEvent.click(screen.getByText('Load tile B'));
  fireEvent.click(screen.getByText('Layer loaded'));
  expect(screen.getByRole('alert')).toBeTruthy();

  fireEvent.click(screen.getByText('Unload tile A'));
  expect(screen.queryByRole('alert')).toBeNull();

  fireEvent.click(screen.getByText('Layer loading'));
  fireEvent.click(screen.getByText('Fail tile B'));
  expect(screen.getByRole('alert')).toBeTruthy();
  expect(logError).toHaveBeenCalledTimes(2);
  expect(logError).toHaveBeenCalledWith('[map] Tile loading failed', { provider: 'CARTO' });
  logError.mockRestore();
});

it('shows route metrics and the surface chart after a successful live request', async () => {
  const pending = deferred<Response>(); vi.stubGlobal('fetch', vi.fn().mockReturnValue(pending.promise));
  render(<Map />);
  expect(screen.getByRole('status').textContent).toBe('Click to select point A');
  expect(screen.getByLabelText('Point A').textContent).toContain('Select point A on the map');
  selectRoute();
  expect(screen.getByRole('status').textContent).toBe('Finding route…');
  expect(screen.queryByTestId('route-line')).toBeNull();
  await act(async () => { pending.resolve(jsonResponse(liveResult())); });
  expect(screen.getByLabelText('Trip summary')).toBeTruthy();
  expect(screen.getByLabelText('Point A').textContent).toContain('Map point');
  expect(screen.getByLabelText('Point B').textContent).toContain('Map point');
  expect(screen.getByLabelText('Route details').textContent).toBe('1.20 km·7 min');
  expect(screen.getByRole('button', { name: 'Reset' })).toBeTruthy();
  expect(screen.getByRole('heading', { name: 'Surface breakdown' })).toBeTruthy();
  expect(screen.getByText('Asphalt')).toBeTruthy();
  expect(screen.getByText('100.0%')).toBeTruthy();
  expect(screen.getByTestId('route-line')).toBeTruthy();
  expect(screen.getByTestId('route-halo')).toBeTruthy();
  expect(screen.getByTestId('route-outline')).toBeTruthy();
  const routeTooltip = screen.getByText('Asphalt · ≈ 1.20 km');
  expect(routeTooltip).toBeTruthy();
  expect(routeTooltip.getAttribute('data-pane')).toBe('tooltipPane');
});

it.each([
  [45 * 60, '45 min'],
  [65 * 60, '1 h 5 min'],
  [2 * 60 * 60, '2 h'],
])('formats a %s second trip duration as %s', async (durationSeconds, expected) => {
  const result = liveResult();
  result.route.properties.duration_s = durationSeconds;
  vi.stubGlobal('fetch', vi.fn().mockResolvedValue(jsonResponse(result)));

  render(<Map />);
  selectRoute();

  expect(await screen.findByLabelText('Route details')).toBeTruthy();
  expect(screen.getByLabelText('Route details').textContent).toContain(expected);
  expect(screen.getByLabelText('Route details').textContent).not.toContain('0 min');
});

it('clears one selected point while keeping the other and rebuilds from its coordinates', async () => {
  const fetch = vi.fn().mockImplementation(() => jsonResponse(liveResult()));
  vi.stubGlobal('fetch', fetch);
  render(<Map />);
  selectRoute();
  await screen.findByLabelText('Route details');

  fireEvent.click(screen.getByRole('button', { name: 'Clear point A' }));

  expect(screen.getByLabelText('Point A').textContent).toContain('Select point A on the map');
  expect(screen.getByLabelText('Point B').textContent).toContain('Map point');
  expect(screen.getByRole('status').textContent).toBe('Click to select point A');
  expect(screen.queryByLabelText('Route details')).toBeNull();
  expect(screen.queryByTestId('route-line')).toBeNull();
  expect(screen.getAllByTestId('map-marker')).toHaveLength(1);
  expect(screen.getByTestId('map-marker').dataset.position).toBe('[60.2,24.96]');

  fireEvent.click(screen.getByText('Select A'));
  await screen.findByLabelText('Route details');
  expect(fetch).toHaveBeenCalledTimes(2);
  expect(JSON.parse(fetch.mock.calls[1][1].body)).toMatchObject({
    start: [24.94, 60.17],
    end: [24.96, 60.2],
  });
});

it('draws each ORS surface segment in its matching color and reports its distance', async () => {
  const result = liveResult(1000);
  result.route.geometry.coordinates = [
    [24.94, 60.17], [24.95, 60.18], [24.96, 60.19], [24.97, 60.20], [24.98, 60.21],
  ];
  const surface = result.surface;
  if (!surface) throw new Error('Expected an ORS surface result.');
  surface.summary = [
    { surface_code: 3, surface: 'asphalt', distance_m: 700, percent: 70 },
    { surface_code: 14, surface: 'paving_stones', distance_m: 200, percent: 20 },
    { surface_code: 0, surface: 'unknown', distance_m: 100, percent: 10 },
  ];
  surface.segments = [
    { surface_code: 3, surface: 'asphalt', index_start: 0, index_end: 2 },
    { surface_code: 14, surface: 'paving_stones', index_start: 2, index_end: 3 },
    { surface_code: 0, surface: 'unknown', index_start: 3, index_end: 4 },
  ];
  vi.stubGlobal('fetch', vi.fn().mockResolvedValue(jsonResponse(result)));

  render(<Map />); selectRoute();

  expect(await screen.findByText('Paving stones')).toBeTruthy();
  expect(screen.getByText('Unknown')).toBeTruthy();
  const lines = screen.getAllByTestId('route-line');
  expect(lines).toHaveLength(3);
  expect(lines[0].dataset.color).toBe('#2f2f33');
  expect(lines[0].dataset.positions).toBe('[[60.17,24.94],[60.18,24.95],[60.19,24.96]]');
  expect(lines[1].dataset.color).toBe('#9aa4b2');
  expect(lines[1].dataset.positions).toBe('[[60.19,24.96],[60.2,24.97]]');
  expect(lines[2].dataset.color).toBe('#cfd6df');
  expect(lines[2].dataset.dasharray).toBe('5 6');
  expect(lines[2].dataset.positions).toBe('[[60.2,24.97],[60.21,24.98]]');
  expect(screen.getByText(/^Paving stones · ≈ /)).toBeTruthy();
  expect(screen.getByText('Unknown · ≈ 250 m')).toBeTruthy();
  const halos = screen.getAllByTestId('route-halo');
  const outlines = screen.getAllByTestId('route-outline');
  expect(halos).toHaveLength(3);
  expect(halos.every(line => line.dataset.color === '#fff' && line.dataset.weight === '8')).toBe(true);
  expect(outlines).toHaveLength(3);
  expect(outlines.every(line => line.dataset.color === '#1f2937' && line.dataset.weight === '6')).toBe(true);
  expect(lines.every(line => line.dataset.weight === '4')).toBe(true);
  expect(halos[2].dataset.dasharray).toBe('5 6');
  expect(outlines[2].dataset.dasharray).toBe('5 6');
  expect(screen.getByRole('meter', { name: 'Paving stones share' }).firstElementChild?.className)
    .toBe('surface-chart__fill');
  expect(screen.getByRole('meter', { name: 'Unknown share' }).firstElementChild?.className)
    .toBe('surface-chart__fill');
  expect(screen.getByText('700 m')).toBeTruthy();
  expect(screen.getByText('70.0%')).toBeTruthy();
  expect(screen.getByText('100 m')).toBeTruthy();
  expect(screen.getByText('10.0%')).toBeTruthy();
});

it('keeps route and metrics on partial and explains missing surface', async () => {
  const logWarning = vi.spyOn(console, 'warn').mockImplementation(() => {});
  vi.stubGlobal('fetch', vi.fn().mockResolvedValueOnce(jsonResponse(liveResult()))
    .mockResolvedValueOnce(jsonResponse(partialResult())));
  render(<Map />); selectRoute();
  expect(await screen.findByLabelText('Route details')).toBeTruthy();
  expect(screen.getByRole('heading', { name: 'Surface breakdown' })).toBeTruthy();
  fireEvent.click(screen.getByText('Change B'));
  expect((await screen.findByText(/Surface coverage unavailable/)).textContent).toContain('Surface data is missing.');
  expect(screen.getByLabelText('Route details').textContent).toBe('1.20 km·7 min');
  expect(screen.getByTestId('route-line')).toBeTruthy();
  expect(screen.queryByRole('heading', { name: 'Surface breakdown' })).toBeNull();
  expect(logWarning).toHaveBeenCalledWith('[route] Surface unavailable', {
    code: 'surface_unavailable', message: 'Surface data is missing.',
  });
});

it.each([
  ['route_busy', 'Other routes are being built. Please try again shortly.'],
  ['route_rate_limited', 'Too many route requests.'],
  ['quota_check_rate_limited', 'The service is temporarily busy.'],
  ['browser_quota_exhausted', 'You have reached your route request limit.'],
  ['public_quota_exhausted', 'The daily route limit has been reached.'],
  ['quota_store_unavailable', 'Could not check route availability. Please try again later.'],
  ['routes_disabled', 'Route planning is currently unavailable.'],
  ['ors_not_configured', 'Route planning is currently unavailable.'],
  ['client_id_required', 'This browser could not be identified for route planning.'],
])('shows the controlled message for %s without logging an expected refusal', async (code, message) => {
  const clientId = '12345678-1234-4abc-8def-123456789abc';
  window.localStorage.setItem('bike-route-client-id', clientId);
  const logError = vi.spyOn(console, 'error').mockImplementation(() => {});
  const response = new Response(JSON.stringify({
    status: 'error', mode: 'live', route: null, surface: null,
    error: { code, message: 'Untrusted backend details.' },
  }), { status: 503, headers: { 'Content-Type': 'application/json' } });
  const fetch = vi.fn().mockResolvedValue(response); vi.stubGlobal('fetch', fetch);

  render(<Map />); selectRoute();

  expect((await screen.findByRole('alert')).textContent).toBe(message);
  expect(screen.getByLabelText('Point A').textContent).toContain('Map point');
  expect(screen.getByLabelText('Point B').textContent).toContain('Map point');
  expect(screen.getAllByTestId('map-marker').map(marker => marker.dataset.position))
    .toEqual(['[60.17,24.94]', '[60.2,24.96]']);
  expect(screen.getByRole('button', { name: 'Try again' })).toBeTruthy();
  expect(fetch).toHaveBeenCalledTimes(1);
  expect(window.localStorage.getItem('bike-route-client-id')).toBe(clientId);
  expect(logError).not.toHaveBeenCalled();
});

it('shows an availability error without fetching when the client ID is unavailable', async () => {
  window.localStorage.setItem('bike-route-client-id', 'invalid');
  const fetch = vi.fn(); vi.stubGlobal('fetch', fetch);
  const logError = vi.spyOn(console, 'error').mockImplementation(() => {});

  render(<Map />); selectRoute();

  expect((await screen.findByRole('alert')).textContent)
    .toBe('Could not check route availability. Please try again later.');
  expect(screen.getByLabelText('Point A').textContent).toContain('Map point');
  expect(screen.getByLabelText('Point B').textContent).toContain('Map point');
  expect(screen.getAllByTestId('map-marker')).toHaveLength(2);
  expect(window.localStorage.getItem('bike-route-client-id')).toBe('invalid');
  expect(fetch).not.toHaveBeenCalled();
  expect(logError).not.toHaveBeenCalled();
});

it.each(['ors_timeout', 'ors_unavailable', 'ors_invalid_response', 'route_not_found', 'unexpected_error', 'backend_not_configured'])(
  'shows a generic message and preserves diagnostics for %s', async code => {
    const logError = vi.spyOn(console, 'error').mockImplementation(() => {});
    const fetch = vi.fn().mockResolvedValue(jsonResponse({
      status: 'error', mode: 'live', route: null, surface: null,
      error: { code, message: 'Backend diagnostic details.' },
    }, 429));
    vi.stubGlobal('fetch', fetch);

    render(<Map />); selectRoute();

    expect((await screen.findByRole('alert')).textContent)
      .toBe('Could not build the route. Please try again later.');
    expect(screen.getByLabelText('Point A').textContent).toContain('Map point');
    expect(screen.getByLabelText('Point B').textContent).toContain('Map point');
    expect(screen.getAllByTestId('map-marker')).toHaveLength(2);
    expect(logError).toHaveBeenCalledWith('[route] Request failed', {
      code, message: 'Backend diagnostic details.',
    });
  },
);

it('shows a generic route error on a network failure', async () => {
  const logError = vi.spyOn(console, 'error').mockImplementation(() => {});
  vi.stubGlobal('fetch', vi.fn().mockRejectedValue(new Error('network details')));
  render(<Map />); selectRoute();
  expect((await screen.findByRole('alert')).textContent)
    .toBe('Could not build the route. Please try again later.');
  expect(logError).toHaveBeenCalledWith('[route] Request failed', {
    code: 'network_error', message: 'Cannot reach the routing service. Please try again.',
  });
});

it('preserves the missing backend configuration message without fetching', async () => {
  vi.stubEnv('VITE_API_BASE', '');
  const fetch = vi.fn(); vi.stubGlobal('fetch', fetch);
  vi.spyOn(console, 'error').mockImplementation(() => {});
  render(<Map />); selectRoute();
  expect((await screen.findByRole('alert')).textContent).toBe('Live routing is not configured.');
  expect(fetch).not.toHaveBeenCalled();
});

function limitResponse(code: string, retryAfter?: string) {
  const headers: Record<string, string> = { 'Content-Type': 'application/json' };
  if (retryAfter !== undefined) headers['Retry-After'] = retryAfter;
  return new Response(JSON.stringify({
    status: 'error', mode: 'live', route: null, surface: null,
    error: { code, message: 'Untrusted backend details.' },
  }), { status: 429, headers });
}

it.each([
  ['route_rate_limited', 'Too many route requests.'],
  ['quota_check_rate_limited', 'The service is temporarily busy.'],
])('counts down %s and sends one manual retry with the same points', async (code, message) => {
  vi.useFakeTimers();
  vi.setSystemTime(new Date(2026, 11, 19, 12, 0, 0));
  const fetch = vi.fn()
    .mockResolvedValueOnce(limitResponse(code, '42'))
    .mockResolvedValueOnce(jsonResponse(liveResult()));
  vi.stubGlobal('fetch', fetch);
  render(<Map />); selectRoute();
  await act(async () => {});

  expect(screen.getByRole('alert').textContent).toBe(`${message} Try again in 42 seconds.`);
  const retry = screen.getByRole('button', { name: 'Try again' });
  expect(retry).toHaveProperty('disabled', true);
  fireEvent.click(retry);
  expect(fetch).toHaveBeenCalledTimes(1);

  await act(async () => { vi.advanceTimersByTime(1000); });
  expect(screen.getByRole('alert').textContent).toBe(`${message} Try again in 41 seconds.`);
  await act(async () => { vi.advanceTimersByTime(41000); });
  expect(screen.getByRole('alert').textContent).toBe(message);
  expect(retry).toHaveProperty('disabled', false);
  expect(fetch).toHaveBeenCalledTimes(1);

  fireEvent.click(retry);
  await act(async () => {});
  expect(fetch).toHaveBeenCalledTimes(2);
  expect(JSON.parse(fetch.mock.calls[1][1].body)).toEqual({
    start: [24.94, 60.17], end: [24.96, 60.20], profile: 'cycling-regular',
  });
  expect(screen.getByLabelText('Route details')).toBeTruthy();
});

it.each([
  ['browser_quota_exhausted', 'You have reached your route request limit.'],
  ['public_quota_exhausted', 'The daily route limit has been reached.'],
])('shows the local retry time for %s, including tomorrow', async (code, message) => {
  vi.useFakeTimers();
  vi.setSystemTime(new Date(2026, 11, 19, 23, 0, 0));
  vi.stubGlobal('fetch', vi.fn().mockResolvedValue(limitResponse(code, '7200')));
  render(<Map />); selectRoute();
  await act(async () => {});

  expect(screen.getByRole('alert').textContent).toBe(`${message} Try again tomorrow after 01:00.`);
  expect(screen.getByRole('button', { name: 'Try again' })).toHaveProperty('disabled', true);
});

it('shows a same-day local retry time for a daily limit', async () => {
  vi.useFakeTimers();
  vi.setSystemTime(new Date(2026, 11, 19, 12, 0, 0));
  vi.stubGlobal('fetch', vi.fn().mockResolvedValue(limitResponse('browser_quota_exhausted', '3600')));
  render(<Map />); selectRoute();
  await act(async () => {});
  expect(screen.getByRole('alert').textContent)
    .toBe('You have reached your route request limit. Try again after 13:00.');
});

it('rounds a daily retry time up to the next minute and unlocks at the exact deadline', async () => {
  vi.useFakeTimers();
  vi.setSystemTime(new Date(2026, 11, 19, 12, 0, 0));
  vi.stubGlobal('fetch', vi.fn().mockResolvedValue(limitResponse('browser_quota_exhausted', '90')));
  render(<Map />); selectRoute();
  await act(async () => {});
  expect(screen.getByRole('alert').textContent)
    .toBe('You have reached your route request limit. Try again after 12:02.');
  const retry = screen.getByRole('button', { name: 'Try again' });
  expect(retry).toHaveProperty('disabled', true);
  await act(async () => { vi.advanceTimersByTime(89999); });
  expect(retry).toHaveProperty('disabled', true);
  await act(async () => { vi.advanceTimersByTime(1); });
  expect(retry).toHaveProperty('disabled', false);
});

it('rounds a daily retry across midnight into the next local day', async () => {
  vi.useFakeTimers();
  vi.setSystemTime(new Date(2026, 11, 19, 23, 59, 0));
  vi.stubGlobal('fetch', vi.fn().mockResolvedValue(limitResponse('public_quota_exhausted', '30')));
  render(<Map />); selectRoute();
  await act(async () => {});
  expect(screen.getByRole('alert').textContent)
    .toBe('The daily route limit has been reached. Try again tomorrow after 00:00.');
});

it('stops the retry timer when the Retry-After deadline expires', async () => {
  vi.useFakeTimers();
  vi.setSystemTime(new Date(2026, 11, 19, 12, 0, 0));
  const clearInterval = vi.spyOn(window, 'clearInterval');
  vi.stubGlobal('fetch', vi.fn().mockResolvedValue(limitResponse('route_rate_limited', '2')));
  render(<Map />); selectRoute();
  await act(async () => {});
  expect(screen.getByRole('button', { name: 'Try again' })).toHaveProperty('disabled', true);
  await act(async () => { vi.advanceTimersByTime(2000); });
  expect(screen.getByRole('button', { name: 'Try again' })).toHaveProperty('disabled', false);
  expect(clearInterval).toHaveBeenCalled();
  const cleared = clearInterval.mock.calls.length;
  await act(async () => { vi.advanceTimersByTime(5000); });
  expect(clearInterval.mock.calls.length).toBe(cleared);
});

it('enables Try again immediately when the Retry-After deadline has already passed', async () => {
  vi.useFakeTimers();
  const start = new Date(2026, 11, 19, 12, 0, 0).getTime();
  vi.setSystemTime(start);
  vi.spyOn(Date, 'now').mockImplementation(() => (
    new Error().stack?.includes('stopIfDue') ? start + 2000 : start
  ));
  vi.stubGlobal('fetch', vi.fn().mockResolvedValue(limitResponse('route_rate_limited', '1')));
  render(<Map />); selectRoute();
  await act(async () => {});
  expect(screen.getByRole('alert').textContent).toBe('Too many route requests.');
  expect(screen.getByRole('button', { name: 'Try again' })).toHaveProperty('disabled', false);
});

it('ignores a Retry-After value that cannot become a valid date', async () => {
  vi.stubGlobal('fetch', vi.fn().mockResolvedValue(limitResponse('route_rate_limited', '9000000000000')));
  render(<Map />); selectRoute();
  expect((await screen.findByRole('alert')).textContent).toBe('Too many route requests.');
  expect(screen.getByRole('button', { name: 'Try again' })).toHaveProperty('disabled', false);
});

it('shows a later local date and time for a daily limit', async () => {
  vi.useFakeTimers();
  vi.setSystemTime(new Date(2026, 11, 19, 12, 0, 0));
  vi.stubGlobal('fetch', vi.fn().mockResolvedValue(limitResponse('public_quota_exhausted', '172800')));
  render(<Map />); selectRoute();
  await act(async () => {});
  expect(screen.getByRole('alert').textContent)
    .toBe('The daily route limit has been reached. Try again on 21 Dec 2026 after 12:00.');
});

it.each([undefined, 'soon', '0', '1.5', '-3'])('keeps the base message when Retry-After is %s', async retryAfter => {
  vi.stubGlobal('fetch', vi.fn().mockResolvedValue(limitResponse('route_rate_limited', retryAfter)));
  render(<Map />); selectRoute();
  expect((await screen.findByRole('alert')).textContent).toBe('Too many route requests.');
  expect(screen.getByRole('button', { name: 'Try again' })).toHaveProperty('disabled', false);
});

it('keeps the busy message without a countdown when route_busy includes Retry-After', async () => {
  vi.stubGlobal('fetch', vi.fn().mockResolvedValue(limitResponse('route_busy', '1')));
  render(<Map />); selectRoute();
  expect((await screen.findByRole('alert')).textContent)
    .toBe('Other routes are being built. Please try again shortly.');
  expect(screen.getByRole('button', { name: 'Try again' })).toHaveProperty('disabled', false);
});

it('clears the countdown on Reset and when the destination changes', async () => {
  vi.useFakeTimers();
  vi.setSystemTime(new Date(2026, 11, 19, 12, 0, 0));
  const fetch = vi.fn()
    .mockResolvedValueOnce(limitResponse('route_rate_limited', '42'))
    .mockResolvedValueOnce(limitResponse('route_rate_limited', '42'))
    .mockImplementation(() => Promise.resolve(jsonResponse(liveResult())));
  vi.stubGlobal('fetch', fetch);
  render(<Map />); selectRoute();
  await act(async () => {});
  expect(screen.getByRole('alert').textContent).toContain('Try again in 42 seconds.');

  fireEvent.click(screen.getByRole('button', { name: 'Reset' }));
  expect(screen.queryByRole('alert')).toBeNull();
  expect(screen.getByRole('status').textContent).toBe('Click to select point A');

  selectRoute();
  await act(async () => {});
  expect(screen.getByRole('alert').textContent).toContain('Try again in 42 seconds.');
  fireEvent.click(screen.getByText('Change B'));
  await act(async () => {});
  expect(screen.queryByText(/Try again in/)).toBeNull();
  expect(screen.getByLabelText('Route details')).toBeTruthy();
});

it('clears a previous route on failure and supports an explicit retry', async () => {
  const logError = vi.spyOn(console, 'error').mockImplementation(() => {});
  const fetch = vi.fn().mockResolvedValueOnce(jsonResponse(liveResult()))
    .mockResolvedValueOnce(jsonResponse({ status: 'error', mode: 'live', route: null, surface: null,
      error: { code: 'ors_timeout', message: 'Routing timed out.' } }, 504))
    .mockResolvedValueOnce(jsonResponse(liveResult(2400)));
  vi.stubGlobal('fetch', fetch);
  render(<Map />); selectRoute();
  await screen.findByLabelText('Route details');
  fireEvent.click(screen.getByText('Change B'));
  expect((await screen.findByRole('alert')).textContent)
    .toBe('Could not build the route. Please try again later.');
  expect(logError).toHaveBeenCalledWith('[route] Request failed', {
    code: 'ors_timeout', message: 'Routing timed out.',
  });
  expect(screen.queryByTestId('route-line')).toBeNull();
  expect(screen.queryByLabelText('Route details')).toBeNull();
  fireEvent.click(screen.getByText('Try again'));
  expect(await screen.findByLabelText('Route details')).toBeTruthy();
  expect(screen.getByLabelText('Route details').textContent).toContain('2.40 km');
  expect(fetch).toHaveBeenCalledTimes(3);
  expect(fetch.mock.calls.every(([url]) => url === 'http://localhost:8000/api/v1/route')).toBe(true);
});

it('displays the next geometry instead of Leaflet retaining its previous data', async () => {
  const second = liveResult(2400); second.route.geometry.coordinates[1] = [24.97, 60.21];
  vi.stubGlobal('fetch', vi.fn().mockResolvedValueOnce(jsonResponse(liveResult())).mockResolvedValueOnce(jsonResponse(second)));
  render(<Map />); selectRoute();
  await screen.findByLabelText('Route details');
  fireEvent.click(screen.getByText('Change B'));
  await screen.findByLabelText('Route details');
  expect(screen.getByTestId('route-line').dataset.positions).toContain('24.97');
});

it('Reset clears the UI and a late response cannot restore it', async () => {
  const pending = deferred<Response>(); vi.stubGlobal('fetch', vi.fn().mockReturnValue(pending.promise));
  render(<Map />); selectRoute();
  fireEvent.click(screen.getByRole('button', { name: 'Reset' }));
  await act(async () => { pending.resolve(jsonResponse(liveResult())); });
  expect(screen.getByRole('status').textContent).toBe('Click to select point A');
  expect(screen.queryByTestId('route-line')).toBeNull();
  expect(screen.queryByLabelText('Route details')).toBeNull();
});

it('marks demo mode and hides absent sample metrics without live requests', async () => {
  vi.stubEnv('VITE_USE_SAMPLE', '1');
  const fetch = vi.fn().mockResolvedValue(jsonResponse(sampleRoute)); vi.stubGlobal('fetch', fetch);
  render(<Map />); selectRoute();
  await screen.findByTestId('route-line');
  expect(screen.queryByLabelText('Route details')).toBeNull();
  expect(screen.queryByRole('heading', { name: 'Surface breakdown' })).toBeNull();
  expect(screen.getByText('Demo · fixed route')).toBeTruthy();
  expect(screen.getByLabelText('Trip summary')).toBeTruthy();
  expect(screen.queryByRole('region', { name: 'Your routes' })).toBeNull();
  expect(screen.queryByLabelText('Point A')).toBeNull();
  expect(screen.queryByLabelText('Point B')).toBeNull();
  expect(screen.getAllByTestId('map-marker').map(marker => marker.dataset.position)).toEqual([
    '[60.16,24.93]', '[60.18,24.95]',
  ]);
  expect(fetch).toHaveBeenCalledTimes(1);
  expect(fetch.mock.calls[0][0]).toBe('/sample-route.json');
});

it.each(['corrupted history', 'read error'])(
  'hides unavailable history in demo mode on %s', async failure => {
    vi.stubEnv('VITE_USE_SAMPLE', '1');
    if (failure === 'corrupted history') {
      window.localStorage.setItem('bike-route-history', '{broken');
    } else {
      const getItem = Storage.prototype.getItem;
      vi.spyOn(Storage.prototype, 'getItem').mockImplementation(function (this: Storage, key) {
        if (key === 'bike-route-history') throw new Error('Storage unavailable');
        return getItem.call(this, key);
      });
    }
    vi.spyOn(console, 'warn').mockImplementation(() => {});
    const fetch = vi.fn().mockResolvedValue(jsonResponse(sampleRoute));
    vi.stubGlobal('fetch', fetch);
    render(<Map />); selectRoute();
    await screen.findByTestId('route-line');
    expect(screen.queryByRole('region', { name: 'Your routes' })).toBeNull();
    expect(fetch).toHaveBeenCalledTimes(1);
    expect(fetch.mock.calls[0][0]).toBe('/sample-route.json');
  },
);

it('shows a sample loading error instead of claiming the route is shown', async () => {
  vi.stubEnv('VITE_USE_SAMPLE', '1');
  vi.stubGlobal('fetch', vi.fn().mockResolvedValue(new Response('', { status: 404 })));
  render(<Map />); selectRoute();
  await waitFor(() => expect(screen.getByRole('alert').textContent).toContain('demo route could not be loaded'));
  expect(screen.queryByTestId('route-line')).toBeNull();
});
