(() => {
  const flow = document.querySelector("[data-booking-flow]");
  if (!flow) return;
  const translate = (text) => window.SafeOrbitI18N?.translate(text) ?? text;
  const rail = flow.querySelector("[data-date-rail]");
  const dateItems = [...flow.querySelectorAll("[data-date]")];
  const arrows = [...flow.querySelectorAll("[data-date-scroll]")];
  const month = flow.querySelector("[data-booking-month]");
  const widget = flow.dataset.mode !== "market";
  const form = flow.querySelector(widget ? "#bookingForm" : ".visit-confirm");
  const grid = flow.querySelector("[data-time-grid]");
  const periods = [...flow.querySelectorAll("[data-period]")];
  const status = flow.querySelector("[data-time-status]");
  const service = widget ? form?.elements.service : null;
  const master = form?.elements.master_id;
  const date = form?.elements.date;
  const contacts = flow.querySelector("[data-contacts]");
  const nextButton = flow.querySelector("[data-continue]");
  const submit = form?.querySelector('button[type="submit"]');
  const voucher = form?.elements.voucher_id;
  const summary = flow.querySelector("[data-summary]");
  const duration = flow.querySelector("[data-summary-duration]");
  const summaryTime = flow.querySelector("[data-summary-time]");
  const summaryPrice = flow.querySelector("[data-summary-price]");
  const summaryName = flow.querySelector("[data-summary-name]");
  const summaryMaster = flow.querySelector("[data-summary-master]");
  const footerPrice = flow.querySelector("[data-footer-price]");
  const total = flow.querySelector("[data-total]");
  let request;

  function formatDate(value, options) {
    return new Intl.DateTimeFormat(document.documentElement.lang || "uk", options).format(new Date(value + "T12:00:00"));
  }

  function updateMonth() {
    if (!rail || !month) return;
    const edge = rail.getBoundingClientRect().left;
    const first = dateItems.find((item) => item.getBoundingClientRect().right > edge + 10);
    if (first) month.textContent = formatDate(first.dataset.date, {month: "long", year: "numeric"});
    if (arrows.length) {
      arrows[0].disabled = rail.scrollLeft < 2;
      arrows[1].disabled = rail.scrollLeft + rail.clientWidth >= rail.scrollWidth - 2;
    }
  }

  function updateDates() {
    for (const item of dateItems) {
      item.querySelector("[data-weekday]").textContent = formatDate(item.dataset.date, {weekday: "short"});
      item.setAttribute("aria-label", formatDate(item.dataset.date, {dateStyle: "full"}));
    }
    updateMonth();
  }

  if (rail) {
    const active = rail.querySelector(".is-selected");
    if (active) rail.scrollLeft = Math.max(0, active.getBoundingClientRect().left - rail.getBoundingClientRect().left - 4);
    for (const arrow of arrows) {
      arrow.hidden = false;
      arrow.addEventListener("click", () => rail.scrollBy({left: Number(arrow.dataset.dateScroll) * rail.clientWidth}));
    }
    rail.addEventListener("scroll", updateMonth, {passive: true});
    window.addEventListener("resize", updateMonth);
    window.addEventListener("safeorbit:language-changed", updateDates);
    updateDates();
  }

  const rows = () => [...(grid?.querySelectorAll(".visit-time") || [])];
  const chosenTime = () => grid?.querySelector("input:checked")?.value || "";
  const periodOf = (time) => Number(time.slice(0, 2)) < 12 ? "morning" : Number(time.slice(0, 2)) < 17 ? "afternoon" : "evening";

  function updateSummary() {
    if (!summary) return;
    if (service) {
      const option = service.selectedOptions[0];
      summary.hidden = !service.value;
      total.hidden = !service.value;
      summaryName.textContent = service.value;
      summaryPrice.textContent = option.dataset.price || "";
      duration.textContent = option.dataset.duration || "";
      if (summaryMaster) summaryMaster.textContent = master?.value ? master.selectedOptions[0].textContent : translate("Будь-який майстер");
    }
    const selected = chosenTime();
    if (selected) {
      const [hour, minute] = selected.split(":").map(Number);
      const end = hour * 60 + minute + Number(duration.textContent || 0);
      summaryTime.textContent = selected + " – " + String(Math.floor(end / 60) % 24).padStart(2, "0") + ":" + String(end % 60).padStart(2, "0");
    } else {
      summaryTime.textContent = "";
    }
    footerPrice.textContent = voucher?.selectedOptions[0]?.dataset.cost || summaryPrice.textContent;
    if (nextButton) nextButton.disabled = !selected;
    if (widget && submit) submit.disabled = !selected || Boolean(contacts?.disabled);
  }

  function showPeriod(period) {
    const selected = chosenTime();
    if (selected && periodOf(selected) !== period) grid.querySelector("input:checked").checked = false;
    for (const button of periods) button.setAttribute("aria-pressed", String(button.dataset.period === period));
    for (const row of rows()) row.hidden = periodOf(row.querySelector("input").value) !== period;
    const active = grid.querySelector("input:checked")?.closest(".visit-time");
    grid.scrollLeft = active ? Math.max(0, active.offsetLeft - grid.offsetLeft) : 0;
    updateSummary();
  }

  function updatePeriods(message = "") {
    if (!grid) return;
    const results = rows();
    const available = new Set(results.map((row) => periodOf(row.querySelector("input").value)));
    for (const button of periods) button.disabled = !available.has(button.dataset.period);
    flow.querySelector("[data-periods]").hidden = !results.length;
    status.hidden = !message;
    status.textContent = translate(message);
    const selected = chosenTime();
    showPeriod(selected ? periodOf(selected) : available.values().next().value);
  }
  for (const button of periods) button.addEventListener("click", () => showPeriod(button.dataset.period));
  form?.addEventListener("change", updateSummary);
  if (!widget) {
    const login = flow.querySelector("[data-login-form]");
    login?.addEventListener("submit", () => {
      const destination = new URL(login.elements.next.value, location.origin);
      destination.searchParams.set("hour", chosenTime());
      login.elements.next.value = destination.pathname + destination.search + destination.hash;
    });
    updatePeriods();
    return;
  }

  const messages = {
    success: "Ваш запис успішно створено!",
    taken: "На жаль, цей час вже зайнятий. Оберіть інший.",
    past_time: "Цей час вже минув. Оберіть інший.",
    blocked: "Бронювання для вашого номера тимчасово недоступне.",
  };
  const msg = messages[new URLSearchParams(location.search).get("msg")];
  if (msg) {
    const notice = flow.querySelector("[data-booking-notice]");
    notice.hidden = false;
    notice.textContent = translate(msg);
  }
  if (!service) return;

  function renderTimes(times, message) {
    const fragment = document.createDocumentFragment();
    for (const time of times) {
      const label = document.createElement("label");
      label.className = "visit-time";
      const choice = document.createElement("input");
      choice.type = "radio";
      choice.name = "time";
      choice.value = time;
      choice.required = true;
      const text = document.createElement("span");
      text.textContent = time;
      label.append(choice, text);
      fragment.append(label);
    }
    grid.replaceChildren(fragment);
    updatePeriods(message);
  }

  async function loadTimes() {
    request?.abort();
    if (contacts) {
      contacts.hidden = contacts.disabled = true;
      nextButton.hidden = false;
      submit.hidden = true;
    }
    if (!service.value) {
      renderTimes([], "Спочатку оберіть послугу");
      return;
    }
    if (flow.dataset.mode === "retail") {
      const times = Array.from({length: 22}, (_, index) => String(9 + Math.floor(index / 2)).padStart(2, "0") + (index % 2 ? ":30" : ":00"));
      renderTimes(times);
      return;
    }
    const active = new AbortController();
    request = active;
    const query = new URLSearchParams({day: date.value, service: service.value});
    if (master?.value) query.set("master_id", master.value);
    renderTimes([], "Перевіряємо вільний час…");
    try {
      const res = await fetch(flow.dataset.slotsUrl + "?" + query, {signal: active.signal});
      if (!res.ok) throw new Error("Availability request failed");
      const {times} = await res.json();
      if (!active.signal.aborted) renderTimes(times, times.length ? "" : "На цей день вільного часу немає. Оберіть іншу дату.");
    } catch {
      if (!active.signal.aborted) renderTimes([], "Не вдалося перевірити час. Оберіть дату ще раз.");
    }
  }

  for (const item of dateItems) item.addEventListener("click", () => {
    date.value = item.dataset.date;
    for (const other of dateItems) {
      other.classList.toggle("is-selected", other === item);
      other.setAttribute("aria-pressed", String(other === item));
    }
    loadTimes();
  });
  service.addEventListener("change", loadTimes);
  master?.addEventListener("change", loadTimes);
  nextButton?.addEventListener("click", () => {
    if (!chosenTime()) return;
    contacts.hidden = contacts.disabled = false;
    nextButton.hidden = true;
    submit.hidden = false;
    updateSummary();
    contacts.querySelector("input").focus();
  });
  loadTimes();
})();
