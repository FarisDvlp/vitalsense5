/* Real-time ICU sweep PPG waveform HTML5 Canvas renderer (HiDPI & responsive) */

(function (global) {
  "use strict";

  const BG_COLOR = "#E4E4E4";
  const GRID_COLOR = "#C9C9C9";
  const TRACE_COLOR = "#313131";
  const V_SPACING = 34;
  const H_SPACING = 41.766;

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
      const cssW = parent ? parent.clientWidth : 1124;
      const cssH = parent ? parent.clientHeight : 250;
      if (cssW <= 0 || cssH <= 0) return;
      const dpr = Math.max(1, global.devicePixelRatio || 1);
      this.canvas.width = Math.round(cssW * dpr);
      this.canvas.height = Math.round(cssH * dpr);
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
        const clamped = Math.max(-1.0, Math.min(1.0, v));
        this.ring[this.writeIdx] = clamped;
        this.writeIdx = (this.writeIdx + 1) % this.capacity;
        this.recentHistory.push(clamped);
        if (this.recentHistory.length > this.capacity) {
          this.recentHistory.shift();
        }
        this.hasData = true;
      }
      // Blank ahead for ICU sweep erase bar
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
      this._dirty = true;
    }

    start() {
      if (this._rafId !== null) return;
      const tick = () => {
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

      // 1. Background & Grid
      ctx.fillStyle = BG_COLOR;
      ctx.fillRect(0, 0, w, h);

      ctx.strokeStyle = GRID_COLOR;
      ctx.lineWidth = 1.5;
      ctx.beginPath();
      for (let x = V_SPACING; x < w; x += V_SPACING) {
        ctx.moveTo(x, 0);
        ctx.lineTo(x, h);
      }
      for (let y = H_SPACING; y < h; y += H_SPACING) {
        ctx.moveTo(0, y);
        ctx.lineTo(w, y);
      }
      ctx.stroke();

      if (!this.hasData) return;

      // 2. Waveform Trace (segmented across erase gap)
      const midY = h * 0.5;
      const ampY = h * 0.42;
      const xStep = w / Math.max(1, this.capacity - 1);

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
        const x = i * xStep;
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

      // 3. Leading Sweep Dot
      const leadIdx = (this.writeIdx - 1 + this.capacity) % this.capacity;
      const leadVal = this.ring[leadIdx];
      if (leadVal !== null) {
        ctx.fillStyle = TRACE_COLOR;
        ctx.beginPath();
        ctx.arc(leadIdx * xStep, midY - leadVal * ampY, 3.5, 0, Math.PI * 2);
        ctx.fill();
      }
    }
  }

  global.VS5PPGCanvasRenderer = PPGCanvasRenderer;
})(window);
