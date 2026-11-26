// Click a grid photo to view it full size; arrows / Esc to navigate.
(() => {
  const box = document.getElementById("lightbox");
  if (!box) return;
  const links = [...document.querySelectorAll(".grid a")];
  const img = box.querySelector("img");
  const title = box.querySelector("figcaption strong");
  const caption = box.querySelector("figcaption span");
  const pageUrl = location.pathname + location.search;
  let i = -1;

  function show(n) {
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
  img.addEventListener("click", close); // clicking the photo returns to the grid
  document.addEventListener("keydown", e => {
    if (box.hidden) return;
    if (e.key === "Escape") close();
    if (e.key === "ArrowLeft") show(i - 1);
    if (e.key === "ArrowRight") show(i + 1);
  });
})();
