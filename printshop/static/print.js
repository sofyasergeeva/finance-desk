const replaceDialog = document.getElementById("replace-dialog");
if (replaceDialog?.showModal) {
  const form = replaceDialog.querySelector(".pdf-upload");
  for (const link of document.querySelectorAll("[data-replace-url]")) {
    link.setAttribute("aria-haspopup", "dialog");
    link.addEventListener("click", event => {
      if (event.ctrlKey || event.metaKey || event.shiftKey || event.altKey) return;
      event.preventDefault();
      form.reset();
      form.action = link.dataset.replaceUrl;
      replaceDialog.querySelector("[data-replace-current]").textContent = link.dataset.replaceName;
      replaceDialog.showModal();
      form.elements.pdf.focus();
    });
  }
}

for (const form of document.querySelectorAll(".pdf-upload")) {
  const input = form.elements.pdf;
  const status = form.querySelector("[data-upload-status]");
  const submit = form.querySelector("button[type=submit]");
  const adding = form.hasAttribute("data-add-pdf");
  form.setAttribute("data-pdf-picker", "");
  form.querySelector("label").classList.add("secondary-button");
  submit.hidden = adding;
  submit.disabled = !adding;

  /** Показывает выбранный PDF или отправляет новые файлы на проверку */
  function showSelection() {
    const file = input.files[0];
    if (adding) {
      if (file) form.requestSubmit();
      return;
    }
    submit.disabled = !file;
    status.textContent = file?.name ?? "";
    status.hidden = !file;
  }

  input.addEventListener("change", showSelection);
  form.addEventListener("reset", () => {
    submit.disabled = !adding;
    status.hidden = true;
  });
  form.addEventListener("submit", event => {
    if (submit.disabled) {
      event.preventDefault();
      return;
    }
    status.hidden = false;
    status.textContent = "Проверяем PDF…";
    submit.disabled = true;
  });
  form.addEventListener("dragover", (event) => {
    if (!event.dataTransfer.types.includes("Files")) return;
    event.preventDefault();
    form.setAttribute("data-dragging", "");
  });
  form.addEventListener("dragleave", (event) => {
    if (!form.contains(event.relatedTarget)) form.removeAttribute("data-dragging");
  });
  form.addEventListener("drop", (event) => {
    if (!event.dataTransfer.files.length) return;
    event.preventDefault();
    form.removeAttribute("data-dragging");
    if (!input.multiple && event.dataTransfer.files.length > 1) {
      status.textContent = "Для замены выберите один PDF";
      status.hidden = false;
      return;
    }
    input.files = event.dataTransfer.files;
    showSelection();
  });
}

const priceForm = document.querySelector("[data-price-preview]");
const total = document.querySelector("[data-print-total]");
const priceAmount = document.querySelector("[data-price-amount]");
const priceStatus = document.querySelector("[data-price-status]");
const settings = priceForm ? JSON.parse(priceForm.elements.document_settings.value) : {};
let problems = priceForm ? JSON.parse(priceForm.dataset.documentProblems) : {};
const settingFields = [...document.querySelectorAll("[data-setting]")].map((field) => [field.dataset.setting, field]);
const documentOptions = [...document.querySelectorAll(".print-document-option")];
let priceTimer;
let priceRequest;

/**
 * Предупреждает об уходе со страницы с несохраненными настройками
 * @param {BeforeUnloadEvent} event Событие ухода со страницы
 */
function warnUnsaved(event) {
  event.preventDefault();
}

for (const form of [priceForm, document.querySelector(".print-review")]) {
  form?.addEventListener("input", () => window.addEventListener("beforeunload", warnUnsaved));
  form?.addEventListener("submit", () => window.removeEventListener("beforeunload", warnUnsaved));
}

/** Сохраняет содержимое общей формы в настройках выбранного PDF */
function rememberSettings() {
  const documentId = priceForm.elements.document_id.value;
  for (const [name] of settingFields) {
    settings[documentId][name] = priceForm.elements[name].value;
  }
  priceForm.elements.document_settings.value = JSON.stringify(settings);
}

