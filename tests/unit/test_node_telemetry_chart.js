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
  const el = () => {
    const node = {
      style: {},
      dataset: {},
      className: "",
      textContent: "",
      children: [],
      classList: { toggle() {}, add() {}, remove() {} },
      appendChild(child) {
        this.children.push(child);
      },
      addEventListener() {},
      querySelectorAll: () => [],
      getContext: () => ({}),
      getBoundingClientRect: () => ({ left: 0, top: 0, width: 800, height: 320 }),
    };
    return node;
  };
  const body = el();
  globalThis.document = {
    getElementById: () => body,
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
  return { captured, chart: new window.NodeTelemetryChart(1), body };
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
  const { captured, chart, body } = loadModule();
  chart.chartsEl = body;
  chart.render({
    one_wire_temperature_ch0: series("One Wire Temperature Ch0", "°C", "environment", [5.5, 6]),
    one_wire_temperature_ch1: series("One Wire Temperature Ch1", "°C", "environment", [7.4, 7]),
    one_wire_temperature_ch3: series("One Wire Temperature Ch3", "°C", "environment", [73.9, 70]),
    one_wire_temperature_ch4: series("One Wire Temperature Ch4", "°C", "environment", [5.8, 6.1]),
    temperature: series("Temperature", "°C", "environment", [6.2, 6.5]),
  });

  assert.equal(captured.length, 1);
  assert.deepEqual(axesOf(captured[0]), [{ id: "y_°C", side: "left", shown: true }]);
  for (const ds of captured[0].data.datasets) {
    assert.equal(ds.yAxisID, "y_°C");
  }
});

test("a group reporting several units becomes one chart per unit", () => {
  const { captured, chart, body } = loadModule();
  chart.chartsEl = body;
  chart.render({
    wind_speed: series("Wind Speed", "m/s", "weather", [2.2, 3]),
    wind_gust: series("Wind Gust", "m/s", "weather", [4, 5]),
    wind_direction: series("Wind Direction", "°", "weather", [167, 170]),
    rainfall_1h: series("Rainfall 1h", "mm", "weather", [0.2, 0.4]),
  });

  // One chart per unit, each with exactly one visible left axis.
  assert.equal(captured.length, 3);
  const titles = body.children.map((col) => col.children[0].textContent);
  assert.deepEqual(titles, ["Weather · °", "Weather · m/s", "Weather · mm"]);
  for (const cfg of captured) {
    const axes = axesOf(cfg);
    assert.equal(axes.length, 1);
    assert.equal(axes[0].side, "left");
    assert.ok(axes[0].shown);
    for (const ds of cfg.data.datasets) {
      assert.equal(ds.yAxisID, axes[0].id);
    }
  }
});

test("a single-unit group keeps its plain title", () => {
  const { captured, chart, body } = loadModule();
  chart.chartsEl = body;
  chart.render({
    one_wire_temperature_ch0: series("One Wire Temperature Ch0", "°C", "environment", [5.5, 6]),
    temperature: series("Temperature", "°C", "environment", [6.2, 6.5]),
  });
  assert.deepEqual(
    body.children.map((col) => col.children[0].textContent),
    ["Environment"]
  );
  assert.equal(captured.length, 1);
});

test("axes are keyed by unit, not by metric name", () => {
  const { chart } = loadModule();
  assert.equal(window.NodeTelemetryAxes.axisIdFor("°C"), window.NodeTelemetryAxes.axisIdFor("°C"));
  assert.notEqual(window.NodeTelemetryAxes.axisIdFor("°C"), window.NodeTelemetryAxes.axisIdFor("mm"));
  assert.equal(window.NodeTelemetryAxes.axisIdFor(""), "y_value");
  chart.destroyCharts();
});
