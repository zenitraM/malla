/*
 * Chart-axis tests for node_telemetry.js.
 *
 * The chart module has no build step, so this loads the shipped file into a
 * stubbed DOM and drives NodeTelemetryChart directly. Regression for #96: a
 * node reporting six one-wire probes in °C plotted all but the first two on
 * hidden per-metric axes, so the visible ticks belonged to unrelated scales.
 *
 * Run: node --test tests/unit/test_node_telemetry_chart.js
 */
const fs = require("fs");
const path = require("path");
const test = require("node:test");
const assert = require("node:assert/strict");

const SRC = path.join(__dirname, "../../src/malla/static/js/node_telemetry.js");

function loadModule() {
  const el = () => ({
    style: {},
    dataset: {},
    classList: { toggle() {}, add() {}, remove() {} },
    appendChild() {},
    addEventListener() {},
    querySelectorAll: () => [],
    getContext: () => ({}),
    getBoundingClientRect: () => ({ left: 0, top: 0, width: 800, height: 320 }),
  });
  globalThis.document = {
    getElementById: () => el(),
    createElement: () => el(),
    documentElement: el(),
    addEventListener() {},
  };
  globalThis.window = globalThis;
  globalThis.MutationObserver = class {
    observe() {}
  };
  globalThis.getComputedStyle = () => ({ backgroundColor: "rgb(255, 255, 255)" });
  globalThis.requestAnimationFrame = (fn) => fn();
  window.ChartTheme = {
    isDark: () => false,
    colors: () => ({ text: "#000", tick: "#333", grid: "#ddd" }),
    fade: (c) => c + "55",
    crosshair: {},
  };
  const captured = [];
  globalThis.Chart = class {
    constructor(canvas, cfg) {
      captured.push(cfg);
      this.data = cfg.data;
      this.options = cfg.options;
      this.scales = { x: { min: 1, max: 2, getValueForPixel: () => 1, getPixelForValue: () => 1 } };
    }
    destroy() {}
    zoomScale() {}
    update() {}
  };
  // eslint-disable-next-line no-eval
  eval(fs.readFileSync(SRC, "utf8"));
  return { captured, chart: new window.NodeTelemetryChart(1) };
}

function series(label, unit, group, values) {
  return {
    label,
    unit,
    group,
    points: values.map((v, i) => [i + 1, v]),
  };
}

function axesOf(cfg) {
  return Object.entries(cfg.options.scales)
    .filter(([id]) => id !== "x")
    .map(([id, s]) => ({ id, side: s.position, shown: s.display }));
}

test("series sharing a unit share one visible axis", () => {
  const { captured, chart } = loadModule();
  chart.chartsEl = document.getElementById("x");
  chart.render({
    one_wire_temperature_ch0: series("One Wire Temperature Ch0", "°C", "environment", [5.5, 6]),
    one_wire_temperature_ch1: series("One Wire Temperature Ch1", "°C", "environment", [7.4, 7]),
    one_wire_temperature_ch3: series("One Wire Temperature Ch3", "°C", "environment", [73.9, 70]),
    one_wire_temperature_ch4: series("One Wire Temperature Ch4", "°C", "environment", [5.8, 6.1]),
    temperature: series("Temperature", "°C", "environment", [6.2, 6.5]),
  });

  const axes = axesOf(captured[0]);
  assert.deepEqual(axes, [{ id: "y_°C", side: "left", shown: true }]);
  for (const ds of captured[0].data.datasets) {
    assert.equal(ds.yAxisID, "y_°C");
  }
});

test("a chart with two units shows one axis on each side", () => {
  const { captured, chart } = loadModule();
  chart.chartsEl = document.getElementById("x");
  chart.render({
    pm25_environmental: series("PM2.5 (environmental)", "µg/m³", "air_quality", [12, 9]),
    particles_03um: series("Particles 03um", "#/0.1L", "air_quality", [800, 700]),
  });

  const axes = axesOf(captured[0]);
  assert.equal(axes.length, 2);
  assert.deepEqual(
    axes.map((a) => a.side).sort(),
    ["left", "right"]
  );
  assert.ok(axes.every((a) => a.shown));
  const used = new Set(captured[0].data.datasets.map((ds) => ds.yAxisID));
  assert.deepEqual([...used].sort(), axes.map((a) => a.id).sort());
});

test("axes are keyed by unit, not by metric name", () => {
  const { chart } = loadModule();
  assert.equal(window.NodeTelemetryAxes.axisIdFor("°C"), window.NodeTelemetryAxes.axisIdFor("°C"));
  assert.notEqual(window.NodeTelemetryAxes.axisIdFor("°C"), window.NodeTelemetryAxes.axisIdFor("mm"));
  assert.equal(window.NodeTelemetryAxes.axisIdFor(""), "y_value");
  chart.destroyCharts();
});
