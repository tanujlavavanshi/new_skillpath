// SkillPath Motion & Interactive Engine
(function () {
  "use strict";

  // 0. Interactive Rising Grid & Pond Ripple Canvas Background
  const canvas = document.getElementById("ambientCanvas");
  const cursorGlow = document.getElementById("bgCursorGlow");
  const reducedMotion = window.matchMedia("(prefers-reduced-motion: reduce)").matches;

  if (canvas && !reducedMotion) {
    const ctx = canvas.getContext("2d");
    const spacing = 64;
    const hoverRadius = 230;
    const maxLift = 22;

    let width = 0;
    let height = 0;
    let cols = 0;
    let rows = 0;
    let dpr = 1;
    let nodes = [];
    const ripples = [];

    const pointer = {
      x: -9999,
      y: -9999,
      targetX: -9999,
      targetY: -9999,
      active: false,
      lastRippleX: -9999,
      lastRippleY: -9999,
      lastRippleTime: 0,
    };

    function buildGrid() {
      dpr = Math.min(window.devicePixelRatio || 1, 2);
      width = window.innerWidth;
      height = window.innerHeight;
      canvas.width = Math.floor(width * dpr);
      canvas.height = Math.floor(height * dpr);
      canvas.style.width = `${width}px`;
      canvas.style.height = `${height}px`;
      ctx.setTransform(dpr, 0, 0, dpr, 0, 0);

      cols = Math.ceil(width / spacing) + 2;
      rows = Math.ceil(height / spacing) + 2;
      nodes = new Array(cols * rows);
      for (let r = 0; r < rows; r++) {
        for (let c = 0; c < cols; c++) {
          nodes[r * cols + c] = {
            bx: (c - 0.5) * spacing,
            by: (r - 0.5) * spacing,
            x: (c - 0.5) * spacing,
            y: (r - 0.5) * spacing,
            lift: 0,
            glow: 0,
          };
        }
      }
    }

    function spawnRipple(x, y, strength = 1, echo = false) {
      ripples.push({
        x,
        y,
        r: 4,
        maxR: echo ? 310 : 250,
        speed: echo ? 3.2 : 3.7,
        strength,
        alpha: echo ? 0.24 : 0.36,
      });
      if (ripples.length > 14) ripples.shift();
    }

    window.addEventListener(
      "mousemove",
      (e) => {
        pointer.targetX = e.clientX;
        pointer.targetY = e.clientY;
        if (!pointer.active) {
          pointer.x = e.clientX;
          pointer.y = e.clientY;
          pointer.active = true;
          if (cursorGlow) cursorGlow.classList.add("is-active");
        }
        if (cursorGlow) {
          cursorGlow.style.setProperty("--mx", `${e.clientX}px`);
          cursorGlow.style.setProperty("--my", `${e.clientY}px`);
        }

        const now = performance.now();
        const distMoved = Math.hypot(e.clientX - pointer.lastRippleX, e.clientY - pointer.lastRippleY);
        if (distMoved > 46 && now - pointer.lastRippleTime > 125) {
          spawnRipple(e.clientX, e.clientY, 0.72, false);
          pointer.lastRippleX = e.clientX;
          pointer.lastRippleY = e.clientY;
          pointer.lastRippleTime = now;
        }
      },
      { passive: true }
    );

    window.addEventListener("mouseleave", () => {
      pointer.active = false;
      if (cursorGlow) cursorGlow.classList.remove("is-active");
    });

    window.addEventListener(
      "pointerdown",
      (e) => {
        spawnRipple(e.clientX, e.clientY, 1.35, false);
        setTimeout(() => spawnRipple(e.clientX, e.clientY, 0.9, true), 110);
      },
      { passive: true }
    );

    // Gentle idle pond ripple every few seconds
    setInterval(() => {
      if (document.hidden) return;
      const rx = width * (0.2 + Math.random() * 0.6);
      const ry = height * (0.2 + Math.random() * 0.6);
      spawnRipple(rx, ry, 0.65, false);
    }, 4200);

    window.addEventListener("resize", buildGrid, { passive: true });
    buildGrid();

    function renderAmbient() {
      ctx.clearRect(0, 0, width, height);

      if (pointer.active) {
        pointer.x += (pointer.targetX - pointer.x) * 0.16;
        pointer.y += (pointer.targetY - pointer.y) * 0.16;
      }

      // Advance & draw pond ripple rings
      for (let i = ripples.length - 1; i >= 0; i--) {
        const rp = ripples[i];
        rp.r += rp.speed;
        const progress = rp.r / rp.maxR;
        if (progress >= 1) {
          ripples.splice(i, 1);
          continue;
        }
        const fade = (1 - progress) * (1 - progress);
        ctx.beginPath();
        ctx.arc(rp.x, rp.y, rp.r, 0, Math.PI * 2);
        ctx.strokeStyle = `rgba(212, 180, 124, ${(rp.alpha * 1.15 * fade).toFixed(3)})`;
        ctx.lineWidth = 1.8 - progress * 0.7;
        ctx.stroke();

        // Inner ivory-beige crest ring for pond depth on midnight navy
        if (rp.r > 18) {
          ctx.beginPath();
          ctx.arc(rp.x, rp.y, rp.r - 13, 0, Math.PI * 2);
          ctx.strokeStyle = `rgba(250, 247, 240, ${(rp.alpha * 0.55 * fade).toFixed(3)})`;
          ctx.lineWidth = 1.1;
          ctx.stroke();
        }
      }

      // Update grid vertices (hover elevation + pond ripple wave)
      for (let i = 0; i < nodes.length; i++) {
        const n = nodes[i];
        let targetLift = 0;
        let targetShiftX = 0;
        let glow = 0;

        if (pointer.active) {
          const dx = n.bx - pointer.x;
          const dy = n.by - pointer.y;
          const dist = Math.hypot(dx, dy);
          if (dist < hoverRadius) {
            const factor = Math.pow(1 - dist / hoverRadius, 1.8);
            targetLift += factor * maxLift;
            targetShiftX += (dx / Math.max(1, dist)) * factor * 4.5;
            glow = Math.max(glow, factor);
          }
        }

        for (let j = 0; j < ripples.length; j++) {
          const rp = ripples[j];
          const dx = n.bx - rp.x;
          const dy = n.by - rp.y;
          const dist = Math.hypot(dx, dy);
          const band = 34;
          const delta = Math.abs(dist - rp.r);
          if (delta < band) {
            const wave = Math.cos((delta / band) * (Math.PI / 2));
            const fade = 1 - rp.r / rp.maxR;
            const amp = wave * fade * 9 * rp.strength;
            targetLift += amp;
            glow = Math.max(glow, wave * fade * 0.85);
          }
        }

        n.lift += (targetLift - n.lift) * 0.18;
        n.glow += (glow - n.glow) * 0.18;
        n.x = n.bx + targetShiftX * 0.65;
        n.y = n.by - n.lift;
      }

      // Draw deformed lattice lines
      ctx.lineWidth = 1.15;
      for (let r = 0; r < rows; r++) {
        for (let c = 0; c < cols; c++) {
          const idx = r * cols + c;
          const n = nodes[idx];

          if (c + 1 < cols) {
            const right = nodes[idx + 1];
            const g = Math.max(n.glow, right.glow);
            ctx.strokeStyle =
              g > 0.04
                ? `rgba(212, 180, 124, ${(0.12 + g * 0.36).toFixed(3)})`
                : "rgba(243, 237, 224, 0.085)";
            ctx.beginPath();
            ctx.moveTo(n.x, n.y);
            ctx.lineTo(right.x, right.y);
            ctx.stroke();
          }

          if (r + 1 < rows) {
            const down = nodes[idx + cols];
            const g = Math.max(n.glow, down.glow);
            ctx.strokeStyle =
              g > 0.04
                ? `rgba(212, 180, 124, ${(0.12 + g * 0.36).toFixed(3)})`
                : "rgba(243, 237, 224, 0.085)";
            ctx.beginPath();
            ctx.moveTo(n.x, n.y);
            ctx.lineTo(down.x, down.y);
            ctx.stroke();
          }
        }
      }

      // Draw elevated lattice intersection dots
      for (let i = 0; i < nodes.length; i++) {
        const n = nodes[i];
        const radius = 1.6 + n.glow * 2.1;
        ctx.beginPath();
        ctx.arc(n.x, n.y, radius, 0, Math.PI * 2);
        ctx.fillStyle =
          n.glow > 0.06
            ? `rgba(232, 210, 166, ${(0.35 + n.glow * 0.6).toFixed(3)})`
            : "rgba(243, 237, 224, 0.18)";
        ctx.fill();
      }

      requestAnimationFrame(renderAmbient);
    }

    requestAnimationFrame(renderAmbient);
  }

  // 1. Sticky Navbar Elevation
  const navbar = document.getElementById("navbar");
  if (navbar) {
    window.addEventListener(
      "scroll",
      () => {
        navbar.classList.toggle("scrolled", window.scrollY > 12);
      },
      { passive: true }
    );
  }

  // 2. Scroll Reveal Observer
  const revealEls = document.querySelectorAll("[data-reveal]");
  if ("IntersectionObserver" in window && revealEls.length) {
    const io = new IntersectionObserver(
      (entries) => {
        entries.forEach((entry) => {
          if (entry.isIntersecting) {
            const delay = Number(entry.target.dataset.delay || 0);
            setTimeout(() => entry.target.classList.add("is-visible"), delay);
            io.unobserve(entry.target);
          }
        });
      },
      { threshold: 0.1, rootMargin: "0px 0px -30px 0px" }
    );
    revealEls.forEach((el) => io.observe(el));
  } else {
    revealEls.forEach((el) => el.classList.add("is-visible"));
  }

  // 3. Animated Counters & Radial Readiness Gauge
  document.querySelectorAll("[data-count]").forEach((el) => {
    const target = Number(el.dataset.count || 0);
    const suffix = el.dataset.suffix || "";
    const duration = 1100;
    const start = performance.now();
    function tick(now) {
      const t = Math.min(1, (now - start) / duration);
      const eased = 1 - Math.pow(1 - t, 3);
      el.textContent = Math.round(target * eased) + suffix;
      if (t < 1) requestAnimationFrame(tick);
    }
    requestAnimationFrame(tick);
  });

  document.querySelectorAll("[data-gauge-target]").forEach((ring) => {
    const pct = Math.max(0, Math.min(100, Number(ring.dataset.gaugeTarget || 0)));
    const r = Number(ring.getAttribute("r") || 64);
    const circ = 2 * Math.PI * r;
    ring.style.strokeDasharray = `${circ}`;
    ring.style.strokeDashoffset = `${circ}`;
    requestAnimationFrame(() => {
      setTimeout(() => {
        ring.style.strokeDashoffset = `${circ * (1 - pct / 100)}`;
      }, 120);
    });
  });

  // 4. Toast Notification Helper
  window.showToast = function (msg) {
    let container = document.querySelector(".toast-container");
    if (!container) {
      container = document.createElement("div");
      container.className = "toast-container";
      document.body.appendChild(container);
    }
    const toast = document.createElement("div");
    toast.className = "toast";
    toast.textContent = msg;
    container.appendChild(toast);
    setTimeout(() => {
      toast.style.opacity = "0";
      toast.style.transform = "translateY(8px)";
      toast.style.transition = "all 0.25s ease";
      setTimeout(() => toast.remove(), 260);
    }, 2800);
  };

  // 5. Scroll-Driven Smooth Sine-Curve Journey Roadmap Engine
  const journey = document.getElementById("journeyContainer");
  if (journey) {
    const svg = document.getElementById("journeySvg");
    const curveBg = document.getElementById("journeyCurveBg");
    const curveFill = document.getElementById("journeyCurveFill");
    const wayfinder = document.getElementById("journeyWayfinder");
    const steps = Array.from(journey.querySelectorAll(".journey-step"));
    let totalLength = 0;
    let nodeTargets = [];
    let targetRatio = 0;
    let currentRatio = 0;
    let animRunning = false;

    function buildSineSegment(ax, ay, bx, by, samples = 24) {
      const pts = [];
      for (let s = 1; s <= samples; s++) {
        const t = s / samples;
        const ease = 0.5 - 0.5 * Math.cos(Math.PI * t); // pure sinusoidal wave
        pts.push({
          x: ax + (bx - ax) * ease,
          y: ay + (by - ay) * t,
        });
      }
      return pts;
    }

    function buildJourneyCurve() {
      if (!svg || !curveBg || !curveFill || !steps.length) return;
      const cRect = journey.getBoundingClientRect();
      const w = Math.max(1, cRect.width);
      const h = Math.max(1, cRect.height);
      svg.setAttribute("viewBox", `0 0 ${w} ${h}`);

      nodeTargets = steps.map((step) => {
        const node = step.querySelector(".journey-node");
        const nRect = (node || step).getBoundingClientRect();
        return {
          step,
          x: nRect.left - cRect.left + nRect.width / 2,
          y: nRect.top - cRect.top + nRect.height / 2,
        };
      });

      const first = nodeTargets[0];
      const last = nodeTargets[nodeTargets.length - 1];
      const centerLineX = w >= 880 ? w / 2 : (first.x + (nodeTargets[1]?.x ?? first.x)) / 2;
      const startY = Math.max(8, first.y - 52);
      const endY = Math.min(h - 8, last.y + 52);

      const allPts = [{ x: centerLineX, y: startY }];
      allPts.push(...buildSineSegment(centerLineX, startY, first.x, first.y, 16));
      for (let i = 0; i < nodeTargets.length - 1; i++) {
        const a = nodeTargets[i];
        const b = nodeTargets[i + 1];
        allPts.push(...buildSineSegment(a.x, a.y, b.x, b.y, 28));
      }
      allPts.push(...buildSineSegment(last.x, last.y, centerLineX, endY, 16));

      // Quadratic midpoint smoothing across sampled sine points
      let d = `M ${allPts[0].x.toFixed(1)} ${allPts[0].y.toFixed(1)} `;
      for (let i = 1; i < allPts.length - 1; i++) {
        const xc = ((allPts[i].x + allPts[i + 1].x) / 2).toFixed(1);
        const yc = ((allPts[i].y + allPts[i + 1].y) / 2).toFixed(1);
        d += `Q ${allPts[i].x.toFixed(1)} ${allPts[i].y.toFixed(1)}, ${xc} ${yc} `;
      }
      const tail = allPts[allPts.length - 1];
      d += `L ${tail.x.toFixed(1)} ${tail.y.toFixed(1)}`;

      curveBg.setAttribute("d", d);
      curveFill.setAttribute("d", d);
      totalLength = curveFill.getTotalLength();
      curveFill.style.strokeDasharray = `${totalLength}`;
      computeTarget();
      renderProgress(true);
    }

    function computeTarget() {
      const rect = journey.getBoundingClientRect();
      const vh = window.innerHeight;
      const triggerY = vh * 0.62;
      const total = Math.max(1, rect.height - 24);
      targetRatio = Math.max(0, Math.min(1, (triggerY - rect.top) / total));

      steps.forEach((step) => {
        const sRect = step.getBoundingClientRect();
        if (sRect.top <= vh * 0.78) {
          step.classList.add("is-reached");
        }
      });
    }

    function renderProgress(immediate = false) {
      if (!totalLength || !curveFill) {
        animRunning = false;
        return;
      }
      if (immediate) {
        currentRatio = targetRatio;
      } else {
        currentRatio += (targetRatio - currentRatio) * 0.16;
      }

      const drawnLen = totalLength * currentRatio;
      curveFill.style.strokeDashoffset = `${Math.max(0, totalLength - drawnLen)}`;

      if (wayfinder) {
        const pt = curveFill.getPointAtLength(drawnLen);
        wayfinder.style.left = `${pt.x.toFixed(1)}px`;
        wayfinder.style.top = `${pt.y.toFixed(1)}px`;
      }

      if (!immediate && Math.abs(targetRatio - currentRatio) > 0.0015) {
        requestAnimationFrame(() => renderProgress(false));
      } else {
        animRunning = false;
      }
    }

    function onScrollJourney() {
      computeTarget();
      if (!animRunning) {
        animRunning = true;
        requestAnimationFrame(() => renderProgress(false));
      }
    }

    window.addEventListener("scroll", onScrollJourney, { passive: true });
    window.addEventListener("resize", buildJourneyCurve, { passive: true });
    if ("ResizeObserver" in window) {
      new ResizeObserver(buildJourneyCurve).observe(journey);
    }
    buildJourneyCurve();
  }

  // 6. Interactive Roadmap Task Persistence
  const taskBoxes = document.querySelectorAll(".task-check[data-task-id]");
  if (taskBoxes.length) {
    const token = document.getElementById("reportRoot")?.dataset.token;
    const bar = document.getElementById("roadmapProgressFill");
    const label = document.getElementById("roadmapProgressLabel");

    taskBoxes.forEach((box) => {
      box.addEventListener("change", async () => {
        const item = box.closest(".task-item");
        if (item) item.classList.toggle("is-done", box.checked);

        if (!token) return;
        try {
          const res = await fetch(`/report/${token}/progress`, {
            method: "POST",
            headers: { "Content-Type": "application/json" },
            body: JSON.stringify({ task_id: box.dataset.taskId, done: box.checked }),
          });
          if (res.ok) {
            const data = await res.json();
            if (bar) bar.style.width = `${data.pct}%`;
            if (label) label.textContent = `${data.completed} / ${data.total} tasks (${data.pct}%)`;
          }
        } catch (err) {
          console.error(err);
        }
      });
    });
  }

  // 7. Copy Share Link & Toggle Share
  const copyBtn = document.getElementById("copyShareBtn");
  if (copyBtn) {
    copyBtn.addEventListener("click", async () => {
      const url = copyBtn.dataset.link || window.location.href;
      try {
        await navigator.clipboard.writeText(url);
        window.showToast("Shareable report link copied to clipboard");
      } catch {
        window.showToast("Copy link: " + url);
      }
    });
  }

  // 8. PDF Download Helper
  const pdfBtn = document.getElementById("downloadPdfBtn");
  if (pdfBtn) {
    pdfBtn.addEventListener("click", () => {
      document.querySelectorAll(".journey-step").forEach((s) => s.classList.add("is-reached"));
      document.querySelectorAll("[data-reveal]").forEach((s) => s.classList.add("is-visible"));
      window.print();
    });
  }
})();
