// Drag & drop + previews + upload progress for the admin page.
(() => {
  const form = document.getElementById("upload-form");
  if (!form) return;
  const zone = document.getElementById("dropzone");
  const input = zone.querySelector("input[type=file]");
  const list = document.getElementById("upload-list");
  const btn = document.getElementById("upload-btn");
  let files = [];

  function render() {
    list.innerHTML = "";
    files.forEach(f => {
      const li = document.createElement("li");
      const im = document.createElement("img");
      im.src = URL.createObjectURL(f);
      li.append(im, f.name);
      list.append(li);
    });
    btn.textContent = files.length ? `Upload ${files.length} photo${files.length > 1 ? "s" : ""}` : "Upload";
  }

  input.addEventListener("change", () => { files = [...input.files]; render(); });
  ["dragenter", "dragover"].forEach(ev => zone.addEventListener(ev, e => {
    e.preventDefault(); zone.classList.add("over");
  }));
  ["dragleave", "drop"].forEach(ev => zone.addEventListener(ev, e => {
    e.preventDefault(); zone.classList.remove("over");
  }));
  zone.addEventListener("drop", e => {
    files = [...e.dataTransfer.files].filter(f => f.type.startsWith("image/"));
    render();
  });

  // Upload one file per request so a big batch doesn't hit the size limit.
  function send(file) {
    return new Promise(resolve => {
      const fd = new FormData();
      fd.append("csrf", form.csrf.value);
      fd.append("photos", file);
      if (form.publish.checked) fd.append("publish", "1");
      fd.append("album_id", form.album_id.value);  // uploads go into the album being managed
      const xhr = new XMLHttpRequest();
      xhr.open("POST", form.action);
      xhr.setRequestHeader("X-Requested-With", "fetch");
      xhr.onload = () => {
        try { resolve(JSON.parse(xhr.responseText).results[0]); }
        catch { resolve({ ok: false, error: xhr.status === 413 ? "file too large" : `HTTP ${xhr.status}` }); }
      };
      xhr.onerror = () => resolve({ ok: false, error: "network error" });
      xhr.send(fd);
    });
  }

  form.addEventListener("submit", async e => {
    e.preventDefault();
    if (!files.length) { input.click(); return; }
    btn.disabled = true;
    const items = [...list.children];
    let failed = 0;
    for (let n = 0; n < files.length; n++) {
      btn.textContent = `Uploading ${n + 1} of ${files.length}…`;
      const r = await send(files[n]);
      items[n].classList.add(r.ok ? "ok" : "fail");
      if (!r.ok) { failed++; items[n].title = r.error; items[n].lastChild.textContent = "✗ " + r.error; }
    }
    if (!failed) location.reload();
    else { btn.disabled = false; btn.textContent = `${failed} failed — reload to see the rest`; files = []; }
  });
})();

// Keyword lookup list in each photo card: tick keywords, type to filter, Enter (or the
// Add button) adds a new one, ticked. A new keyword is offered in the other cards too.
(() => {
  const picks = [...document.querySelectorAll(".kw-pick")];
  if (!picks.length) return;
  const norm = s => s.trim().replace(/\s+/g, " ");

  function option(value, checked) {
    const label = document.createElement("label");
    label.className = "check";
    const box = document.createElement("input");
    Object.assign(box, { type: "checkbox", name: "keywords", value, checked });
    label.append(box, " " + value);
    return label;
  }
  const boxes = pick => [...pick.querySelectorAll(".kw-options input[type=checkbox]")];
  const find = (pick, word) => boxes(pick).find(b => b.value.toLowerCase() === word.toLowerCase());

  function summarize(pick) {
    const span = pick.querySelector(".kw-summary");
    const on = boxes(pick).filter(b => b.checked).map(b => b.value);
    span.textContent = on.length ? on.join(", ") : "No keywords";
    span.classList.toggle("muted", !on.length);
    span.classList.toggle("changed", on.join(",") !== pick.dataset.saved);
  }

  function filter(pick) {
    const q = norm(pick.querySelector(".kw-find").value).toLowerCase();
    boxes(pick).forEach(b => { b.parentElement.hidden = q && !b.value.toLowerCase().includes(q); });
    const add = pick.querySelector(".kw-add");
    const words = q.split(",").map(norm).filter(Boolean);
    add.hidden = !words.length || words.every(w => find(pick, w));
    add.textContent = `Add “${words.join(", ")}”`;
  }

  function addTyped(pick) {
    const input = pick.querySelector(".kw-find");
    for (const word of input.value.split(",").map(norm).filter(Boolean).map(w => w.slice(0, 50))) {
      const own = find(pick, word);
      if (own) { own.checked = true; continue; }
      pick.querySelector(".kw-options").append(option(word, true));
      for (const other of picks) {  // offer it in the other cards, unticked
        if (other !== pick && !find(other, word)) other.querySelector(".kw-options").append(option(word, false));
      }
    }
    input.value = "";
    filter(pick);
    summarize(pick);
  }

  for (const pick of picks) {
    pick.dataset.saved = boxes(pick).filter(b => b.checked).map(b => b.value).join(",");
    const input = pick.querySelector(".kw-find");
    pick.addEventListener("toggle", () => { if (pick.open) input.focus(); });
    pick.querySelector(".kw-options").addEventListener("change", () => summarize(pick));
    input.addEventListener("input", () => filter(pick));
    input.addEventListener("keydown", e => {
      if (e.key === "Enter") {  // not the form's submit
        e.preventDefault();
        const visible = boxes(pick).filter(b => !b.parentElement.hidden);
        const word = norm(input.value);
        if (word && !word.includes(",") && find(pick, word)) { find(pick, word).checked = true; input.value = ""; filter(pick); summarize(pick); }
        else if (word) addTyped(pick);
        else if (visible.length === 1) { visible[0].checked = !visible[0].checked; summarize(pick); }
      } else if (e.key === "Escape") { pick.open = false; pick.querySelector("summary").focus(); }
    });
    pick.querySelector(".kw-add").addEventListener("click", () => addTyped(pick));
  }
  // A click outside closes the open list.
  document.addEventListener("click", e => {
    for (const pick of picks) if (pick.open && !pick.contains(e.target)) pick.open = false;
  });
})();
