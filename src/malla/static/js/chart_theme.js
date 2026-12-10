/*
 * Shared Chart.js theming helpers (used by telemetry history and the node
 * reach charts): dark-mode-aware colours, alpha fading, and the vertical
 * crosshair plugin. A chart opts in by setting chart._crosshairX to a
 * timestamp on hover; the plugin draws the dashed vertical line.
 */
(function () {
  "use strict";

  window.ChartTheme = {
    isDark() {
      return document.documentElement.getAttribute("data-bs-theme") === "dark";
    },

    colors() {
      const d = this.isDark();
      return {
        tick: d ? "#adb5bd" : "#6c757d",
        grid: d ? "rgba(255,255,255,0.09)" : "rgba(0,0,0,0.06)",
        text: d ? "#dee2e6" : "#495057",
        crosshair: d ? "rgba(255,255,255,0.4)" : "rgba(0,0,0,0.3)",
      };
    },

    fade(color, alpha) {
      if (alpha == null) alpha = 0.15;
      if (typeof color === "string" && color[0] === "#" && color.length === 7) {
        const r = parseInt(color.slice(1, 3), 16);
        const g = parseInt(color.slice(3, 5), 16);
        const b = parseInt(color.slice(5, 7), 16);
        return `rgba(${r},${g},${b},${alpha})`;
      }
      return color;
    },

    crosshair: {
      id: "telemetryCrosshair",
      afterDatasetsDraw(chart) {
        const x = chart._crosshairX;
        if (x == null) return;
        const xs = chart.scales.x;
        if (!xs || x < xs.min || x > xs.max) return;
        const px = xs.getPixelForValue(x);
        const area = chart.chartArea;
        const ctx = chart.ctx;
        ctx.save();
        ctx.beginPath();
        ctx.moveTo(px, area.top);
        ctx.lineTo(px, area.bottom);
        ctx.lineWidth = 1;
        ctx.setLineDash([4, 3]);
        ctx.strokeStyle = window.ChartTheme.colors().crosshair;
        ctx.stroke();
        ctx.restore();
      },
    },
  };
})();
