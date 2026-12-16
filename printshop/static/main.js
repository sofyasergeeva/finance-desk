const hoursMenu = document.querySelector("#hours");
const hoursToggle = hoursMenu.querySelector("summary");
const hoursLabel = hoursMenu.querySelector("[data-hours-label]");
const hoursNext = hoursMenu.querySelector("[data-hours-next]");
const workdays = [...hoursMenu.querySelectorAll("[data-workday]")];
const hoursByDay = workdays.map(readHours);
const [breakStart, breakEnd] = readHours(hoursMenu.querySelector("[data-work-break]"));
const weekdayCodes = ["Mon", "Tue", "Wed", "Thu", "Fri", "Sat", "Sun"];
const weekdayNamesForOpening = ["В понедельник", "Во вторник", "В среду", "В четверг", "В пятницу", "В субботу", "В воскресенье"];
const localClock = new Intl.DateTimeFormat("en-GB", {
  timeZone: "Asia/Yekaterinburg",
  weekday: "short",
  hour: "2-digit",
  minute: "2-digit",
  hourCycle: "h23",
});
let highlightedDay = -1;

/**
 * Читает отметки времени из строки графика
 * @param {Element} row Строка графика
 * @returns {number[]} Минуты от полуночи
 */
function readHours(row) {
  return [...row.querySelectorAll("time")].map(({ dateTime }) => {
    const [hours, minutes] = dateTime.split(":").map(Number);
    return hours * 60 + minutes;
  });
}

/**
 * Форматирует время в ЧЧ:ММ
 * @param {number} minutes Минуты от полуночи
 * @returns {string} Время для графика
 */
function formatTime(minutes) {
  const hours = Math.floor(minutes / 60).toString().padStart(2, "0");
  const remainder = (minutes % 60).toString().padStart(2, "0");
  return `${hours}:${remainder}`;
}

/**
 * Возвращает статус работы и время открытия или закрытия
 * @param {number} day Номер дня от понедельника с нуля
 * @param {number} minutes Минуты от полуночи по Оренбургу
 * @returns {{open: boolean, label: string, next: string}} Статус и время ближайшего изменения
 */
function getWorkStatus(day, minutes) {
  const [start, end] = hoursByDay[day];
  if (minutes >= start && minutes < end) {
    if (minutes < breakStart || minutes >= breakEnd) {
      const until = minutes < breakStart ? Math.min(breakStart, end) : end;
      return { open: true, label: "Открыто", next: `До\u00a0${formatTime(until)}` };
    }
    if (breakEnd < end) {
      return { open: false, label: "Перерыв", next: `Откроется в\u00a0${formatTime(breakEnd)}` };
    }
  }

  if (minutes < start) {
    return { open: false, label: "Закрыто", next: `Сегодня с\u00a0${formatTime(start)}` };
  }

  for (let daysAhead = 1; daysAhead <= hoursByDay.length; daysAhead += 1) {
    const nextDay = (day + daysAhead) % hoursByDay.length;
    const [nextStart] = hoursByDay[nextDay];
    if (nextStart === undefined) continue;

    const when = daysAhead === 1 ? "Завтра" : weekdayNamesForOpening[nextDay];
    return { open: false, label: "Закрыто", next: `${when} с\u00a0${formatTime(nextStart)}` };
  }
  return { open: false, label: "Закрыто", next: "" };
}

/** Обновляет статус и выделяет текущий день */
function updateHours() {
  const time = Object.fromEntries(localClock.formatToParts().map(({ type, value }) => [type, value]));
  const day = weekdayCodes.indexOf(time.weekday);
  const { open, label, next } = getWorkStatus(day, Number(time.hour) * 60 + Number(time.minute));
  const state = open ? "open" : "closed";

  if (hoursMenu.dataset.state !== state || hoursLabel.textContent !== label || hoursNext.textContent !== next) {
    hoursLabel.textContent = label;
    hoursNext.textContent = next;
    hoursNext.hidden = !next;
    hoursToggle.setAttribute("aria-label", ["График работы", label, next].filter(Boolean).join(", "));
    hoursMenu.dataset.state = state;
  }

  if (highlightedDay !== day) {
    workdays[highlightedDay]?.removeAttribute("aria-current");
    workdays[day].setAttribute("aria-current", "date");
    highlightedDay = day;
  }
}

/** Обновляет график в начале каждой минуты */
function tick() {
  updateHours();
  window.setTimeout(tick, 60_000 - Date.now() % 60_000);
}

