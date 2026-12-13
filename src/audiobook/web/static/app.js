const dropZone = document.querySelector("#drop-zone");
const sourceInput = document.querySelector("#source-input");
const importForm = document.querySelector("#import-form");

for (const form of document.querySelectorAll("form[data-busy]")) {
  form.addEventListener("submit", () => {
    const button = form.querySelector("button[type=submit], button:not([type])");
    button.textContent = form.dataset.busy;
    button.disabled = true;
  });
}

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
  const pdf = files.find((file) => /\.pdf$/i.test(file.name));
  const structuredSource = files.find((file) => /\.(xml|jats|epub)$/i.test(file.name));
  const source = structuredSource || (document.body.classList.contains("studio-desktop") && (pdf || files[0]));
  if (!source) return;
  const sourceTransfer = new DataTransfer();
  sourceTransfer.items.add(source);
  sourceInput.files = sourceTransfer.files;
  if (pdf && structuredSource) {
    const visualTransfer = new DataTransfer();
    visualTransfer.items.add(pdf);
    document.querySelector("#visual-input").files = visualTransfer.files;
  }
  importForm.submit();
});

const edition = document.querySelector("[data-edition-choice]");
if (edition) {
  const draftOptions = document.querySelector("[data-draft-options]");
  const summaryOptions = draftOptions.querySelector("[data-summary-options]");
  const learningOptions = draftOptions.querySelector("[data-learning-options]");
  const showDraftOptions = () => {
    draftOptions.hidden = edition.value === "original";
    summaryOptions.hidden = edition.value === "learning";
    learningOptions.hidden = edition.value !== "learning";
  };
  edition.addEventListener("change", showDraftOptions);
  showDraftOptions();
}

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

const studioPlayers = [...document.querySelectorAll("[data-audio-player]")].map((card) => ({
  audio: card.querySelector("audio"),
  speedSelect: card.querySelector("[data-playback-speed]"),
}));

if (studioPlayers.length) {
  const preferenceKey = "audiobook.playbackSpeed";
  const speeds = new Set([...studioPlayers[0].speedSelect.options].map((option) => option.value));
  let speed = "1";
  try {
    const saved = localStorage.getItem(preferenceKey);
    if (speeds.has(saved)) speed = saved;
  } catch {
    // Playback speed still works when the browser blocks storage.
  }

  function applyPlaybackSpeed(value) {
    speed = value;
    const rate = Number(value);
    for (const { audio, speedSelect } of studioPlayers) {
      speedSelect.value = value;
      audio.defaultPlaybackRate = rate;
      audio.playbackRate = rate;
    }
  }

  function changePlaybackSpeed(value) {
    if (value === speed || !speeds.has(value)) return;
    applyPlaybackSpeed(value);
    try {
      localStorage.setItem(preferenceKey, value);
    } catch {
      // The selection applies for the current page.
    }
  }

  applyPlaybackSpeed(speed);
  for (const { audio, speedSelect } of studioPlayers) {
    speedSelect.addEventListener("change", () => changePlaybackSpeed(speedSelect.value));
    audio.addEventListener("ratechange", () => changePlaybackSpeed(String(audio.playbackRate)));
  }
}

for (const form of document.querySelectorAll("[data-render-form]")) {
  const voice = form.querySelector("[name=voice]");
  const budget = form.querySelector("[data-render-budget]");
  voice.addEventListener("change", () => {
    budget.open = voice.value === "cloud";
  });
}

const diagnosticReport = document.querySelector("[data-diagnostic-report]");
if (diagnosticReport) {
  const copyStatus = document.querySelector("[data-copy-status]");
  document.querySelector("[data-copy-diagnostic]").addEventListener("click", async () => {
    try {
      await navigator.clipboard.writeText(diagnosticReport.value);
      copyStatus.textContent = "Report copied.";
    } catch {
      diagnosticReport.select();
      copyStatus.textContent = "Press Command-C to copy the selected report.";
    }
  });
}

if (!diagnosticReport && document.body.dataset.jobActive === "true") {
  const initialJobSignature = document.body.dataset.jobSignature;
  const fields = [...document.querySelectorAll(
    ".manuscript-entry textarea, .setup-form input, .setup-form textarea, .setup-form select"
  )];
  const fieldValue = (field) => field.type === "checkbox" ? field.checked : field.value;
  const originalValues = fields.map(fieldValue);
  window.setInterval(async () => {
    try {
      const response = await fetch("/api/state", { headers: { Accept: "application/json" } });
      const state = await response.json();
      const signature = state.jobs
        .map((job) => `${job.id}:${job.status}:${job.updated_at}`)
        .join("|");
      const hasUnsavedEdits = fields.some((field, index) => fieldValue(field) !== originalValues[index]);
      const listening = [...document.querySelectorAll("audio")].some((player) => !player.paused);
      if (signature !== initialJobSignature && !hasUnsavedEdits && !listening) {
        window.location.reload();
      }
    } catch (_) {
      // A transient local server restart needs no intrusive UI error.
    }
  }, 3000);
}

for (const picker of document.querySelectorAll("[data-source-picker]")) {
  const input = picker.querySelector("input[type=file]");
  const list = picker.querySelector("[data-selected-sources]");
  const files = new Map();

  function updateList() {
    const selected = new DataTransfer();
    list.replaceChildren();
    for (const [key, file] of files) {
      selected.items.add(file);
      const row = document.createElement("li");
      row.className = "chapter-order-row";
      const name = document.createElement("span");
      name.textContent = file.name;
      const remove = document.createElement("button");
      remove.type = "button";
      remove.className = "button secondary";
      remove.textContent = "Remove";
      remove.setAttribute("aria-label", `Remove ${file.name}`);
      remove.addEventListener("click", () => {
        files.delete(key);
        updateList();
        input.focus();
      });
      row.append(name, remove);
      list.append(row);
    }
    input.files = selected.files;
  }

  input.addEventListener("change", () => {
    for (const file of input.files) {
      files.set(JSON.stringify([file.name, file.size, file.lastModified]), file);
    }
    updateList();
  });
}
