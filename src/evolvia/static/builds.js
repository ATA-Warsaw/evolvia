// Live build progress: while any idea on the page is accepted or being built, poll its status every 4 seconds
// and update its card (status, progress note, link to the new version).
(() => {
  const section = document.getElementById("builds");
  if (!section) return;
  const game = section.dataset.game;
  const busy = (st) => st === "accepted" || st === "building";
  const cards = () => [...document.querySelectorAll("li[data-build]")];
  const anyBusy = () => cards().some((li) => busy(li.dataset.status));

  async function poll() {
    let rows;
    try { rows = await fetch(`/api/games/${encodeURIComponent(game)}/builds`).then((r) => r.json()); } catch { return schedule(); }
    for (const b of rows) {
      const li = document.querySelector(`li[data-build="${b.id}"]`);
      if (!li || li.dataset.status === "open") { if (busy(b.status)) location.reload(); continue; }  // newly picked: show its card
      li.dataset.status = b.status;
      const pill = li.querySelector(".pill[class*='status-']"), note = li.querySelector(".note"), link = li.querySelector(".new-version");
      if (pill) { pill.textContent = b.status; pill.className = `pill status-${b.status}`; }
      if (note) {
        note.textContent = b.build_note || "";
        if (busy(b.status)) { const sp = document.createElement("span"); sp.className = "spinner"; sp.setAttribute("aria-hidden", "true"); note.prepend(sp); }
      }
      if (link && b.result_version) { link.href = `/g/${game}/v/${b.result_version}`; link.hidden = false; }
    }
    schedule();
  }
  function schedule() { if (anyBusy()) setTimeout(poll, 4000); }
  schedule();
})();