const servicesMenu = document.querySelector("#services");
const servicesToggle = servicesMenu.querySelector("summary");
const accountMenu = document.querySelector("#account-menu");
const aboutLink = document.querySelector("[data-about-link]");
const aboutDialog = document.getElementById("about-dialog");
let servicesHoverOnly = false;

if (aboutDialog?.showModal) {
  aboutLink.setAttribute("aria-haspopup", "dialog");
  /** @param {MouseEvent} event Открывает окно при обычном переходе по ссылке */
  aboutLink.addEventListener("click", event => {
    if (event.ctrlKey || event.metaKey || event.shiftKey || event.altKey) return;
    event.preventDefault();
    aboutDialog.showModal();
  });
}

/** Закрывает меню услуг и сбрасывает признак наведения */
function closeServices() {
  servicesHoverOnly = false;
  servicesMenu.open = false;
}

servicesMenu.addEventListener("pointerenter", (event) => {
  if (event.pointerType !== "mouse" || servicesMenu.open) return;
  servicesHoverOnly = true;
  hoursMenu.open = false;
  accountMenu?.removeAttribute("open");
  servicesMenu.open = true;
});

servicesMenu.addEventListener("pointerleave", () => {
  const focus = document.activeElement;
  if (servicesHoverOnly && (focus === servicesToggle || !servicesMenu.contains(focus))) {
    closeServices();
  }
});

servicesToggle.addEventListener("click", (event) => {
  event.preventDefault();
  if (servicesMenu.open && !servicesHoverOnly) {
    closeServices();
    return;
  }
  servicesHoverOnly = false;
  hoursMenu.open = false;
  servicesMenu.open = true;
});

servicesMenu.addEventListener("focusout", (event) => {
  if (!servicesMenu.contains(event.relatedTarget)) closeServices();
});

document.addEventListener("click", (event) => {
  if (!hoursMenu.contains(event.target)) hoursMenu.open = false;
  if (!servicesMenu.contains(event.target)) closeServices();
  if (!accountMenu?.contains(event.target)) accountMenu?.removeAttribute("open");
});

document.addEventListener("keydown", (event) => {
  if (event.key !== "Escape" || document.querySelector("dialog[open]")) return;
  if (servicesMenu.open) {
    const shouldRestoreFocus = servicesMenu.contains(document.activeElement);
    closeServices();
    if (shouldRestoreFocus) servicesToggle.focus();
  }
  if (hoursMenu.open) {
    hoursMenu.open = false;
    hoursToggle.focus();
  }
  if (accountMenu?.open) {
    accountMenu.open = false;
    accountMenu.querySelector("summary").focus();
  }
});

document.addEventListener("visibilitychange", () => {
  if (!document.hidden) updateHours();
});

tick();

const customerForm = document.querySelector("[data-customer-fields]");
if (customerForm) {
  const categorySelect = customerForm.elements.customer_category;
  const categoryFields = customerForm.querySelectorAll("[data-category-field]");
  const studyGroup = customerForm.elements.study_group;

  /** Показывает поля выбранной категории и отмечает обязательные */
  function updateCategoryFields() {
    for (const field of categoryFields) {
      const input = field.querySelector("input");
      field.hidden = field.dataset.categoryField !== categorySelect.value;
      input.disabled = field.hidden;
      input.required = !field.hidden && input.hasAttribute("data-category-required");
    }
  }

  /**
   * Переводит название группы в верхний регистр и сохраняет курсор
   * @param {InputEvent|CompositionEvent} [event] Событие ввода или его завершения
   */
  function uppercaseStudyGroup(event) {
    if (event?.isComposing) return;
    const { value, selectionStart, selectionEnd, selectionDirection } = studyGroup;
    const uppercase = value.toUpperCase();
    if (value === uppercase) return;

    studyGroup.value = uppercase;
    studyGroup.setSelectionRange(
      value.slice(0, selectionStart).toUpperCase().length,
      value.slice(0, selectionEnd).toUpperCase().length,
      selectionDirection,
    );
  }

  categorySelect.addEventListener("change", updateCategoryFields);
  studyGroup.addEventListener("input", uppercaseStudyGroup);
  studyGroup.addEventListener("compositionend", uppercaseStudyGroup);
  window.addEventListener("pageshow", updateCategoryFields);
  updateCategoryFields();
  uppercaseStudyGroup();
}

document.querySelector('main .account-form [aria-invalid="true"]')?.focus();
document.querySelector("[data-print-page]")?.addEventListener("click", () => window.print());
