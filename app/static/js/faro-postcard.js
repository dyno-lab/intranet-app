(() => {
  "use strict";

  const dialog = document.getElementById("faro-postcard");
  if (!dialog || typeof dialog.showModal !== "function") return;

  const el = name => dialog.querySelector(".pn-" + name);
  const stage = el("stage");
  const book = el("book");
  const leaf = el("leaf");
  const front = el("front");
  const back = el("back");
  const inner = el("inner");
  const text = el("text");
  const shade = el("shade");
  const finish = el("end");
  const replay = el("replay");
  const mobile = el("mobile");
  const zoom = el("zoom");
  const big = el("big");
  const backToCard = big.querySelector("button");
  const scan = el("scan");
  const manuscript = scan.querySelector("img");
  const compact = matchMedia("(max-width: 670px), (max-height: 470px)");
  const reduced = matchMedia("(prefers-reduced-motion: reduce)");
  const coverSeconds = 2.1;
  const turnSeconds = 1.85;
  const endTime = 0.84 + coverSeconds + turnSeconds;
  const clamp = x => Math.max(0, Math.min(1, x));
  const ease = x => clamp(x) ** 2 * (3 - 2 * clamp(x));
  let frame, started, timer;
  let elapsed = 0;

  const lights = [
    [5,18,23], [6,25,9], [11,52,16], [7,79,23], [3,74,9], [16,7,16],
    [22,93,12], [30,4,6], [74,8,14], [91,17,21], [95,24,7], [90,58,10],
    [95,68,26], [92,80,12], [81,93,20], [73,97,5], [2,45,7], [25,60,16],
    [80,39,16], [68,84,10], [18,34,7], [94,38,14], [84,68,10], [12,90,8],
  ];
  lights.forEach(([x, y, d], i) => {
    const light = document.createElement("i");
    Object.assign(light.style, {
      left: x + "%", top: y + "%", width: d + "px", height: d + "px",
      animationDuration: (2.4 + i % 4 * 0.7) + "s", animationDelay: -i * 0.82 + "s",
    });
    el("glow").append(light);
  });

  function paint(t) {
    const rise = 1 - (1 - clamp(t / 0.87)) ** 3;
    const turn = ease((t - 0.84 - coverSeconds) / turnSeconds);
    const lift = Math.sin(turn * Math.PI);
    // En una pantalla pequeña mantenemos centrada la página de lectura.
    const shift = compact.matches ? -0.5 : -0.5 + 0.5 * ease((turn - 0.30) / 0.68);
    const yaw = compact.matches ? 0 : -0.9 * turn;
    const depth = -book.offsetWidth * (0.74 * lift * lift + 1.18 * (1 - rise));
    book.style.transform = `translate3d(${shift * 100}%, ${(1 - rise) * 49}%, ${depth}px)
      rotateX(${(1 - rise) * 26 + lift * 2}deg) rotateY(${yaw}deg)
      rotateZ(${-7 * (1 - rise) - 1.2 * (1 - turn)}deg)`;
    leaf.style.transform = `translateZ(1px) rotateY(${-179.65 * turn}deg)`;
    leaf.style.visibility = compact.matches && turn > 0.545 ? "hidden" : "visible";
    stage.style.opacity = clamp(t / 0.45);
    front.style.setProperty("--shine", (116 - 150 * ease((t - 0.7) / 1.95)) + "%");
    front.style.setProperty("--spark", Math.sin(Math.PI * clamp((t - 1.06) / 1.35)) ** 3 * 0.92);
    shade.style.opacity = (1 - ease(turn / 0.8)) * 0.67;
    shade.style.transform = `scaleX(${0.08 + 0.92 * (1 - turn)})`;
  }

  function layout() {
    if (!dialog.open) return;
    const open = dialog.dataset.state === "open";
    inner.inert = compact.matches || !open;
    if (open) el("finish").textContent = compact.matches ? "Continuar" : "Continuar a Faro";

    text.style.removeProperty("--size");
    let size = parseFloat(getComputedStyle(text.querySelector("p")).fontSize);
    while (size > 13 && text.scrollHeight > text.clientHeight + 1) {
      size = Math.max(13, size - 0.25);
      text.style.setProperty("--size", size + "px");
    }
    text.tabIndex = text.scrollHeight > text.clientHeight + 1 ? 0 : -1;
    paint(elapsed);
  }

  function draw(now) {
    if (!dialog.open) return;
    elapsed = (now - started) / 1000;
    if (reduced.matches) elapsed = elapsed < coverSeconds ? 0.9 : endTime;
    paint(elapsed);
    if (elapsed < endTime) {
      frame = requestAnimationFrame(draw);
      return;
    }
    dialog.dataset.state = "open";
    replay.hidden = mobile.hidden = false;
    back.inert = false;
    front.setAttribute("aria-hidden", "true");
    layout();
  }

  function play() {
    if (!dialog.open) return;
    clearTimeout(timer);
    cancelAnimationFrame(frame);
    dialog.dataset.state = "turning";
    finish.focus({ preventScroll: true });
    el("finish").textContent = "Omitir";
    replay.hidden = mobile.hidden = true;
    back.inert = true;
    front.removeAttribute("aria-hidden");
    text.scrollTop = 0;
    elapsed = 0;
    layout();
    started = performance.now();
    draw(started);
  }

  function enlarge() {
    if (dialog.dataset.state !== "open") return;
    big.insertBefore(manuscript, backToCard);
    big.hidden = false;
    stage.inert = el("actions").inert = true;
    backToCard.focus({ preventScroll: true });
  }

  function shrink() {
    scan.append(manuscript);
    big.hidden = true;
    stage.inert = el("actions").inert = false;
    (compact.matches ? mobile : zoom).focus({ preventScroll: true });
  }

  const close = () => dialog.close();
  finish.addEventListener("click", close);
  replay.addEventListener("click", play);
  zoom.addEventListener("click", enlarge);
  mobile.addEventListener("click", enlarge);
  backToCard.addEventListener("click", shrink);
  dialog.addEventListener("cancel", event => {
    if (!big.hidden) {
      event.preventDefault();
      shrink();
    }
  });
  dialog.addEventListener("close", () => {
    cancelAnimationFrame(frame);
    clearTimeout(timer);
    window.removeEventListener("resize", layout);
    window.removeEventListener("pagehide", close);
  }, { once: true });

  // El diálogo se abre de inmediato para coordinarse con los avisos de Faro.
  // Si una de las imágenes falla, la entrada al programa debe continuar.
  dialog.showModal();
  window.addEventListener("resize", layout);
  window.addEventListener("pagehide", close);
  timer = setTimeout(close, 8000);
  const images = [front.querySelector("img"), manuscript];
  function ready() {
    if (!dialog.open || dialog.dataset.state !== "loading") return;
    if (!images.every(image => image.complete)) return;
    if (images.every(image => image.naturalWidth > 0)) play();
    else close();
  }
  for (const image of images) {
    if (!image.complete) {
      image.addEventListener("load", ready, { once: true });
      image.addEventListener("error", close, { once: true });
    }
  }
  ready();
})();
