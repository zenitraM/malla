// OpenFreeMap vector-tile basemap for Leaflet maps, rendered via a MapLibre GL WebGL overlay.
const OFM_LIGHT_STYLE = 'https://tiles.openfreemap.org/styles/liberty';
const OFM_DARK_STYLE = 'https://tiles.openfreemap.org/styles/dark';
const OFM_ATTRIBUTION = '© <a href="https://openfreemap.org" target="_blank" rel="noopener">OpenFreeMap</a> © <a href="https://www.openmaptiles.org/" target="_blank" rel="noopener">OpenMapTiles</a> © <a href="https://www.openstreetmap.org/copyright" target="_blank" rel="noopener">OpenStreetMap</a> contributors';
const TERRAIN_DEM_URL = 'https://s3.amazonaws.com/elevation-tiles-prod/terrarium/{z}/{x}/{y}.png';

// Recommended Leaflet map options for the GL adapter (see plugin README: maxBounds avoids
// the latitude-sync issue, minZoom avoids zoom-0 sync issues).
// zoomSnap 0/zoomDelta 0.5 keep zoom fractional so wheel zoom can move in fractions of a
// level; `+`/`-` and the zoom control step by half a level (see installSmoothWheelZoom).
window.openFreeMapLeafletMapOptions = {
    maxBounds: [[180, -Infinity], [-180, Infinity]],
    maxBoundsViscosity: 1,
    minZoom: 1,
    maxZoom: 20,
    zoomSnap: 0,
    zoomDelta: 0.5,
};

// Wheel zoom: Leaflet's default handler sums the deltas of a wheel burst and, with the
// default zoomSnap of 1, rounds the result up to a whole level. A Mac trackpad streams
// many small wheel events (and keeps streaming through momentum), so every ~40 ms of
// scrolling turns into a full zoom level — one swipe crosses several levels at once.
// A mouse wheel instead emits a single, larger event per notch, where one fixed step per
// notch is what users expect.
//
// We keep Leaflet's handler (scrollWheelZoom: false still opts out, and zoom-at-cursor is
// preserved) but replace its wheel callback:
//   * a rapid stream of events (trackpad): zoom proportionally, in fractions of a level,
//     at most once per animation frame, capped so momentum cannot fling the map;
//   * isolated events (a mouse notch): step by zoomDelta, as before.
const WHEEL_SETTLE_MS = 60; // silence that ends a wheel gesture (trackpad momentum included)
const WHEEL_STREAM_MIN_EVENTS = 3; // a trackpad stream, not a couple of mouse notches
const WHEEL_TRACKPAD_PX_PER_LEVEL = 120; // two-finger travel (Leaflet px) per level
const WHEEL_PINCH_PX_PER_LEVEL = 40; // ctrl+wheel (trackpad pinch) is a tighter gesture
const WHEEL_MAX_ZOOM_SPEED = 10; // levels per second, whatever the display refresh rate
const WHEEL_DISCRETE_DELTA = 40; // |deltaY| only a real mouse wheel reports

function applyWheelZoom(map, point, step, animate) {
    if (!step) return;
    const target = map.getZoom() + step;
    if (map.options.scrollWheelZoom === 'center') {
        map.setZoom(target, { animate });
    } else {
        map.setZoomAround(point, target, { animate });
    }
}

