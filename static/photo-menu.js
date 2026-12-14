// Admin, on the Photos page and an album's page: right-click a photo for its menu — make
// it the album's cover (album page only), tick / untick its keywords (or type a new one)
// and save, or delete it (after asking; its file goes too). Shift/Ctrl + right-click keeps the browser's own
// menu, as elsewhere. Esc, a click outside or scrolling closes it.
(() => {
  const menu = document.getElementById("photo-menu");
  if (!menu) return;
  const coverForm = menu.querySelector(".pm-cover");
  const coverButton = coverForm.querySelector("button");
  const kwForm = menu.querySelector(".pm-keywords");
  const deleteForm = menu.querySelector(".pm-delete");
  const list = kwForm.querySelector(".pm-list");
  const newKeyword = kwForm.querySelector('input[type="text"]');

  const split = text => (text || "").split(",").map(k => k.trim()).filter(Boolean);
  const close = () => { menu.hidden = true; list.querySelectorAll(".pm-extra").forEach(l => l.remove()); };

  function open(li, x, y) {
    close();
    coverForm.action = kwForm.action = deleteForm.action = li.dataset.postUrl;
    // the album's cover: only on an album's page (its photos carry data-album-id)
    const isCover = li.dataset.cover === "1";
    coverForm.hidden = !li.dataset.albumId;
    coverForm.elements.album_id.value = li.dataset.albumId || "";
    coverButton.disabled = isCover;
    coverButton.textContent = isCover ? "✓ This is the album cover" : "Set as album cover";

    // Tick the photo's keywords; any it has that the list lacks get a box too, so
    // saving never drops one by accident.
    const have = split(li.dataset.keywords);
    const lower = have.map(k => k.toLowerCase());
    const boxes = [...list.querySelectorAll('input[type="checkbox"]')];
    boxes.forEach(b => b.checked = lower.includes(b.value.toLowerCase()));
    have.filter(k => !boxes.some(b => b.value.toLowerCase() === k.toLowerCase())).forEach(k => {
      const label = document.createElement("label");
      label.className = "pm-extra";
      const box = Object.assign(document.createElement("input"),
                                {type: "checkbox", name: "keywords", value: k, checked: true});
      label.append(box, " " + k);
      list.append(label);
    });
    newKeyword.value = "";

    menu.hidden = false;  // shown first, so it can be measured and kept inside the window
    const r = menu.getBoundingClientRect();
    menu.style.left = Math.max(4, Math.min(x, innerWidth - r.width - 4)) + "px";
    menu.style.top = Math.max(4, Math.min(y, innerHeight - r.height - 4)) + "px";
  }

  document.querySelectorAll(".grid li[data-post-url]").forEach(li => {
    li.addEventListener("contextmenu", e => {
      if (e.shiftKey || e.ctrlKey || e.metaKey) return;
      e.preventDefault();
      open(li, e.clientX, e.clientY);
    });
  });
  document.addEventListener("pointerdown", e => { if (!menu.hidden && !menu.contains(e.target)) close(); });
  document.addEventListener("keydown", e => { if (e.key === "Escape") close(); });
  // any scrolling (the photo list scrolls in a box of its own) closes it, but not the menu's own list
  document.addEventListener("scroll", e => { if (!menu.contains(e.target)) close(); },
                            {capture: true, passive: true});
  addEventListener("resize", close);
})();
