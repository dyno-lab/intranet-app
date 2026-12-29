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
  const coverMs = 2200;
  const turnMs = 1800;
  const animations = [];
  let timer;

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
  }

  function stopMotion() {
    clearTimeout(timer);
    for (const animation of animations) animation.cancel();
    animations.length = 0;
  }

  function reveal() {
    if (!dialog.open || dialog.dataset.state !== "turning") return;
    dialog.dataset.state = "open";
    stopMotion();
    replay.hidden = mobile.hidden = false;
    back.inert = false;
    front.setAttribute("aria-hidden", "true");
    layout();
  }

  function animate(node, keyframes, options) {
    const animation = node.animate(keyframes, { fill: "both", ...options });
    animations.push(animation);
    return animation;
  }

  function play() {
    if (!dialog.open) return;
    stopMotion();
    dialog.dataset.state = "turning";
    finish.focus({ preventScroll: true });
    el("finish").textContent = "Omitir";
    replay.hidden = mobile.hidden = true;
    back.inert = true;
    front.removeAttribute("aria-hidden");
    text.scrollTop = 0;
    layout();
    if (reduced.matches || typeof book.animate !== "function") {
      timer = setTimeout(reveal, coverMs);
      return;
    }

    // El navegador interpola las capas. No medimos ni pintamos la página en cada cuadro.
    const width = book.offsetWidth;
    const duration = coverMs + turnMs;
    const half = compact.matches ? -50 : -38;
    const end = compact.matches ? -50 : 0;
    const pose = (x, y, z, pitch, roll, yaw = 0) =>
      `translate3d(${x}%, ${y}%, ${z * width}px) rotateX(${pitch}deg) rotateY(${yaw}deg) rotateZ(${roll}deg)`;
    // También termina si el navegador interrumpe la animación o no envía finish.
    timer = setTimeout(reveal, duration + 250);
    animate(stage, [{ opacity: 0 }, { opacity: 1 }], { duration: 380 });
    animate(book, [
      { transform: pose(-50, 42, -1.1, 22, -7), easing: "cubic-bezier(.18,.76,.24,1)" },
      { transform: pose(-50, 0, -.07, 0, -1.4), offset: 720 / duration },
      { transform: pose(-50, 0, 0, 0, -.8), offset: coverMs / duration, easing: "ease-in-out" },
      { transform: pose(half, 0, -.65, 2, -.4), offset: (coverMs + turnMs * .5) / duration, easing: "ease-in-out" },
      { transform: pose(end, 0, 0, 0, 0, compact.matches ? 0 : -.9) },
    ], { duration });
    animate(el("twinkle"), [{ opacity: 0 }, { opacity: .92 }, { opacity: 0 }],
      { delay: 730, duration: 1220, easing: "ease-in-out" });
    animate(shade, [
      { opacity: .67, transform: "scaleX(1)" },
      { opacity: 0, transform: "scaleX(.08)" },
    ], { delay: coverMs, duration: turnMs * .8, easing: "ease-in-out" });
    const opening = animate(leaf, [
      { transform: "translateZ(1px) rotateY(0deg)" },
      { transform: "translateZ(1px) rotateY(-179.65deg)" },
    ], { delay: coverMs, duration: turnMs, easing: "ease-in-out" });
    opening.onfinish = reveal;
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
    stopMotion();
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
  Promise.all(images.map(image => image.decode())).then(play, close);
})();
