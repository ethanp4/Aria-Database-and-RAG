// Analytics charts (Plotly.js, loaded from the CDN with SRI before this file).
//
// Each chart is a <div data-chart="<id>"> whose spec sits in <script type="application/json"
// id="<id>"> (Django json_script: no inline JS, CSP-friendly). Colours are read from the
// aria.css tokens at render time (--color-chart-1..3, grid, axis, text, surface), and every
// chart re-renders when the theme changes (theme.js / the head script set data-theme on
// <html>). Series colours follow the series slot, never its rank. Identity never relies on
// colour alone: 2+ series get a legend, the emphasised bar gets a direct value label, and
// every chart links to a table with the same numbers.
(function () {
  'use strict';

  var BAR_MAX_PX = 24;
  var charts = [];

  function token(name) {
    return getComputedStyle(document.documentElement).getPropertyValue(name).trim();
  }

  function full(value, format) {
    if (value === null || value === undefined) { return 'no data'; }
    if (format === 'money') {
      return 'CAD ' + value.toLocaleString('en-CA', { minimumFractionDigits: 2, maximumFractionDigits: 2 });
    }
    if (format === 'hours') { return value.toLocaleString('en-CA', { maximumFractionDigits: 1 }) + ' h'; }
    return value.toLocaleString('en-CA', { maximumFractionDigits: 1 });
  }

  function short(value, format) {
    var prefix = format === 'money' ? 'CAD ' : '';
    var a = Math.abs(value);
    var body;
    if (a >= 1e6) { body = (value / 1e6).toFixed(2) + 'M'; }
    else if (a >= 1e4) { body = Math.round(value / 1e3) + 'K'; }
    else { body = value.toLocaleString('en-CA', { maximumFractionDigits: 0 }); }
    return prefix + body;
  }

  function render(el) {
    var source = document.getElementById(el.getAttribute('data-chart'));
    if (!source) { return; }
    var spec = JSON.parse(source.textContent);
    if (!window.Plotly) {
      el.classList.add('is-unavailable');
      el.removeAttribute('aria-hidden');
      el.textContent = 'The chart could not load. The same numbers are in the table.';
      return;
    }
    var palette = [token('--color-chart-1'), token('--color-chart-2'), token('--color-chart-3')];
    var text = token('--color-text-primary');
    var muted = token('--color-text-secondary');
    var grid = token('--color-chart-grid');
    var axis = token('--color-chart-axis');
    var surface = token('--color-bg-surface');
    var deemphasis = token('--color-border-control');
    var font = token('--font-body') || 'sans-serif';

    var cats = spec.categories;
    var bars = spec.series.filter(function (s) { return s.type !== 'line'; });
    var plotWidth = Math.max(el.clientWidth - 90, 120);
    var slot = plotWidth / Math.max(cats.length, 1);
    var perBar = spec.kind === 'stacked' ? 1 : Math.max(bars.length, 1);
    var width = Math.min(0.8 / perBar, BAR_MAX_PX / slot);
    var single = spec.series.length === 1;
    var highlight = spec.highlight;

    var traces = spec.series.map(function (s) {
      var color = palette[(s.slot || 1) - 1] || palette[0];
      var custom = s.values.map(function (v) { return full(v, spec.format); });
      if (s.type === 'line') {
        return {
          type: 'scatter', mode: 'lines+markers', name: s.name, x: cats, y: s.values,
          line: { color: color, width: 2 }, marker: { size: 8, color: color, line: { color: surface, width: 2 } },
          customdata: custom, hovertemplate: '%{x}: %{customdata}<extra>' + s.name + '</extra>'
        };
      }
      var markerColor = color;
      if (single && highlight !== null && highlight !== undefined) {
        // emphasis: the one bar the story is about in the series colour, the rest de-emphasised
        markerColor = s.values.map(function (_, i) { return i === highlight ? color : deemphasis; });
      }
      return {
        type: 'bar', name: s.name, x: cats, y: s.values, width: width,
        marker: { color: markerColor, cornerradius: 4 },
        customdata: custom, hovertemplate: '%{x}: %{customdata}<extra>' + s.name + '</extra>'
      };
    });

    var annotations = [];
    var shapes = [];
    if (single && highlight !== null && highlight !== undefined && spec.series[0].values[highlight] !== null) {
      var v = spec.series[0].values[highlight];
      annotations.push({ x: cats[highlight], y: v, text: short(v, spec.format), showarrow: false,
                         yanchor: 'bottom', yshift: 4, font: { color: text, size: 14, family: font } });
    }
    if (spec.threshold) {
      var at = spec.threshold.index - 0.5;
      shapes.push({ type: 'line', xref: 'x', yref: 'paper', x0: at, x1: at, y0: 0, y1: 1,
                    line: { color: axis, width: 1 } });
      annotations.push({ x: at, xref: 'x', y: 1, yref: 'paper', text: spec.threshold.label, showarrow: false,
                         xanchor: 'right', yanchor: 'top', xshift: -4, font: { color: muted, size: 13, family: font } });
    }

    // counts are whole numbers: no "800m" ticks on small queues
    var maxVal = 0;
    spec.series.forEach(function (s) { s.values.forEach(function (x) { if (x > maxVal) { maxVal = x; } }); });
    var countAxis = spec.format === 'count';

    var layout = {
      paper_bgcolor: 'transparent', plot_bgcolor: 'transparent',
      font: { family: font, color: muted, size: 14 },
      margin: { l: 8, r: 8, t: spec.series.length > 1 ? 40 : 16, b: 8 },
      barmode: spec.kind === 'stacked' ? 'stack' : 'group', bargap: 0.3, bargroupgap: 0.08,
      showlegend: spec.series.length > 1,
      legend: { orientation: 'h', traceorder: 'normal', x: 0, xanchor: 'left', y: 1.02, yanchor: 'bottom', font: { color: text, size: 14 } },
      hovermode: spec.series.length > 1 ? 'x unified' : 'closest',
      hoverlabel: { bgcolor: surface, bordercolor: axis, font: { color: text, family: font, size: 14 } },
      xaxis: { type: 'category', showgrid: false, showline: true, linecolor: axis, ticks: '', fixedrange: true,
               automargin: true, tickfont: { color: muted } },
      yaxis: { gridcolor: grid, gridwidth: 1, zeroline: false, showline: false, fixedrange: true, automargin: true,
               rangemode: 'tozero', tickformat: countAxis ? ',d' : '~s',
               dtick: countAxis && maxVal <= 5 ? 1 : undefined, tickprefix: spec.format === 'money' ? 'CAD ' : '',
               title: spec.yTitle ? { text: spec.yTitle, font: { color: muted } } : undefined,
               tickfont: { color: muted } },
      annotations: annotations, shapes: shapes
    };
    window.Plotly.react(el, traces, layout, { displayModeBar: false, responsive: true });
  }

  function renderAll() { charts.forEach(render); }

  function start() {
    charts = Array.prototype.slice.call(document.querySelectorAll('[data-chart]'));
    if (!charts.length) { return; }
    renderAll();
    // the theme can change at any time (menu, OS setting in auto, another tab)
    new MutationObserver(renderAll).observe(document.documentElement,
      { attributes: true, attributeFilter: ['data-theme'] });
    var timer = null;
    window.addEventListener('resize', function () {
      window.clearTimeout(timer);
      timer = window.setTimeout(renderAll, 150);
    });
  }

  if (document.readyState === 'loading') { document.addEventListener('DOMContentLoaded', start); }
  else { start(); }
})();
