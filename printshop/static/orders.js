{
  const interval = 8000;
  const queue = document.querySelector("[data-order-list]");
  let pending;
  let marking = false;
  let acknowledged = "";

  /**
   * Отмечает переписку прочитанной до видимого сообщения
   * @param {Element} end Маркер последнего сообщения на странице
   */
  async function markAsRead(end) {
    if (!end.isConnected || document.hidden || marking) return;
    const list = end.closest("[data-read-url]");
    const messageId = end.closest("[data-message-id]").dataset.messageId;
    if (!list.querySelector("[data-unread]") || acknowledged === messageId) return;

    marking = true;
    try {
      const response = await fetch(list.dataset.readUrl, {
        method: "POST",
        body: new URLSearchParams({csrf_token: list.dataset.csrf, message_id: messageId}),
        signal: AbortSignal.timeout(interval),
      });
      if (response.status === 204) acknowledged = messageId;
    } catch {
      // Следующее обновление повторит проверку
    } finally {
      marking = false;
    }
  }

  const observer = new IntersectionObserver(entries => {
    for (const entry of entries) {
      if (entry.isIntersecting) markAsRead(entry.target);
    }
  });

  /**
   * Наблюдает за последним сообщением
   * @param {boolean} scroll Прокрутить переписку к последнему сообщению
   */
  function watchThread(scroll = false) {
    observer.disconnect();
    const list = document.querySelector("[data-read-url]");
    const end = list?.querySelector("[data-read-end]");
    if (!end) return;
    if (scroll) list.scrollTop = list.scrollHeight;
    observer.observe(end);
  }

  /**
   * Обновляет карточку с сохранением незавершенного ввода
   * @param {Element} current Открытая секция
   * @param {Element} replacement Секция из ответа сервера
   */
  function updateSection(current, replacement) {
    if (current.id === "order-state") {
      const state = current.querySelector(".order-current");
      const nextState = replacement.querySelector(".order-current");
      if (state.dataset.status !== nextState.dataset.status) {
        state.dataset.status = nextState.dataset.status;
        state.textContent = nextState.textContent;
        current.querySelector(".order-progress-track").replaceWith(replacement.querySelector(".order-progress-track"));
      }
      return;
    }
    const chat = current.id === "order-chat";
    const focused = document.activeElement;
    if (!chat && current.contains(focused)) return;
    const textarea = chat ? current.querySelector("textarea") : null;
    const nextArea = chat ? replacement.querySelector("textarea") : null;
    if (chat && nextArea && focused !== textarea && current.contains(focused)) return;
    const key = current.querySelector('[name="message_key"]');
    const nextKey = replacement.querySelector('[name="message_key"]');
    if (key && nextKey) nextKey.value = key.value;
    if (textarea && !nextArea && textarea.value && !replacement.hidden) {
      const field = textarea.closest(".form-field");
      field.querySelector("label").textContent = "Неотправленное сообщение";
      textarea.readOnly = true;
      replacement.querySelector(".order-chat").append(field);
    }
    if (current.id === "order-progress") {
      for (const details of current.querySelectorAll("details[open]")) {
        const action = details.querySelector('[name="action"]').value;
        const next = replacement.querySelector(`[name="action"][value="${action}"]`)?.closest("details");
        if (!next) continue;
        next.open = true;
        const field = details.querySelector("textarea, select");
        const nextField = next.querySelector("textarea, select");
        nextField.value = field.value;
        if (nextField.selectedIndex === -1) nextField.selectedIndex = 0;
        if (nextField.value && field.value !== (field.defaultValue ?? "")) {
          next.querySelector('[name="version"]').value = details.querySelector('[name="version"]').value;
        }
      }
    }
    if (current.outerHTML === replacement.outerHTML) return;

    const list = chat ? current.querySelector(".chat-messages") : null;
    const scrollTop = list?.scrollTop ?? 0;
    const bottom = !list || list.scrollHeight - scrollTop - list.clientHeight < 28;
    if (textarea && nextArea) nextArea.replaceWith(textarea);
    current.replaceWith(replacement);
    if (textarea?.isConnected && textarea === focused) textarea.focus({preventScroll: true});
    if (chat) {
      const nextList = replacement.querySelector(".chat-messages");
      if (nextList) nextList.scrollTop = bottom ? nextList.scrollHeight : scrollTop;
    }
  }

  /**
   * Сверяет строки по номеру заказа и сохраняет неизменившиеся элементы
   * @param {Element} current Открытый список
   * @param {Element} replacement Список из ответа сервера
   */
  function updateResults(current, replacement) {
    const feedback = current.querySelector(".queue-feedback");
    const nextFeedback = replacement.querySelector(".queue-feedback");
    if (feedback.textContent !== nextFeedback.textContent) feedback.textContent = nextFeedback.textContent;
    feedback.toggleAttribute("data-error", nextFeedback.hasAttribute("data-error"));
    const rows = current.querySelector("[role='rowgroup']");
    const nextRows = replacement.querySelector("[role='rowgroup']");
    if (rows && nextRows) {
      const byId = new Map(Array.from(rows.children, row => [row.dataset.orderId, row]));
      let cursor = rows.firstElementChild;
      for (const next of Array.from(nextRows.children)) {
        const row = byId.get(next.dataset.orderId);
        byId.delete(next.dataset.orderId);
        if (row === cursor && row?.outerHTML === next.outerHTML) {
          cursor = cursor.nextElementSibling;
          continue;
        }
        const retain = row?.outerHTML === next.outerHTML;
        const focus = row?.contains(document.activeElement);
        rows.insertBefore(retain ? row : next, cursor);
        if (!retain && row) {
          if (cursor === row) cursor = row.nextElementSibling;
          row.remove();
          if (focus) next.querySelector("a").focus({preventScroll: true});
        }
      }
      for (const row of byId.values()) row.remove();
    } else if (rows || nextRows) {
      const table = current.querySelector("[role='table']");
      if (table) table.remove();
      const nextTable = replacement.querySelector("[role='table']");
      if (nextTable) feedback.after(nextTable);
    }
    const pages = current.querySelector(".queue-pages");
    const nextPages = replacement.querySelector(".queue-pages");
    if (pages?.outerHTML !== nextPages?.outerHTML) {
      if (pages) pages.remove();
      if (nextPages) current.append(nextPages);
    }
  }

  /**
   * Загружает выбранный список или обновляет текущую страницу
   * @param {string|URL} [url] Адрес страницы, по умолчанию текущий
   * @param {string} [navigation] Переход push или возврат history
   * @param {string} [focus] Селектор элемента для восстановления фокуса
   */
  async function refreshOrders(url, navigation, focus) {
    if (!navigation && (document.hidden || pending)) return;
    pending?.abort();
    const controller = new AbortController();
    pending = controller;
    const destination = url || document.querySelector("[data-order-refresh]")?.dataset.orderRefresh || location.href;
    try {
      const response = await fetch(destination, {signal: AbortSignal.any([controller.signal, AbortSignal.timeout(interval)])});
      if (response.redirected && new URL(response.url).pathname === "/login") {
        location.assign(response.url);
        return;
      }
      if (!response.ok) throw new Error();
      const page = new DOMParser().parseFromString(await response.text(), "text/html");
      if (pending !== controller) return;
      if (queue) {
        if (navigation) {
          const filters = page.getElementById("order-filters");
          document.getElementById("order-filters").replaceWith(filters);
          if (navigation === "push") history.pushState(null, "", destination);
          filters.querySelector(focus || 'button[type="submit"]')?.focus({preventScroll: true});
        }
        updateResults(document.getElementById("queue-results"), page.getElementById("queue-results"));
      } else {
        for (const section of document.querySelectorAll("[data-order-live]")) {
          const replacement = page.getElementById(section.id);
          if (replacement) updateSection(section, replacement);
        }
        watchThread();
      }
    } catch {
      if (navigation && !controller.signal.aborted) location.assign(destination);
    } finally {
      if (pending === controller) pending = null;
    }
  }

  if (queue) {
    queue.addEventListener("submit", event => {
      const form = event.target;
      if (!form.matches("form[data-order-filter]")) return;
      event.preventDefault();
      const url = new URL(form.action);
      for (const [name, value] of new FormData(form)) {
        if (value) url.searchParams.set(name, value);
      }
      refreshOrders(url, "push");
    });
    queue.addEventListener("click", event => {
      const link = event.target.closest("a[data-order-filter]");
      if (!link || event.button || event.ctrlKey || event.metaKey || event.shiftKey || event.altKey) return;
      event.preventDefault();
      refreshOrders(link.href, "push", link.closest(".queue-filters") ? "[aria-current='page']" : null);
    });
    window.addEventListener("popstate", () => refreshOrders(location.href, "history"));
  }

  watchThread(true);
  setInterval(() => refreshOrders(), interval);
  document.addEventListener("visibilitychange", () => {
    if (!document.hidden) refreshOrders();
  });
}
