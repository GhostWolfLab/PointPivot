/**
 * chart-lite.js — a tiny dependency-free line chart.
 *
 * The project used to load Chart.js from a CDN. That breaks the whole UI on an
 * offline machine (and behind a blocked CDN), so the two equity charts are now
 * drawn by this ~150-line canvas renderer. It implements only the slice of the
 * Chart.js API the templates actually pass in:
 *
 *   new Chart(canvas, {
 *     type: 'line',
 *     data: { labels: [...], datasets: [{ label, data, borderColor,
 *                                         backgroundColor, fill, tension,
 *                                         pointRadius }] },
 *     options: { responsive: true,
 *                plugins: { legend: { display, labels: { color } } },
 *                scales: { x: { ticks: { maxTicksLimit, color }, grid: { color } },
 *                          y: { ticks: { color }, grid: { color } } } },
 *   })
 *
 * Everything is redrawn from the config, so no instance methods are needed.
 */
(function (global) {
  'use strict';

  function toNumber(v) {
    var n = typeof v === 'number' ? v : parseFloat(v);
    return isFinite(n) ? n : null;
  }

  /** Nice round tick values covering [min, max]. */
  function niceTicks(min, max, count) {
    if (!isFinite(min) || !isFinite(max)) return { ticks: [0], min: 0, max: 1 };
    if (min === max) {
      var pad = Math.abs(min) * 0.01 || 1;
      min -= pad;
      max += pad;
    }
    var span = max - min;
    var raw = span / count;
    var mag = Math.pow(10, Math.floor(Math.log(raw) / Math.LN10));
    var norm = raw / mag;
    var step = (norm >= 5 ? 10 : norm >= 2 ? 5 : norm >= 1 ? 2 : 1) * mag;
    var start = Math.floor(min / step) * step;
    var end = Math.ceil(max / step) * step;
    var ticks = [];
    for (var v = start; v <= end + step * 0.5; v += step) {
      ticks.push(Math.round(v / step) * step);
    }
    return { ticks: ticks, min: start, max: end };
  }

  function fmtY(v) {
    var abs = Math.abs(v);
    if (abs >= 1e9) return (v / 1e9).toFixed(2) + 'B';
    if (abs >= 1e6) return (v / 1e6).toFixed(2) + 'M';
    if (abs >= 1e4) return (v / 1e3).toFixed(1) + 'K';
    if (abs >= 100) return v.toFixed(0);
    if (abs >= 1) return v.toFixed(2);
    return v.toFixed(4);
  }

  function Chart(canvas, config) {
    if (typeof canvas === 'string') canvas = document.getElementById(canvas);
    if (!canvas) throw new Error('chart-lite: canvas not found');

    this.canvas = canvas;
    this.ctx = canvas.getContext('2d');
    this.config = config || {};
    this._onResize = this.render.bind(this);

    if (!canvas._chartLiteBound) {
      canvas._chartLiteBound = true;
      global.addEventListener('resize', this._onResize);
    }
    this.render();
  }

  Chart.prototype.destroy = function () {
    global.removeEventListener('resize', this._onResize);
    this.canvas._chartLiteBound = false;
  };

  Chart.prototype.render = function () {
    var canvas = this.canvas;
    var ctx = this.ctx;
    var cfg = this.config || {};
    var data = cfg.data || {};
    var datasets = data.datasets || [];
    var labels = data.labels || [];
    var opts = cfg.options || {};
    var plugins = opts.plugins || {};
    var scales = opts.scales || {};
    var xOpts = scales.x || {};
    var yOpts = scales.y || {};
    var xTicks = xOpts.ticks || {};
    var yTicks = yOpts.ticks || {};
    var textColor = xTicks.color || yTicks.color || '#9fb3a6';
    var gridColor = (xOpts.grid && xOpts.grid.color) || (yOpts.grid && yOpts.grid.color) || '#223129';

    // ── sizing (device-pixel aware) ─────────────────────────────
    // A <canvas> without an explicit CSS width defaults to 300px, which would
    // ignore the card it sits in, so prefer the parent's content width.
    var rect = canvas.getBoundingClientRect();
    var parent = canvas.parentNode;
    var parentW = parent && parent.clientWidth ? parent.clientWidth - 24 : 0;
    var cssW = Math.max(240, Math.floor(parentW || rect.width || 600));
    var attrH = parseInt(canvas.getAttribute('height'), 10);
    var cssH = Math.max(180, attrH || 0, Math.floor(rect.height || 0));
    var dpr = global.devicePixelRatio || 1;

    canvas.width = Math.floor(cssW * dpr);
    canvas.height = Math.floor(cssH * dpr);
    canvas.style.width = cssW + 'px';
    canvas.style.height = cssH + 'px';
    ctx.setTransform(dpr, 0, 0, dpr, 0, 0);
    ctx.clearRect(0, 0, cssW, cssH);

    if (!datasets.length) return;

    // ── value range ─────────────────────────────────────────────
    var values = [];
    datasets.forEach(function (ds) {
      (ds.data || []).forEach(function (v) {
        var n = toNumber(v);
        if (n !== null) values.push(n);
      });
    });
    if (!values.length) return;

    var vMin = Math.min.apply(null, values);
    var vMax = Math.max.apply(null, values);
    var pad = (vMax - vMin) * 0.08 || Math.abs(vMax) * 0.02 || 1;
    var scale = niceTicks(vMin - pad, vMax + pad, 5);

    // ── plot box ────────────────────────────────────────────────
    var legendOn = !(plugins.legend && plugins.legend.display === false);
    var padTop = legendOn ? 26 : 10;
    var padLeft = 62;
    var padRight = 12;
    var padBottom = 24;
    var plotW = cssW - padLeft - padRight;
    var plotH = cssH - padTop - padBottom;
    if (plotW <= 10 || plotH <= 10) return;

    var xAt = function (i) {
      return labels.length <= 1
        ? padLeft + plotW / 2
        : padLeft + (plotW * i) / (labels.length - 1);
    };
    var yAt = function (v) {
      var t = (v - scale.min) / (scale.max - scale.min || 1);
      return padTop + plotH - t * plotH;
    };

    // ── horizontal grid + y labels ──────────────────────────────
    ctx.font = '11px "Segoe UI", "PingFang SC", system-ui, sans-serif';
    ctx.textBaseline = 'middle';
    ctx.textAlign = 'right';
    scale.ticks.forEach(function (t) {
      var y = yAt(t);
      if (y < padTop - 1 || y > padTop + plotH + 1) return;
      ctx.strokeStyle = gridColor;
      ctx.lineWidth = 1;
      ctx.beginPath();
      ctx.moveTo(padLeft, Math.round(y) + 0.5);
      ctx.lineTo(padLeft + plotW, Math.round(y) + 0.5);
      ctx.stroke();
      ctx.fillStyle = textColor;
      ctx.fillText(fmtY(t), padLeft - 8, y);
    });

    // ── x labels (thinned to the space actually available) ──────
    var maxTicks = Math.max(2, parseInt(xTicks.maxTicksLimit, 10) || 8);
    // When dates differ per tick the label is longer (MM-DD HH:MM), so leave
    // more room between them to avoid overlapping text.
    var labelStrs = labels.map(function (l) { return String(l); });
    var dateRe = /^(\d{4}-\d{2}-\d{2})/;
    var firstDate = (labelStrs[0] && labelStrs[0].match(dateRe) || [null, ''])[1];
    var sameDay = labelStrs.every(function (s) {
      return (s.match(dateRe) || [null, ''])[1] === firstDate;
    });
    var perTick = firstDate && !sameDay ? 92 : 72;
    var fitTicks = Math.max(2, Math.floor(plotW / perTick));
    maxTicks = Math.min(maxTicks, fitTicks);
    var stride = Math.max(1, Math.ceil(labels.length / maxTicks));
    ctx.textAlign = 'center';
    ctx.textBaseline = 'top';
    ctx.fillStyle = textColor;
    for (var i = 0; i < labels.length; i += stride) {
      var rawLabel = labelStrs[i];
      var tickText = rawLabel;
      if (firstDate) {
        // Same day: only the time matters. Multi-day: keep MM-DD HH:MM.
        tickText = sameDay ? rawLabel.replace(/^.*\s/, '') : rawLabel.replace(/^\d{4}-/, '');
      }
      ctx.fillText(tickText, xAt(i), padTop + plotH + 8);
    }

    // ── series ──────────────────────────────────────────────────
    datasets.forEach(function (ds) {
      var pts = (ds.data || []).map(function (v, i) {
        var n = toNumber(v);
        return n === null ? null : { x: xAt(i), y: yAt(n) };
      });

      if (ds.fill) {
        var first = null, last = null;
        for (var i2 = 0; i2 < pts.length; i2++) {
          if (pts[i2]) { if (first === null) first = i2; last = i2; }
        }
        if (first !== null) {
          ctx.beginPath();
          ctx.moveTo(pts[first].x, padTop + plotH);
          for (var j = first; j <= last; j++) {
            if (pts[j]) ctx.lineTo(pts[j].x, pts[j].y);
          }
          ctx.lineTo(pts[last].x, padTop + plotH);
          ctx.closePath();
          ctx.fillStyle = ds.backgroundColor || 'rgba(0,255,136,0.10)';
          ctx.fill();
        }
      }

      ctx.beginPath();
      ctx.lineWidth = ds.borderWidth || 2;
      ctx.lineJoin = 'round';
      ctx.strokeStyle = ds.borderColor || '#00ff88';
      var started = false;
      for (var k = 0; k < pts.length; k++) {
        var p = pts[k];
        if (!p) { started = false; continue; }
        if (!started) { ctx.moveTo(p.x, p.y); started = true; }
        else ctx.lineTo(p.x, p.y);
      }
      ctx.stroke();

      var radius = ds.pointRadius === undefined ? 0 : ds.pointRadius;
      if (radius > 0) {
        ctx.fillStyle = ds.borderColor || '#00ff88';
        pts.forEach(function (p) {
          if (!p) return;
          ctx.beginPath();
          ctx.arc(p.x, p.y, radius, 0, Math.PI * 2);
          ctx.fill();
        });
      }
    });

    // ── legend ──────────────────────────────────────────────────
    if (legendOn && datasets[0].label) {
      ctx.textAlign = 'left';
      ctx.textBaseline = 'middle';
      ctx.font = '12px "Segoe UI", "PingFang SC", system-ui, sans-serif';
      var legendColor = (plugins.legend && plugins.legend.labels && plugins.legend.labels.color) || textColor;
      ctx.fillStyle = datasets[0].borderColor || '#00ff88';
      ctx.fillRect(padLeft, padTop - 16, 14, 3);
      ctx.fillStyle = legendColor;
      ctx.fillText(datasets[0].label, padLeft + 20, padTop - 15);
    }
  };

  global.Chart = Chart;
})(window);
