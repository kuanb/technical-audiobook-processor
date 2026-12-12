const dropZone = document.querySelector("#drop-zone");
const sourceInput = document.querySelector("#source-input");
const importForm = document.querySelector("#import-form");

function openImporter() {
  sourceInput?.click();
}

dropZone?.addEventListener("click", openImporter);
dropZone?.addEventListener("keydown", (event) => {
  if (event.key === "Enter" || event.key === " ") openImporter();
});
document.querySelector("#welcome-import")?.addEventListener("click", openImporter);
sourceInput?.addEventListener("change", () => {
  if (sourceInput.files.length) importForm.submit();
});

for (const eventName of ["dragenter", "dragover"]) {
  dropZone?.addEventListener(eventName, (event) => {
    event.preventDefault();
    dropZone.classList.add("drag");
  });
}
for (const eventName of ["dragleave", "drop"]) {
  dropZone?.addEventListener(eventName, (event) => {
    event.preventDefault();
    dropZone.classList.remove("drag");
  });
}
dropZone?.addEventListener("drop", (event) => {
  const files = [...event.dataTransfer.files];
  const source = files.find((file) => /\.(xml|jats|epub)$/i.test(file.name));
  const pdf = files.find((file) => /\.pdf$/i.test(file.name));
  if (!source) return;
  const sourceTransfer = new DataTransfer();
  sourceTransfer.items.add(source);
  sourceInput.files = sourceTransfer.files;
  if (pdf) {
    const visualTransfer = new DataTransfer();
    visualTransfer.items.add(pdf);
    document.querySelector("#visual-input").files = visualTransfer.files;
  }
  importForm.submit();
});

document.querySelectorAll("[data-panel]").forEach((button) => {
  button.addEventListener("click", () => {
    document.querySelectorAll("[data-panel]").forEach((item) => item.classList.remove("active"));
    button.classList.add("active");
    const settings = document.querySelector("#settings-panel");
    settings?.classList.toggle("visible", button.dataset.panel === "settings");
    if (button.dataset.panel === "queue") document.querySelector("#queue-panel")?.scrollIntoView();
    if (button.dataset.panel === "library") document.querySelector("#library-panel")?.scrollIntoView();
  });
});

document.addEventListener("keydown", (event) => {
  if ((event.metaKey || event.ctrlKey) && event.key.toLowerCase() === "o") {
    event.preventDefault();
    openImporter();
  }
});

const initialJobSignature = [...document.querySelectorAll("[data-job-id]")]
  .map((element) => `${element.dataset.jobId}:${element.dataset.status}:${element.dataset.updated}`)
  .join("|");
const hasActiveJobs = [...document.querySelectorAll("[data-status]")]
  .some((element) => ["queued", "running"].includes(element.dataset.status));
if (hasActiveJobs) {
  window.setInterval(async () => {
    try {
      const response = await fetch("/api/state", { headers: { Accept: "application/json" } });
      const state = await response.json();
      const signature = state.jobs
        .slice(0, 8)
        .map((job) => `${job.id}:${job.status}:${job.updated_at}`)
        .join("|");
      const hasUnsavedEdits = [...document.querySelectorAll("textarea")]
        .some((entry) => entry.value !== entry.defaultValue);
      const listening = [...document.querySelectorAll("audio")].some((player) => !player.paused);
      if (signature !== initialJobSignature && !hasUnsavedEdits && !listening) {
        window.location.reload();
      }
    } catch (_) {
      // A transient local server restart needs no intrusive UI error.
    }
  }, 3000);
}
