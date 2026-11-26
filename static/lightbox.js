// Displayed photos: left-click zooms in on that spot (move the mouse to look around, click again
// to zoom out), right-click closes. In the grid's lightbox: arrows to browse, Esc to close.
// Hold Shift or Ctrl while right-clicking for the browser's own menu (e.g. to save the photo).

const ownMenu = e => e.shiftKey || e.ctrlKey || e.metaKey;

// Zoom an <img> in place, to the photo's real resolution (at least 2x, at most 6x). The spot
// under the pointer stays under it, so moving the pointer across the photo looks around.
// Returns a function that zooms back out.
function makeZoomable(img, frame) {
  const clamp = v => Math.min(Math.max(v, 0), 1);
  let zoom = 1, base = null;  // base: the unzoomed photo's box, in page coordinates
  function aim(e) {  // keep the photo's spot under the pointer in place
    const x = clamp((e.pageX - base.left) / base.width), y = clamp((e.pageY - base.top) / base.height);
    img.style.transformOrigin = `${x * base.width}px ${y * base.height}px`;
  }
  function set(on, e) {
    if (on) {
      const r = img.getBoundingClientRect();  // measured before zooming, so not mid-animation
      base = {left: r.left + scrollX, top: r.top + scrollY, width: r.width, height: r.height};
      aim(e);
      zoom = Math.min(Math.max(img.naturalWidth / (img.offsetWidth || 1), 2), 6);
      img.style.transform = `scale(${zoom})`;
    } else {
      zoom = 1;
      img.style.transform = "";
    }
    frame.classList.toggle("zoomed", on);
  }
  img.addEventListener("click", e => {
    if (ownMenu(e)) return;  // Ctrl/Shift-click keeps the browser's behaviour
    e.preventDefault();
    e.stopPropagation();
    set(zoom === 1, e);
  });
  frame.addEventListener("pointermove", e => { if (zoom !== 1) aim(e); });
  return () => set(false);
}

// Lightbox on the grid pages
(() => {
  const box = document.getElementById("lightbox");
  if (!box) return;
  const links = [...document.querySelectorAll(".grid a")];
  const img = box.querySelector("img");
  const title = box.querySelector("figcaption strong");
  const caption = box.querySelector("figcaption span");
  const pageUrl = location.pathname + location.search;
  const unzoom = makeZoomable(img, box);
  let i = -1;

  function show(n) {
    unzoom();
    i = (n + links.length) % links.length;
    const a = links[i];
    img.src = a.dataset.full;
    img.alt = a.dataset.title || "Photo";
    title.textContent = a.dataset.title;
    caption.textContent = a.dataset.caption;
    box.hidden = false;
    history.replaceState(null, "", a.getAttribute("href"));
  }
  function close() {
    unzoom();
    box.hidden = true;
    img.src = "";
    history.replaceState(null, "", pageUrl);
  }

  links.forEach((a, n) => a.addEventListener("click", e => {
    if (e.ctrlKey || e.metaKey || e.shiftKey) return; // allow open-in-new-tab
    e.preventDefault();
    show(n);
  }));
  box.querySelector(".lb-close").onclick = close;
  box.querySelector(".lb-prev").onclick = () => show(i - 1);
  box.querySelector(".lb-next").onclick = () => show(i + 1);
  box.addEventListener("click", e => { if (e.target === box) close(); });
  box.addEventListener("contextmenu", e => { // right mouse button closes
    if (ownMenu(e)) return;
    e.preventDefault();
    close();
  });
  document.addEventListener("keydown", e => {
    if (box.hidden) return;
    if (e.key === "Escape") close();
    if (e.key === "ArrowLeft") show(i - 1);
    if (e.key === "ArrowRight") show(i + 1);
  });
})();

// Single photo page: left-click zooms, right-click goes back to the list
(() => {
  const back = document.querySelector(".single .back-to-list");
  if (!back) return;
  makeZoomable(back.querySelector("img"), back);
  back.addEventListener("contextmenu", e => {
    if (ownMenu(e)) return;
    e.preventDefault();
    location.href = back.href;
  });
})();
