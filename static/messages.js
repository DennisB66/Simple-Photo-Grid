// The Photos page and an album's page (fixed-layout): messages float at the bottom. Each
// gets a close button; the "done" ones go away by themselves after a few seconds, errors
// stay until closed.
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