function installSmoothWheelZoom(map) {
    const handler = map.scrollWheelZoom;
    if (!handler || handler._smoothWheelZoom) return;
    handler._smoothWheelZoom = true;

    // The handler is enabled right after the map is created, so its DOM listener is
    // bound to the stock callback. Rebind it to ours (disable/re-enable, in that order,
    // or the original listener would stay registered and zoom twice).
    let enabled = handler.enabled();
    if (enabled) handler.disable();

    let px = 0; // accumulated wheel delta (Leaflet px; positive zooms in) of the gesture
    let events = 0; // wheel events seen in the current gesture
    let streaming = false; // gesture classified as continuous (trackpad) input
    let point = null; // cursor position of the last event, in container points
    let pinch = false; // last event came from a pinch gesture (ctrl+wheel)
    let frame = 0;
    let timer = 0;
    let lastFlush = 0;

    const flushStream = () => {
        frame = 0;
        // Time-based rate limit: 0.5 level per frame would be twice as fast on a 120 Hz
        // ProMotion display, and momentum can otherwise fling the map several levels.
        const now = performance.now();
        const cap = (WHEEL_MAX_ZOOM_SPEED * Math.max(now - lastFlush, 1000 / 240)) / 1000;
        lastFlush = now;
        const perLevel = pinch ? WHEEL_PINCH_PX_PER_LEVEL : WHEEL_TRACKPAD_PX_PER_LEVEL;
        const step = Math.max(-cap, Math.min(cap, px / perLevel));
        px = 0;
        applyWheelZoom(map, point, step, false);
    };

    const settle = () => {
        timer = 0;
        if (streaming) {
            // Apply whatever the last animation frame did not pick up (rAF can lag
            // behind the gesture, especially on a busy machine).
            flushStream();
        } else if (events > 0 && px) {
            // Only lone events (or a pair) reached us: mouse wheel notches.
            const step = Math.sign(px) * (map.options.zoomDelta || 1) * events;
            applyWheelZoom(map, point, step, true);
        }
        px = 0;
        events = 0;
        streaming = false;
    };

    handler._onWheelScroll = function (e) {
        const delta = L.DomEvent.getWheelDelta(e);
        if (!delta) return;
        L.DomEvent.stop(e);

        point = map.mouseEventToContainerPoint(e);
        pinch = !!e.ctrlKey;

        // Line/page deltas and large pixel deltas only come from a real wheel.
        if (e.deltaMode !== 0 || Math.abs(e.deltaY) >= WHEEL_DISCRETE_DELTA) {
            applyWheelZoom(map, point, Math.sign(delta) * (map.options.zoomDelta || 1), true);
            return;
        }

        if (events === 0) lastFlush = performance.now() - 1000 / 60;
        events += 1;
        px += delta;
        if (events >= WHEEL_STREAM_MIN_EVENTS) streaming = true;
        if (streaming && !frame) frame = requestAnimationFrame(flushStream);

        clearTimeout(timer);
        timer = setTimeout(settle, WHEEL_SETTLE_MS);
    };

    if (enabled) handler.enable();
}

L.Map.addInitHook(function () {
    installSmoothWheelZoom(this);
});

function addTerrainLayers(glMap, contourSource) {
    try {
        glMap.addSource('terrarium-dem', { type: 'raster-dem', tiles: [TERRAIN_DEM_URL], tileSize: 256, encoding: 'terrarium', maxzoom: 15 });
        glMap.addLayer({ id: 'terrain-hillshade', type: 'hillshade', source: 'terrarium-dem',
            paint: { 'hillshade-exaggeration': 0.6, 'hillshade-illumination-direction': 315,
                     'hillshade-shadow-color': '#263238', 'hillshade-highlight-color': '#ffffff',
                     'hillshade-accent-color': '#607d8b' } });
        if (contourSource) {
            glMap.addSource('contours-dem', { type: 'raster-dem', tiles: [contourSource.sharedDemProtocolUrl], encoding: 'terrarium', tileSize: 256, maxzoom: 12 });
            glMap.addSource('contours', { type: 'vector', tiles: [contourSource.contourProtocolUrl({ thresholds: { 11: [200, 1000], 12: [100, 500], 13: [100, 500], 14: [50, 200], 15: [20, 100] } })], maxzoom: 15 });
            glMap.addLayer({ id: 'terrain-contours', type: 'line', source: 'contours', 'source-layer': 'contours',
                paint: { 'line-color': '#444444', 'line-opacity': 0.5, 'line-width': ['match', ['get', 'level'], 1, 1.2, 0.6] } });
        }
    } catch (err) {
        console.warn('OpenFreeMap terrain layers failed; continuing with plain basemap.', err);
    }
}

window.createOpenFreeMapOverlay = function (options = {}) {
    const isDark = document.documentElement.getAttribute('data-bs-theme') === 'dark';

    // maplibre-contour must register its tile protocol BEFORE the GL map is created.
    let contourSource = null;
    if (options.terrain && window.mlcontour) {
        contourSource = new mlcontour.DemSource({ url: TERRAIN_DEM_URL, encoding: 'terrarium', maxzoom: 12, worker: true });
        contourSource.setupMaplibre(maplibregl);
    }

    if (typeof L.maplibreGL !== 'function') {
        console.warn('maplibre-gl-leaflet failed to load; map basemap disabled.');
        return null;
    }
    const overlay = L.maplibreGL({
        style: isDark ? OFM_DARK_STYLE : OFM_LIGHT_STYLE,
        attributionControl: { customAttribution: OFM_ATTRIBUTION },
    });
    if (options.terrain) {
        // Inner GL map is created in Leaflet's onAdd, i.e. only after overlay.addTo(map):
        // attach the terrain 'load' listener once the layer is actually added to the map.
        overlay.once('add', () => {
            const glMap = overlay.getMaplibreMap();
            if (glMap) glMap.on('load', () => addTerrainLayers(glMap, contourSource));
        });
    }
    return overlay;
};