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

// Admin only: drag photos from the grid onto another album in the row to move them there,
// or onto a keyword chip to add that keyword to them (or remove it, when they all have it).
// Ctrl/Cmd-click selects several photos (Shift-click: a range); dragging a selected photo
// drags the whole selection. Esc or "Clear" empties it. A drop posts to /admin/photos
// ("move" also moves the originals into that album's folder), then the page reloads.
(() => {
  const form = document.querySelector("form.photo-drop");
  if (!form) return;
  const row = document.querySelector(".album-strip ul");
  const albums = [...row.querySelectorAll("li[data-album-id]:not(.current)")];
  const chips = [...document.querySelectorAll(".chip[data-keyword]")];
  const photos = [...document.querySelectorAll(".grid li[data-photo-id]")];
  const selected = new Set();
  let anchor = null;               // the last photo clicked, where a Shift-click range starts
  let dragged = [], targets = [];  // the photos being dragged, where they may go

  const hasKeyword = (li, k) => li.dataset.keywords.split(",")
    .some(x => x.trim().toLowerCase() === k.toLowerCase());
  const allHave = k => dragged.length && dragged.every(li => hasKeyword(li, k));

  // --- selecting
  const bar = document.createElement("div");
  bar.className = "select-bar";
  bar.hidden = true;
  const label = document.createElement("span");
  const clear = Object.assign(document.createElement("button"), {type: "button", textContent: "Clear"});
  bar.append(label, clear);
  document.body.append(bar);

  function show() {
    if (selected.size) document.querySelector(".flashes")?.remove();  // old news, and in the bar's spot
    photos.forEach(li => li.classList.toggle("selected", selected.has(li)));
    bar.hidden = !selected.size;
    label.textContent = `${selected.size} photo${selected.size === 1 ? "" : "s"} selected — drag one onto an album or keyword`;
  }
  function clearSelection() { selected.clear(); anchor = null; show(); }
  clear.addEventListener("click", clearSelection);
  document.addEventListener("keydown", e => { if (e.key === "Escape" && selected.size) clearSelection(); });

  photos.forEach(li => li.addEventListener("click", e => {
    if (!(e.ctrlKey || e.metaKey || e.shiftKey)) return;  // a plain click opens the photo
    e.preventDefault();  // not the browser's open-in-new-tab / window
    if (e.shiftKey && anchor) {
      const [a, b] = [photos.indexOf(anchor), photos.indexOf(li)].sort((x, y) => x - y);
      photos.slice(a, b + 1).forEach(p => selected.add(p));
    } else if (selected.has(li)) {
      selected.delete(li);
    } else {
      selected.add(li);
    }
    anchor = li;
    show();
  }));

  // --- dragging
  const badge = document.createElement("div");  // drag image: "3 photos"
  badge.className = "drag-count";
  document.body.append(badge);

  photos.forEach(li => {
    li.addEventListener("dragstart", e => {
      dragged = selected.has(li) ? photos.filter(p => selected.has(p)) : [li];
      dragged.forEach(p => p.classList.add("dragging"));
      e.dataTransfer.effectAllowed = "move";
      e.dataTransfer.setData("text/plain", dragged.map(p => p.dataset.photoId).join(","));
      if (dragged.length > 1) {
        badge.textContent = `${dragged.length} photos`;
        e.dataTransfer.setDragImage(badge, -10, -10);
      }
      targets = [...albums, ...chips];
      targets.forEach(t => t.classList.add("drop-target"));
      chips.forEach(c => c.classList.toggle("drop-remove", allHave(c.dataset.keyword)));
    });
    li.addEventListener("dragend", () => {
      dragged.forEach(p => p.classList.remove("dragging"));
      dragged = [];
      targets.forEach(t => t.classList.remove("drop-target", "drop-over", "drop-remove"));
      targets = [];
    });
  });

  function submit(fields) {
    form.querySelectorAll('input[name="photo_id"]').forEach(i => i.remove());
    dragged.forEach(p => form.append(Object.assign(document.createElement("input"),
                                                   {type: "hidden", name: "photo_id", value: p.dataset.photoId})));
    form.elements.move_to.value = fields.move_to || "";
    form.elements.keyword.value = fields.keyword || "";
    form.elements.action.value = fields.action;
    form.submit();
  }

  [...albums, ...chips].forEach(t => {
    t.addEventListener("dragover", e => {
      if (!targets.includes(t)) return;
      e.preventDefault();  // allow the drop
      e.dataTransfer.dropEffect = "move";
      t.classList.add("drop-over");
    });
    t.addEventListener("dragleave", e => {
      if (!t.contains(e.relatedTarget)) t.classList.remove("drop-over");
    });
    t.addEventListener("drop", e => {
      if (!targets.includes(t)) return;
      e.preventDefault();
      submit(t.dataset.albumId ? {action: "move", move_to: t.dataset.albumId}
                               : {action: allHave(t.dataset.keyword) ? "remove_keyword" : "add_keyword",
                                  keyword: t.dataset.keyword});
    });
  });

  // Holding dragged photos over an arrow scrolls the row, to reach albums out of view.
  [[".strip-prev", -1], [".strip-next", 1]].forEach(([sel, dir]) => {
    document.querySelector(".album-strip " + sel).addEventListener("dragover", e => {
      if (!dragged.length) return;
      e.preventDefault();
      row.style.scrollBehavior = "auto";
      row.scrollLeft += dir * 12;
      row.style.scrollBehavior = "";
    });
  });
})();

// An album's page: its messages float at the bottom. Each gets a close button; the
// "done" ones go away by themselves after a few seconds, errors stay until closed.
(() => {
  const flashes = document.querySelector("body.fixed-layout > .flashes");
  if (!flashes) return;
  const remove = f => {
    f.classList.add("fading");
    setTimeout(() => { f.remove(); if (!flashes.children.length) flashes.remove(); }, 300);
  };
  flashes.querySelectorAll(".flash").forEach(f => {
    const x = Object.assign(document.createElement("button"),
                            {type: "button", className: "flash-close", textContent: "×", title: "Close"});
    x.setAttribute("aria-label", "Close");
    x.addEventListener("click", () => remove(f));
    f.append(x);
    if (!f.classList.contains("error")) setTimeout(() => remove(f), 6000);
  });
})();
