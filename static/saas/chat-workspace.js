(() => {
  const workspace = document.querySelector(".chat-workspace");
  if (!workspace) return;
  const list = document.getElementById("chat-list");
  const listStatus = document.getElementById("chat-list-status");
  const search = workspace.querySelector(".chat-search input");
  const title = document.getElementById("chat-title");
  const source = document.getElementById("chat-source");
  const history = document.getElementById("chat-messages");
  const form = document.getElementById("chat-form");
  const input = form.elements.message;
  const submit = form.querySelector("button");
  const error = form.querySelector(".chat-send-error");
  const mobile = matchMedia("(max-width: 700px)");
  const translate = (text) => window.SafeOrbitI18N?.translate(text) ?? text;
  let sessions = [];
  let selected = null;
  let reading = null;
  let sending = false;
  let previousHistory = "";

  function notice(container, text) {
    const node = document.createElement("p");
    node.className = "chat-note";
    node.textContent = translate(text);
    container.replaceChildren(node);
  }

  function renderList() {
    const previouslyFocused = document.activeElement?.dataset.sessionId;
    const scrollTop = list.scrollTop;
    const query = search.value.trim().toLocaleLowerCase();
    const results = sessions.filter((session) => {
      return [session.text, session.source, translate(session.source)].some((value) => value.toLocaleLowerCase().includes(query));
    });
    search.closest("label").hidden = !sessions.length;
    listStatus.hidden = results.length > 0;
    listStatus.textContent = translate(sessions.length ? "Діалогів за цим запитом немає." : "Немає активних діалогів");
    const items = document.createDocumentFragment();
    for (const session of results) {
      const item = document.createElement("li");
      const button = document.createElement("button");
      button.type = "button";
      button.dataset.sessionId = session.id;
      button.setAttribute("aria-pressed", String(selected?.id === session.id));
      const icon = document.createElement("i");
      icon.className = session.source === "Telegram" ? "chat-item-icon fab fa-telegram" : "chat-item-icon far fa-comment";
      icon.setAttribute("aria-hidden", "true");
      const channel = document.createElement("strong");
      channel.textContent = translate(session.source);
      const time = document.createElement("time");
      time.textContent = session.time;
      const preview = document.createElement("span");
      preview.className = "chat-item-preview";
      preview.setAttribute("data-i18n-ignore", "");
      preview.textContent = session.text;
      button.append(icon, channel, time, preview);
      item.append(button);
      items.append(item);
    }
    list.replaceChildren(items);
    list.scrollTop = scrollTop;
    if (previouslyFocused) findSessionButton(previouslyFocused)?.focus({preventScroll: true});
  }

  function findSessionButton(id) {
    return [...list.querySelectorAll("button")].find((button) => button.dataset.sessionId === id);
  }

  async function loadSessions() {
    try {
      const response = await fetch("/admin/api/chat-sessions");
      if (!response.ok) throw new Error("Unable to load sessions");
      const next = await response.json();
      if (JSON.stringify(next) !== JSON.stringify(sessions) || !list.children.length) {
        sessions = next;
        renderList();
      }
    } catch {
      if (!list.children.length) {
        listStatus.textContent = translate("Помилка завантаження");
        listStatus.hidden = false;
      }
    }
  }

  async function loadHistory(session, {refresh = false, scroll = false} = {}) {
    reading?.abort();
    const controller = new AbortController();
    reading = controller;
    if (!refresh) {
      previousHistory = "";
      notice(history, "Завантаження...");
    }
    try {
      const response = await fetch("/admin/api/chat-history/" + encodeURIComponent(session.id), {signal: controller.signal});
      if (!response.ok) throw new Error("Unable to load chat");
      const messages = await response.json();
      if (controller.signal.aborted || selected?.id !== session.id) return;
      const snapshot = JSON.stringify(messages);
      if (snapshot === previousHistory) return;
      previousHistory = snapshot;
      const wasNearBottom = history.scrollHeight - history.clientHeight - history.scrollTop < 50;
      if (!messages.length) {
        notice(history, "Тут буде історія листування");
        return;
      }
      const rows = document.createDocumentFragment();
      for (const message of messages) {
        const inbound = message.role === "user";
        const line = document.createElement("div");
        line.className = inbound ? "chat-message" : "chat-message is-outgoing";
        const meta = document.createElement("small");
        meta.className = "chat-message-meta";
        const sender = document.createElement("span");
        sender.textContent = translate(inbound ? "Клієнт" : "ШІ / Менеджер");
        const time = document.createElement("time");
        time.textContent = message.time;
        meta.append(sender, " · ", time);
        const body = document.createElement("p");
        body.className = inbound ? "chat-bubble user" : "chat-bubble assistant";
        body.setAttribute("data-i18n-ignore", "");
        body.textContent = message.content;
        line.append(meta, body);
        rows.append(line);
      }
      const position = history.scrollTop;
      history.replaceChildren(rows);
      history.scrollTop = scroll || wasNearBottom ? history.scrollHeight : position;
    } catch {
      if (!controller.signal.aborted && !refresh) notice(history, "Помилка завантаження");
    } finally {
      if (reading === controller) reading = null;
    }
  }

  search.addEventListener("input", renderList);
  list.addEventListener("click", (event) => {
    const button = event.target.closest("[data-session-id]");
    if (!button || sending) return;
    selected = sessions.find((session) => session.id === button.dataset.sessionId);
    if (!selected) return;
    workspace.setAttribute("data-chat-open", "");
    for (const row of list.querySelectorAll("button")) row.setAttribute("aria-pressed", String(row === button));
    title.textContent = translate("Діалог з клієнтом");
    source.hidden = false;
    source.textContent = translate(selected.source);
    error.hidden = true;
    form.hidden = false;
    if (mobile.matches) title.focus();
    loadHistory(selected, {scroll: true});
  });

  workspace.querySelector(".chat-back").addEventListener("click", () => {
    workspace.removeAttribute("data-chat-open");
    const selectedButton = selected && findSessionButton(selected.id);
    if (selectedButton) selectedButton.focus();
  });

  form.addEventListener("submit", async (event) => {
    event.preventDefault();
    const message = input.value.trim();
    if (!selected || !message || sending) return;
    const session = selected;
    const data = new FormData(form);
    data.set("session_id", session.id);
    data.set("message", message);
    error.hidden = true;
    sending = true;
    input.readOnly = true;
    submit.disabled = true;
    try {
      const response = await fetch(form.action, {method: "POST", body: data});
      const result = await response.json();
      if (!response.ok || !result.success) throw new Error("Unable to send message");
      input.value = "";
      await Promise.all([loadSessions(), loadHistory(session, {refresh: true, scroll: true})]);
    } catch {
      error.hidden = false;
    } finally {
      sending = false;
      input.readOnly = false;
      submit.disabled = false;
    }
  });

  loadSessions();
  setInterval(() => {
    if (document.hidden || sending) return;
    loadSessions();
    if (selected && !reading) loadHistory(selected, {refresh: true});
  }, 15000);
})();
