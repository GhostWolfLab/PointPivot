/**
 * kline-lite.js — tiny dependency-free candlestick chart for decision replay.
 *
 * Usage:
 *   new KlineLite(canvas, {
 *     candles: [[ts_ms, open, high, low, close, volume], ...],
 *     markers: [{ index, label, color, position: 'above' | 'below' }],
 *     lines:   [{ price, label, color }],
 *   });
 *
 * Candles are drawn in Beijing time (UTC+8); colors follow the page theme
 * (--success / --danger) so light and dark themes both stay readable.
 */
(function (global) {
  'use strict';

  function pad2(n) { return String(n).padStart(2, '0'); }

  function niceTicks(min, max, count) {
    if (!isFinite(min) || !isFinite(max)) return { ticks: [0], min: 0, max: 1 };
    if (min === max) {
      var p = Math.abs(min) * 0.01 || 1;
      min -= p;
      max += p;
    }
    var raw = (max - min) / count;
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

  function fmtPrice(v) {
    var abs = Math.abs(v);
    if (abs >= 1000) return v.toFixed(2);
    if (abs >= 1) return v.toFixed(4);
    if (abs >= 0.01) return v.toFixed(6);
    return v.toFixed(8);
  }

  function bjParts(ts) {
    var d = new Date(Number(ts) + 8 * 3600 * 1000);
    return {
      y: d.getUTCFullYear(),
      mo: pad2(d.getUTCMonth() + 1),
      day: pad2(d.getUTCDate()),
      h: pad2(d.getUTCHours()),
      mi: pad2(d.getUTCMinutes()),
    };
  }

  function KlineLite(canvas, config) {
    if (typeof canvas === 'string') canvas = document.getElementById(canvas);
    if (!canvas) throw new Error('kline-lite: canvas not found');
    this.canvas = canvas;
    this.ctx = canvas.getContext('2d');
    this.config = config || {};
    this._onResize = this.render.bind(this);
    if (!canvas._klineLiteBound) {
      canvas._klineLiteBound = true;
      global.addEventListener('resize', this._onResize);
    }
    this.render();
  }

  KlineLite.prototype.destroy = function () {
    global.removeEventListener('resize', this._onResize);
    this.canvas._klineLiteBound = false;
  };

  KlineLite.prototype.render = function () {
    var canvas = this.canvas;
    var ctx = this.ctx;
    var cfg = this.config || {};
    var candles = [];
    (cfg.candles || []).forEach(function (c) {
      if (!c || c.length < 5) return;
      var row = {
        ts: Number(c[0]), o: Number(c[1]), h: Number(c[2]),
        l: Number(c[3]), c: Number(c[4]),
      };
      if ([row.ts, row.o, row.h, row.l, row.c].every(isFinite)) candles.push(row);
    });

    var css = global.getComputedStyle(document.documentElement);
    var up = (css.getPropertyValue('--success') || '#00e07a').trim() || '#00e07a';
    var down = (css.getPropertyValue('--danger') || '#ff5c5c').trim() || '#ff5c5c';
    var textColor = (css.getPropertyValue('--text-2') || '#74907f').trim() || '#74907f';
    var gridColor = (css.getPropertyValue('--chart-grid') || '#1a2a21').trim() || '#1a2a21';

    var rect = canvas.getBoundingClientRect();
    var parent = canvas.parentNode;
    var parentW = parent && parent.clientWidth ? parent.clientWidth - 8 : 0;
    var cssW = Math.max(260, Math.floor(parentW || rect.width || 600));
    var attrH = parseInt(canvas.getAttribute('height'), 10);
    var cssH = Math.max(200, attrH || 280);
    var dpr = global.devicePixelRatio || 1;

    canvas.width = Math.floor(cssW * dpr);
    canvas.height = Math.floor(cssH * dpr);
    canvas.style.width = cssW + 'px';
    canvas.style.height = cssH + 'px';
    ctx.setTransform(dpr, 0, 0, dpr, 0, 0);
    ctx.clearRect(0, 0, cssW, cssH);

    if (!candles.length) {
      ctx.fillStyle = textColor;
      ctx.font = '12px "Segoe UI", "PingFang SC", system-ui, sans-serif';
      ctx.textAlign = 'center';
      ctx.textBaseline = 'middle';
      ctx.fillText('暂无K线数据', cssW / 2, cssH / 2);
      return;
    }

    var overlayLines = (cfg.lines || []).filter(function (l) {
      return l && isFinite(Number(l.price));
    });

    var lo = Infinity, hi = -Infinity;
    candles.forEach(function (c) {
      if (c.l < lo) lo = c.l;
      if (c.h > hi) hi = c.h;
    });
    overlayLines.forEach(function (l) {
      var p = Number(l.price);
      if (p < lo) lo = p;
      if (p > hi) hi = p;
    });

    var padLeft = 8, padRight = 78, padTop = 26, padBottom = 22;
    var plotW = cssW - padLeft - padRight;
    var plotH = cssH - padTop - padBottom;
    if (plotW <= 10 || plotH <= 10) return;

    var pad = (hi - lo) * 0.06 || Math.abs(hi) * 0.005 || 1;
    var scale = niceTicks(lo - pad, hi + pad, 5);
    var yAt = function (p) {
      return padTop + (scale.max - p) / (scale.max - scale.min || 1) * plotH;
    };
    var slot = plotW / candles.length;
    var xAt = function (i) { return padLeft + slot * (i + 0.5); };

    // ── grid + price labels ────────────────────────────────────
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
      ctx.fillText(fmtPrice(t), padLeft + plotW + 6, y);
    });

    // ── time labels ────────────────────────────────────────────
    var first = bjParts(candles[0].ts);
    var last = bjParts(candles[candles.length - 1].ts);
    var sameDay = first.y === last.y && first.mo === last.mo && first.day === last.day;
    var maxXTicks = Math.max(2, Math.floor(plotW / 78));
    var stride = Math.max(1, Math.ceil(candles.length / maxXTicks));
    ctx.textAlign = 'center';
    ctx.textBaseline = 'top';
    ctx.fillStyle = textColor;
    for (var i = 0; i < candles.length; i += stride) {
      var p = bjParts(candles[i].ts);
      var label = sameDay ? p.h + ':' + p.mi : p.mo + '-' + p.day + ' ' + p.h + ':' + p.mi;
      ctx.fillText(label, xAt(i), padTop + plotH + 8);
    }

    // ── candles ────────────────────────────────────────────────
    var bodyW = Math.max(1, Math.min(14, slot * 0.62));
    candles.forEach(function (c, idx) {
      var x = xAt(idx);
      var color = c.c >= c.o ? up : down;
      ctx.strokeStyle = color;
      ctx.fillStyle = color;
      ctx.lineWidth = Math.max(1, Math.min(2, slot * 0.12));
      ctx.beginPath();
      ctx.moveTo(x, yAt(c.h));
      ctx.lineTo(x, yAt(c.l));
      ctx.stroke();
      var openY = yAt(c.o);
      var closeY = yAt(c.c);
      var top = Math.min(openY, closeY);
      var bodyH = Math.max(1, Math.abs(closeY - openY));
      ctx.fillRect(x - bodyW / 2, top, bodyW, bodyH);
    });

    // ── last price line ────────────────────────────────────────
    var lastCandle = candles[candles.length - 1];
    var lastColor = lastCandle.c >= lastCandle.o ? up : down;
    var lastY = yAt(lastCandle.c);
    ctx.save();
    ctx.setLineDash([4, 4]);
    ctx.strokeStyle = lastColor;
    ctx.lineWidth = 1;
    ctx.beginPath();
    ctx.moveTo(padLeft, lastY);
    ctx.lineTo(padLeft + plotW, lastY);
    ctx.stroke();
    ctx.restore();
    ctx.fillStyle = lastColor;
    ctx.fillRect(padLeft + plotW + 2, lastY - 8, padRight - 6, 16);
    ctx.fillStyle = '#00160c';
    ctx.textAlign = 'left';
    ctx.textBaseline = 'middle';
    ctx.font = '11px Consolas, "Cascadia Mono", monospace';
    ctx.fillText(fmtPrice(lastCandle.c), padLeft + plotW + 6, lastY);

    // ── custom horizontal lines (TP / SL...) ───────────────────
    overlayLines.forEach(function (l) {
      var yp = yAt(Number(l.price));
      var color = l.color || textColor;
      ctx.save();
      ctx.setLineDash([6, 4]);
      ctx.strokeStyle = color;
      ctx.lineWidth = 1.2;
      ctx.beginPath();
      ctx.moveTo(padLeft, yp);
      ctx.lineTo(padLeft + plotW, yp);
      ctx.stroke();
      ctx.restore();
      ctx.fillStyle = color;
      ctx.font = '11px "Segoe UI", "PingFang SC", system-ui, sans-serif';
      ctx.textAlign = 'left';
      ctx.textBaseline = 'bottom';
      ctx.fillText((l.label || '') + ' ' + fmtPrice(Number(l.price)),
                   padLeft + 6, yp - 3);
    });

    // ── decision markers ───────────────────────────────────────
    (cfg.markers || []).forEach(function (m) {
      var idx = Math.max(0, Math.min(candles.length - 1, parseInt(m.index, 10) || 0));
      var c = candles[idx];
      var x = xAt(idx);
      var color = m.color || textColor;
      var above = m.position !== 'below';
      var anchorY = above ? yAt(c.h) - 10 : yAt(c.l) + 10;
      if (above) anchorY = Math.max(padTop + 24, anchorY);
      else anchorY = Math.min(padTop + plotH - 24, anchorY);

      ctx.fillStyle = color;
      ctx.beginPath();
      if (above) {
        ctx.moveTo(x, anchorY);
        ctx.lineTo(x - 5, anchorY - 8);
        ctx.lineTo(x + 5, anchorY - 8);
      } else {
        ctx.moveTo(x, anchorY);
        ctx.lineTo(x - 5, anchorY + 8);
        ctx.lineTo(x + 5, anchorY + 8);
      }
      ctx.closePath();
      ctx.fill();

      ctx.font = '11px "Segoe UI", "PingFang SC", system-ui, sans-serif';
      ctx.textAlign = 'center';
      ctx.textBaseline = 'middle';
      var text = String(m.label || '');
      var textW = ctx.measureText(text).width + 12;
      var tx = Math.min(Math.max(x, padLeft + textW / 2), padLeft + plotW - textW / 2);
      var ty = above ? anchorY - 20 : anchorY + 20;
      ctx.fillStyle = color;
      ctx.fillRect(tx - textW / 2, ty - 8, textW, 16);
      ctx.fillStyle = '#00160c';
      ctx.fillText(text, tx, ty);
    });
  };

  global.KlineLite = KlineLite;
})(window);
