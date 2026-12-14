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

const createBookForm = document.querySelector("[data-create-book]");
if (createBookForm && typeof crypto.randomUUID === "function") {
  const status = document.querySelector("[data-creation-status]");
  const stage = status.querySelector("[data-creation-stage]");
  const error = document.querySelector("[data-creation-error]");
  const message = error.querySelector("[data-creation-error-message]");
  const diagnostic = error.querySelector("[data-creation-diagnostic]");
  const button = createBookForm.querySelector("button[type=submit]");

  createBookForm.addEventListener("submit", async (event) => {
    event.preventDefault();
    if (button.disabled) return;

    const id = crypto.randomUUID();
    const url = new URL(createBookForm.action);
    url.searchParams.set("creation_id", id);
    const files = new FormData(createBookForm);
    button.disabled = true;
    button.textContent = "Creating book…";
    createBookForm.setAttribute("aria-busy", "true");
    error.hidden = true;
    status.hidden = false;
    stage.textContent = "Uploading source files…";

    let polling = true;
    let timer;
    async function pollProgress() {
      try {
        const response = await fetch(`/desktop/new/progress/${id}`);
        if (response.ok) {
          const { stage: current } = await response.json();
          if (polling && current && stage.textContent !== current) stage.textContent = current;
        }
      } catch {
        // The creation request will report its result independently.
      }
      if (polling) timer = setTimeout(pollProgress, 650);
    }
    timer = setTimeout(pollProgress, 250);

    try {
      const response = await fetch(url, { method: "POST", body: files });
      const result = await response.json();
      if (response.ok && result.location) {
        stage.textContent = "Opening your manuscript…";
        window.location.assign(result.location);
        return;
      }
      message.textContent = result.error || "Check the book details and source files, then try again.";
      diagnostic.hidden = !result.diagnostic_url;
      if (result.diagnostic_url) diagnostic.href = result.diagnostic_url;
    } catch {
      message.textContent = "Studio lost its connection while creating the book. Check the Library before trying again.";
      diagnostic.hidden = true;
    } finally {
      polling = false;
      clearTimeout(timer);
    }
    status.hidden = true;
    button.disabled = false;
    button.textContent = "Create book";
    createBookForm.removeAttribute("aria-busy");
    error.hidden = false;
    error.scrollIntoView({ block: "center" });
  });
}

function openImporter() {
  sourceInput?.click();
}

for (const form of document.querySelectorAll("[data-convert-audio]")) {
  const button = form.querySelector("button");
  const status = form.parentElement.querySelector(".conversion-status");
  const format = form.dataset.convertAudio;

  form.addEventListener("submit", async (event) => {
    event.preventDefault();
    if (button.disabled) return;
    button.disabled = true;
    form.setAttribute("aria-busy", "true");
    status.textContent = `Converting to ${format} on your Mac…`;
    try {
      const response = await fetch(form.action, {method: "POST", headers: {Accept: "application/json"}});
      const result = await response.json();
      if (response.ok && result.download_url) {
        const download = document.createElement("a");
        download.className = "button secondary";
        download.href = result.download_url;
        download.textContent = `Download ${format}`;
        form.replaceWith(download);
        status.textContent = `${format} is ready.`;
        download.focus();
        return;
      }
      status.textContent = result.error || `Could not convert the audiobook to ${format}.`;
      if (result.diagnostic_url) {
        const link = document.createElement("a");
        link.href = result.diagnostic_url;
        link.textContent = "Error details";
        status.append(" ", link);
      }
    } catch {
      status.textContent = "Studio lost its connection. Reopen Export to check if the file is ready.";
    }
    button.disabled = false;
    form.removeAttribute("aria-busy");
  });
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

const guide = document.querySelector("[data-chapter-guide]");
if (guide) {
  const narration = guide.querySelector("audio");
  for (const cue of guide.querySelectorAll("button[data-seek]")) {
    cue.addEventListener("click", () => {
      narration.currentTime = Number(cue.dataset.seek) / 1000;
      narration.play().catch(() => narration.focus());
    });
  }
}

for (const details of document.querySelectorAll("[data-chapter-jobs]")) {
  const key = `audiobook.chapterJobs.${details.dataset.chapterJobs}`;
  try {
    const saved = sessionStorage.getItem(key);
    if (saved !== null) details.open = saved === "open";
    details.querySelector("summary").addEventListener("click", () => {
      sessionStorage.setItem(key, details.open ? "closed" : "open");
    });
  } catch {
    // The click still toggles the group when storage is unavailable.
  }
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
      const creatingBook = createBookForm?.getAttribute("aria-busy") === "true";
      const converting = document.querySelector('[data-convert-audio][aria-busy="true"]');
      if (signature !== initialJobSignature && !hasUnsavedEdits && !listening && !creatingBook && !converting) {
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
