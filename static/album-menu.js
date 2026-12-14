// Admin: right-click an album's thumbnail (the albums list, the row on an album's page)
// for a menu with "Manage album". Shift/Ctrl + right-click keeps the browser's own menu.
// Esc, a click outside or scrolling closes it.
(() => {
  const links = document.querySelectorAll("a[data-manage-url]");
  if (!links.length) return;
  const menu = document.createElement("div");
  menu.className = "album-menu";
  menu.hidden = true;
  const manage = Object.assign(document.createElement("a"), {className: "pm-item", textContent: "Manage album"});
  menu.append(manage);
  document.body.append(menu);
  const close = () => { menu.hidden = true; };

  links.forEach(a => a.addEventListener("contextmenu", e => {
    if (e.shiftKey || e.ctrlKey || e.metaKey) return;
    e.preventDefault();
    document.getElementById("photo-menu")?.setAttribute("hidden", "");  // one menu at a time
    manage.href = a.dataset.manageUrl;
    menu.hidden = false;  // shown first, so it can be measured and kept inside the window
    const r = menu.getBoundingClientRect();
    menu.style.left = Math.max(4, Math.min(e.clientX, innerWidth - r.width - 4)) + "px";
    menu.style.top = Math.max(4, Math.min(e.clientY, innerHeight - r.height - 4)) + "px";
  }));
  document.addEventListener("pointerdown", e => { if (!menu.hidden && !menu.contains(e.target)) close(); });
  document.addEventListener("keydown", e => { if (e.key === "Escape") close(); });
  document.addEventListener("scroll", close, {capture: true, passive: true});
  addEventListener("resize", close);
})();
