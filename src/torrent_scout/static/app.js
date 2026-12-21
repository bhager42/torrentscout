// Progressive enhancement only: every page works without this file.

// 1. Invoker commands (command / commandfor) are native in current browsers;
//    this covers older ones for the dialogs.
if (!("command" in HTMLButtonElement.prototype)) {
  document.addEventListener("click", (event) => {
    const button = event.target.closest("button[commandfor]");
    const target = button && document.getElementById(button.getAttribute("commandfor"));
    if (!(target instanceof HTMLDialogElement)) return;
    const command = button.getAttribute("command");
    if (command === "show-modal") target.showModal();
    else if (command === "close") target.close();
  });
}

// 2. Show that a slow action (Preview queries Jackett) is in progress.
document.addEventListener("submit", (event) => {
  const form = event.target;
  if (!form.matches("[data-busy-form]")) return;
  const submitter = event.submitter;
  if (submitter?.dataset.busyLabel) submitter.textContent = submitter.dataset.busyLabel;
  // Disable after the browser has built the form data (which includes the submitter).
  setTimeout(() => form.querySelectorAll("button").forEach((b) => (b.disabled = true)));
});

// 3. While a search is running or queued, poll and reload when it finishes.
const busy = new Set([...document.querySelectorAll("[data-busy]")].map((el) => Number(el.dataset.busy)));
if (busy.size) {
  const poll = async () => {
    try {
      const response = await fetch("/api/status", { headers: { Accept: "application/json" } });
      if (!response.ok) return;
      const { running, queued } = await response.json();
      const active = new Set([running, ...queued]);
      if ([...busy].some((id) => !active.has(id))) {
        location.reload();
        return;
      }
    } catch {
      /* network hiccup: try again */
    }
    setTimeout(poll, 4000);
  };
  setTimeout(poll, 4000);
}

// 4. Scroll a fresh preview into view.
document.getElementById("preview")?.scrollIntoView({ behavior: "smooth", block: "start" });
