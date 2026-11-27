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

// Rename album: ask for the new name, then send it (without JS the button saves the name field as it is)
(() => {
  const btn = document.getElementById("album-rename"), field = document.getElementById("album-title");
  if (!btn || !field) return;
  btn.addEventListener("click", e => {
    const name = prompt("New name for the album:", field.defaultValue);
    if (name === null || !name.trim() || name.trim() === field.defaultValue) { e.preventDefault(); return; }
    field.value = name.trim();  // the button then submits the form with action=rename
  });
})();
