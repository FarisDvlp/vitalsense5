/* Real-time ICU sweep PPG waveform HTML5 Canvas renderer (HiDPI, labeled axes & responsive) */

(function (global) {
  "use strict";

  const BG_COLOR = "#FFFFFF";
  const GRID_COLOR = "#E4E4E4";
  const AXIS_BORDER_COLOR = "#E2E8F0";
  const AXIS_TEXT_COLOR = "#475569";
  const TRACE_COLOR = "#1B75BC";
  const LEAD_DOT_COLOR = "#27AAE1";

  const PAD_TOP = 24;
  const PAD_LEFT = 48;
  const PAD_RIGHT = 16;
  const PAD_BOTTOM = 28;

  class PPGCanvasRenderer {
    constructor(canvas, opts = {}) {
      this.canvas = canvas;
      this.ctx = canvas.getContext("2d");
      this.sampleRateHz = opts.sampleRateHz || 200;
      this.windowSeconds = opts.windowSeconds || 10;
      this.gapSeconds = opts.gapSeconds || 0.25;

      this.capacity = Math.max(200, Math.round(this.sampleRateHz * this.windowSeconds));
      this.gapCount = Math.max(10, Math.round(this.sampleRateHz * this.gapSeconds));
      this.ring = new Array(this.capacity).fill(null);
      this.writeIdx = 0;
      this.hasData = false;
      this.recentHistory = [];

      // Smooth 60 FPS paced jitter buffer
      this._queue = [];
      this._queueHead = 0;
      this._sampleCredit = 0;
      this._lastRafMs = null;

      this._rafId = null;
      this._dirty = true;
      this._width = 0;
      this._height = 0;

      this._resizeObserver = null;
      if (typeof ResizeObserver !== "undefined" && this.canvas.parentElement) {
        this._resizeObserver = new ResizeObserver(() => this.resize());
        this._resizeObserver.observe(this.canvas.parentElement);
      }
      global.addEventListener("resize", () => this.resize());
      this.resize();
    }

    resize() {
      const parent = this.canvas.parentElement;
      if (!parent) return;
      const rect = parent.getBoundingClientRect();
      const cssW = Math.floor(rect.width);
      const cssH = Math.floor(rect.height);
      if (cssW <= 0 || cssH <= 0) return;
      const dpr = Math.max(1, global.devicePixelRatio || 1);
      const targetW = Math.round(cssW * dpr);
      const targetH = Math.round(cssH * dpr);
      if (this.canvas.width !== targetW || this.canvas.height !== targetH) {
        this.canvas.width = targetW;
        this.canvas.height = targetH;
      }
      this.ctx.setTransform(dpr, 0, 0, dpr, 0, 0);
      this._width = cssW;
      this._height = cssH;
      this._dirty = true;
    }

    appendSamples(samples) {
      if (!Array.isArray(samples) || samples.length === 0) return;
      for (let i = 0; i < samples.length; i++) {
        const v = Number(samples[i]);
        if (!Number.isFinite(v)) continue;
        this._queue.push(Math.max(-1.0, Math.min(1.0, v)));
      }
      // Prevent unbounded latency pile-up (e.g., backgrounded browser tab)
      const maxBacklog = Math.round(this.sampleRateHz * 1.5);
      const keepNewest = Math.round(this.sampleRateHz * 0.25);
      const queued = this._queue.length - this._queueHead;
      if (queued > maxBacklog) {
        this._queueHead = this._queue.length - keepNewest;
      }
    }

    _drainPaced(dtSec) {
      const queued = this._queue.length - this._queueHead;
      if (queued <= 0) {
        this._sampleCredit = 0;
        return;
      }
      const targetCushion = Math.round(this.sampleRateHz * 0.08);
      let rate = this.sampleRateHz;
      if (queued > targetCushion) {
        rate += (queued - targetCushion) * 3.0;
      } else if (queued < Math.floor(targetCushion * 0.5)) {
        rate *= 0.9;
      }
      this._sampleCredit += rate * dtSec;
      const count = Math.min(queued, Math.floor(this._sampleCredit));
      if (count <= 0) return;
      this._sampleCredit -= count;

      for (let i = 0; i < count; i++) {
        const clamped = this._queue[this._queueHead++];
        this.ring[this.writeIdx] = clamped;
        this.writeIdx = (this.writeIdx + 1) % this.capacity;
        this.recentHistory.push(clamped);
        this.hasData = true;
      }
      if (this.recentHistory.length > this.capacity * 2) {
        this.recentHistory = this.recentHistory.slice(this.recentHistory.length - this.capacity);
      }
      if (this._queueHead > 1024) {
        this._queue = this._queue.slice(this._queueHead);
        this._queueHead = 0;
      }
      // Blank ahead for clinical sweep erase bar
      for (let g = 0; g < this.gapCount; g++) {
        this.ring[(this.writeIdx + g) % this.capacity] = null;
      }
      this._dirty = true;
    }

    getRecentSamples(maxCount = 1000) {
      if (this.recentHistory.length <= maxCount) {
        return this.recentHistory.slice();
      }
      return this.recentHistory.slice(this.recentHistory.length - maxCount);
    }

    clear() {
      this.ring.fill(null);
      this.writeIdx = 0;
      this.hasData = false;
      this.recentHistory = [];
      this._queue = [];
      this._queueHead = 0;
      this._sampleCredit = 0;
      this._lastRafMs = null;
      this._dirty = true;
    }

    start() {
      if (this._rafId !== null) return;
      this._lastRafMs = null;
      const tick = (nowMs) => {
        const dtSec =
          this._lastRafMs === null
            ? 1 / 60
            : Math.min(0.1, Math.max(0, (nowMs - this._lastRafMs) / 1000));
        this._lastRafMs = nowMs;
        this._drainPaced(dtSec);
        if (this._dirty) {
          this.draw();
          this._dirty = false;
        }
        this._rafId = global.requestAnimationFrame(tick);
      };
      this._rafId = global.requestAnimationFrame(tick);
    }

    stop() {
      if (this._rafId !== null) {
        global.cancelAnimationFrame(this._rafId);
        this._rafId = null;
      }
    }

    draw() {
      const ctx = this.ctx;
      const w = this._width;
      const h = this._height;
      if (!ctx || w <= 0 || h <= 0) return;

      const plotX = PAD_LEFT;
      const plotY = PAD_TOP;
      const plotW = Math.max(40, w - PAD_LEFT - PAD_RIGHT);
      const plotH = Math.max(40, h - PAD_TOP - PAD_BOTTOM);

      // 1. Clean Clinical White Background
      ctx.fillStyle = BG_COLOR;
      ctx.fillRect(0, 0, w, h);

      // 2. Y-Axis Title
      ctx.fillStyle = AXIS_TEXT_COLOR;
      ctx.font = '12px "Inter", -apple-system, BlinkMacSystemFont, "Segoe UI", sans-serif';
      ctx.textAlign = "left";
      ctx.textBaseline = "middle";
      ctx.fillText("Amplitude (a.u.)", plotX, 12);

      // 3. Plot Grid (#E4E4E4): 10 horizontal seconds x 4 vertical divisions
      const xDivs = Math.max(1, Math.round(this.windowSeconds));
      const yDivs = 4;

      ctx.strokeStyle = GRID_COLOR;
      ctx.lineWidth = 1;
      ctx.beginPath();
      for (let i = 1; i < xDivs; i++) {
        const px = Math.floor(plotX + (plotW * i) / xDivs) + 0.5;
        ctx.moveTo(px, plotY);
        ctx.lineTo(px, plotY + plotH);
      }
      for (let j = 1; j < yDivs; j++) {
        const py = Math.floor(plotY + (plotH * j) / yDivs) + 0.5;
        ctx.moveTo(plotX, py);
        ctx.lineTo(plotX + plotW, py);
      }
      ctx.stroke();

      // Subtle plot frame
      ctx.strokeStyle = AXIS_BORDER_COLOR;
      ctx.lineWidth = 1;
      ctx.strokeRect(
        Math.floor(plotX) + 0.5,
        Math.floor(plotY) + 0.5,
        Math.floor(plotW),
        Math.floor(plotH)
      );

      // 4. Y-Axis Tick Labels (1.00 .. 0.00)
      ctx.fillStyle = AXIS_TEXT_COLOR;
      ctx.font = '12px "JetBrains Mono", ui-monospace, SFMono-Regular, Menlo, Consolas, monospace';
      ctx.textAlign = "right";
      ctx.textBaseline = "middle";
      const yLabels = ["1.00", "0.75", "0.50", "0.25", "0.00"];
      for (let j = 0; j < yLabels.length; j++) {
        const py = plotY + (plotH * j) / yDivs;
        ctx.fillText(yLabels[j], plotX - 8, py);
      }

      // 5. X-Axis Tick Labels (0 s .. 10 s; every 2 s on narrow viewports)
      const labelStep = w < 520 ? 2 : 1;
      ctx.textBaseline = "top";
      for (let i = 0; i <= xDivs; i += labelStep) {
        const px = plotX + (plotW * i) / xDivs;
        if (i === 0) {
          ctx.textAlign = "left";
        } else if (i === xDivs) {
          ctx.textAlign = "right";
        } else {
          ctx.textAlign = "center";
        }
        ctx.fillText(i + " s", px, plotY + plotH + 8);
      }

      if (!this.hasData) return;

      // 6. Clipped Waveform Trace (VitalSense Blue, segmented across erase gap)
      const innerTop = plotY + 8;
      const innerBottom = plotY + plotH - 8;
      const midY = (innerTop + innerBottom) * 0.5;
      const ampY = (innerBottom - innerTop) * 0.5;
      const xStep = plotW / Math.max(1, this.capacity - 1);

      ctx.save();
      ctx.beginPath();
      ctx.rect(plotX, plotY, plotW, plotH);
      ctx.clip();

      ctx.strokeStyle = TRACE_COLOR;
      ctx.lineWidth = 2;
      ctx.lineJoin = "round";
      ctx.lineCap = "round";

      let drawingSegment = false;
      ctx.beginPath();
      for (let i = 0; i < this.capacity; i++) {
        const val = this.ring[i];
        if (val === null) {
          if (drawingSegment) {
            ctx.stroke();
            ctx.beginPath();
            drawingSegment = false;
          }
          continue;
        }
        const x = plotX + i * xStep;
        const y = midY - val * ampY;
        if (!drawingSegment) {
          ctx.moveTo(x, y);
          drawingSegment = true;
        } else {
          ctx.lineTo(x, y);
        }
      }
      if (drawingSegment) {
        ctx.stroke();
      }

      // 7. Leading Sweep Dot (VitalSense Cyan)
      const leadIdx = (this.writeIdx - 1 + this.capacity) % this.capacity;
      const leadVal = this.ring[leadIdx];
      if (leadVal !== null) {
        ctx.fillStyle = LEAD_DOT_COLOR;
        ctx.beginPath();
        ctx.arc(plotX + leadIdx * xStep, midY - leadVal * ampY, 3.5, 0, Math.PI * 2);
        ctx.fill();
      }

      ctx.restore();
    }
  }

  global.VS5PPGCanvasRenderer = PPGCanvasRenderer;
})(window);
