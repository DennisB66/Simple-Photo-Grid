// The row of all albums on top of an album's page: arrows to scroll it left / right,
// each only shown while there is more to see on its side. The current album is
// scrolled into view on load.
(() => {
  const strip = document.querySelector(".album-strip");
  if (!strip) return;
  const row = strip.querySelector("ul");
  const prev = strip.querySelector(".strip-prev");
  const next = strip.querySelector(".strip-next");

  const update = () => {
    const max = row.scrollWidth - row.clientWidth;
    prev.hidden = row.scrollLeft <= 1;
    next.hidden = row.scrollLeft >= max - 1;
  };
  const page = dir => row.scrollBy({ left: dir * row.clientWidth * 0.8 });

  prev.addEventListener("click", () => page(-1));
  next.addEventListener("click", () => page(1));
  row.addEventListener("scroll", update, { passive: true });
  window.addEventListener("resize", update);

  const current = row.querySelector("li.current");
  if (current) {  // center it without the smooth animation
    row.style.scrollBehavior = "auto";
    row.scrollLeft = current.offsetLeft - row.offsetLeft - (row.clientWidth - current.offsetWidth) / 2;
    row.style.scrollBehavior = "";
  }
  update();
})();
