(() => {
  const scene = document.querySelector("[data-lechon-frames]");
  if (!scene) return;

  const picture = scene.querySelector("picture");
  const poster = picture.querySelector("img");
  const stillURL = poster.src;
  const animatedURL = picture.querySelector("source").srcset;
  const canvas = scene.querySelector("canvas");
  const context = canvas.getContext("2d");
  const button = scene.querySelector("button");
  const motion = window.matchMedia("(prefers-reduced-motion: reduce)");
  const sheet = new Image();
  const columns = 10;
  const frames = 150;
  const turnMs = 5000;
  let ready = false;
  let fallback = !context;
  let playing = !motion.matches;
  let elapsed = 0;
  let started = null;
  let animation = 0;
  let drawn = -1;

  function paint(time) {
    const progress = (elapsed + Math.max(0, time - started)) % turnMs;
    const frame = Math.floor(progress * frames / turnMs);
    if (frame !== drawn) {
      const { width, height } = canvas;
      const x = (frame % columns) * width;
      const y = Math.floor(frame / columns) * height;
      context.clearRect(0, 0, width, height);
      context.drawImage(sheet, x, y, width, height, 0, 0, width, height);
      drawn = frame;
    }
    animation = requestAnimationFrame(paint);
  }

  function syncPlayback() {
    cancelAnimationFrame(animation);
    if (started !== null) {
      elapsed = (elapsed + performance.now() - started) % turnMs;
      started = null;
    }
    button.textContent = playing ? "Pausar giro" : "Ver girar";
    if (fallback) {
      poster.src = playing && !document.hidden ? animatedURL : stillURL;
      picture.hidden = false;
      canvas.hidden = true;
      return;
    }
    if (!playing || document.hidden) return;
    if (!ready) {
      if (!sheet.src) sheet.src = scene.dataset.lechonFrames;
      return;
    }
    started = performance.now();
    paint(started);
    canvas.hidden = false;
    picture.hidden = true;
  }

  sheet.onload = () => {
    ready = sheet.naturalWidth === columns * canvas.width &&
      sheet.naturalHeight === (frames / columns) * canvas.height;
    fallback = !ready;
    syncPlayback();
  };
  sheet.onerror = () => {
    fallback = true;
    syncPlayback();
  };

  button.addEventListener("click", () => {
    playing = !playing;
    syncPlayback();
  });
  motion.addEventListener("change", () => {
    playing = !motion.matches;
    syncPlayback();
  });
  document.addEventListener("visibilitychange", syncPlayback);
  button.hidden = false;
  syncPlayback();
})();