/** Показывает ошибки текущего PDF рядом с полями формы */
function showProblems() {
  const active = problems[priceForm.elements.document_id.value] ?? {};
  for (const [name, field] of [["order", null], ...settingFields]) {
    if (active[name]) field?.setAttribute("aria-invalid", "true");
    else field?.removeAttribute("aria-invalid");
    const message = document.getElementById(`${name}-error`);
    message.textContent = active[name] ?? "";
    message.hidden = !active[name];
  }
}

/**
 * Запрашивает и показывает предварительный расчет
 * @param {AbortSignal} signal Сигнал отмены расчета при новом вводе
 */
async function updatePrice(signal) {
  try {
    rememberSettings();
    const response = await fetch(priceForm.dataset.pricePreview, {
      method: "POST",
      body: new FormData(priceForm),
      signal: AbortSignal.any([signal, AbortSignal.timeout(8000)]),
    });
    if (signal.aborted) return;
    if (response.status === 409) {
      if (priceAmount) priceAmount.textContent = "";
      total.textContent = "Черновик изменился. Сохраните параметры, чтобы сверить их с текущей версией";
      return;
    }
    if (response.redirected || !response.ok) throw new Error();
    const result = await response.json();
    if (signal.aborted) return;
    const expanded = total.querySelector("details")?.open;
    const focused = total.contains(document.activeElement);
    total.innerHTML = result.summary;
    if (priceAmount) priceAmount.textContent = total.querySelector(".print-total strong")?.textContent ?? "";
    problems = result.problems;
    for (const button of documentOptions) {
      const amount = button.querySelector("[data-document-price]");
      amount.textContent = result.prices[button.value] ?? "Проверьте параметры";
      amount.classList.toggle("form-error", Boolean(problems[button.value]));
    }
    showProblems();
    if (expanded) total.querySelector("details")?.setAttribute("open", "");
    if (focused) total.querySelector("summary")?.focus({preventScroll: true});
  } catch (error) {
    if (error.name !== "AbortError") {
      if (priceAmount) priceAmount.textContent = "";
      total.textContent = "Расчет недоступен. Сохраните параметры или обновите страницу";
    }
  } finally {
    if (!signal.aborted) {
      total.removeAttribute("aria-busy");
      priceStatus.hidden = true;
    }
  }
}

/**
 * Ограничивает выбор сторон при печати на фотобумаге
 * @param {boolean} reset Сбросить несовместимый выбор сторон при смене бумаги
 */
function updateSideOptions(reset = false) {
  const photo = priceForm.elements.mode.value === "photo";
  const duplex = priceForm.querySelector('input[value="both"]');
  if (photo && reset) priceForm.elements.sides.value = "one";
  duplex.disabled = photo && !duplex.checked;
  priceForm.querySelector("[data-photo-hint]").hidden = !photo;
}

if (priceForm) updateSideOptions();

for (const button of documentOptions) {
  button.addEventListener("click", (event) => {
    event.preventDefault();
    rememberSettings();
    priceForm.elements.document_id.value = button.value;
    for (const [name] of settingFields) {
      priceForm.elements[name].value = settings[button.value][name];
    }
    for (const option of documentOptions) option.setAttribute("aria-pressed", String(option === button));
    updateSideOptions();
    showProblems();
  });
}

priceForm?.addEventListener("submit", rememberSettings);

priceForm?.addEventListener("input", (event) => {
  if (["mode", "sides"].includes(event.target.name)) updateSideOptions(event.target.name === "mode");
  window.clearTimeout(priceTimer);
  priceRequest?.abort();
  priceRequest = new AbortController();
  total.setAttribute("aria-busy", "true");
  priceStatus.hidden = false;
  priceTimer = window.setTimeout(updatePrice, 240, priceRequest.signal);
});
