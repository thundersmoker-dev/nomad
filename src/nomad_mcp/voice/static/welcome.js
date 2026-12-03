(() => {
  const body = document.body;
  const welcome = document.querySelector(".welcome");
  const terrain = document.querySelector("#terrain");
  const curtain = document.querySelector("#dot-curtain");
  const button = document.querySelector("#meet-priya");
  const motion = matchMedia("(prefers-reduced-motion: reduce)");
  body.classList.add("welcoming");
  if (matchMedia("(min-width: 850px) and (min-height: 510px)").matches && !motion.matches) {
    const probe = document.createElement("canvas").getContext("webgl2");
    if (probe) {
      probe.getExtension("WEBGL_lose_context")?.loseContext();
      const script = document.createElement("script");
      script.src = "globe.js";
      document.head.appendChild(script);
    }
  }
  function size(canvas) {
    const scale = Math.min(devicePixelRatio, 1.5);
    canvas.width = Math.round(canvas.clientWidth * scale);
    canvas.height = Math.round(canvas.clientHeight * scale);
    const ctx = canvas.getContext("2d");
    ctx?.setTransform(scale, 0, 0, scale, 0, 0);
    return ctx;
  }
  let pen = size(terrain);
  let frame;
  function draw(time) {
    if (!pen) return;
    const w = terrain.clientWidth, h = terrain.clientHeight;
    pen.clearRect(0, 0, w, h);
    function point(i, j) {
      const u = i / 40, v = j / 22;
      const wave = Math.sin(u * 9 + v * 4 + time / 4500) * Math.cos(v * 5 - u * 3);
      return [(u - .5) * w * (1 + v) + w * .7, h * (.55 + v * v * .68 + wave * .12 - u * .15)];
    }
    pen.strokeStyle = "rgba(193,175,255,.29)";
    pen.beginPath();
    for (let j = 0; j <= 22; j++) {
      for (let i = 0; i <= 40; i++) {
        const [x,y] = point(i,j);
        if (i) pen.lineTo(x,y); else pen.moveTo(x,y);
        if (j) { pen.lineTo(...point(i,j-1)); pen.moveTo(x,y); }
      }
    }
    pen.stroke();
    if (!motion.matches) frame = requestAnimationFrame(draw);
  }
  function resize() { cancelAnimationFrame(frame); pen = size(terrain); draw(0); }
  window.addEventListener("resize", resize);
  draw(0);
  button.addEventListener("click", () => {
    cancelAnimationFrame(frame);
    window.removeEventListener("resize", resize);
    function enter() {
      welcome.hidden = true;
      body.classList.remove("welcoming");
      body.classList.add("entering");
      document.querySelector("#priya-title").setAttribute("tabindex","-1");
      document.querySelector("#priya-title").focus({preventScroll:true});
    }
    if (motion.matches) return enter();
    curtain.hidden = false;
    const ctx = size(curtain);
    if (!ctx) { curtain.hidden = true; return enter(); }
    const w = curtain.clientWidth, h = curtain.clientHeight;
    const box = button.getBoundingClientRect();
    const cx = box.left + box.width/2, cy = box.top + box.height/2;
    const reach = Math.hypot(Math.max(cx,w-cx),Math.max(cy,h-cy));
    const step = Math.max(14, Math.ceil(w/96));
    let swapped = false;
    const start = performance.now();
    function wipe(now) {
      const p = Math.min(1,(now-start)/1450);
      if (p >= .5 && !swapped) { enter(); swapped = true; }
      ctx.clearRect(0,0,w,h);
      ctx.fillStyle = "#312848";
      ctx.beginPath();
      for (let y=0; y<h+step; y+=step) for (let x=0; x<w+step; x+=step) {
        const delay = Math.hypot(x-cx,y-cy)/reach * .58;
        const phase = p < .5 ? p*2 : (p-.5)*2;
        const t = Math.min(1,Math.max(0,(phase-delay)/.42));
        const r = step * .74 * (p < .5 ? t : 1-t);
        if (r>0) { ctx.moveTo(x+r,y); ctx.arc(x,y,r,0,2*Math.PI); }
      }
      ctx.fill();
      if (p<1) requestAnimationFrame(wipe); else curtain.hidden = true;
    }
    requestAnimationFrame(wipe);
  }, {once:true});
  if (new URLSearchParams(location.search).get("demo") === "1") button.click();
})();
