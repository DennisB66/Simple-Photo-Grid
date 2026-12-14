// Admin only, on the Photos page and an album's page: drag photos onto a keyword chip to
// add that keyword to them (or remove it, when they all have it), or (album page) onto
// another album in the row on top to move them there.
// Ctrl/Cmd-click selects several photos (Shift-click: a range); dragging a selected photo
// drags the whole selection. Esc or "Clear" empties it. A drop posts to /admin/photos
// ("move" also moves the originals into that album's folder), then the page reloads.
(() => {
  const form = document.querySelector("form.photo-drop");
  if (!form) return;
  const row = document.querySelector(".album-strip ul");  // only on an album's page
  const albums = row ? [...row.querySelectorAll("li[data-album-id]:not(.current)")] : [];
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
    label.textContent = `${selected.size} photo${selected.size === 1 ? "" : "s"} selected — drag one onto ${row ? "an album or keyword" : "a keyword"}`;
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
  if (row) [[".strip-prev", -1], [".strip-next", 1]].forEach(([sel, dir]) => {
    document.querySelector(".album-strip " + sel).addEventListener("dragover", e => {
      if (!dragged.length) return;
      e.preventDefault();
      row.style.scrollBehavior = "auto";
      row.scrollLeft += dir * 12;
      row.style.scrollBehavior = "";
    });
  });
})();
