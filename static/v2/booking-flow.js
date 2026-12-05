(() => {
  const flow = document.querySelector("[data-booking-flow]");
  if (!flow) return;

  const find = (selector) => flow.querySelector(selector);
  const translate = (text) => window.SafeOrbitI18N?.translate(text) ?? text;
  const rail = find("[data-date-rail]");
  const dateItems = [...flow.querySelectorAll("[data-date]")];
  const arrows = [...flow.querySelectorAll("[data-date-scroll]")];
  const month = find("[data-booking-month]");
  const market = flow.dataset.mode === "market";
  const retail = flow.dataset.mode === "retail";
  const form = find(market ? ".visit-confirm" : "#bookingForm");
  const login = find("[data-login-form]");
  const grid = find("[data-time-grid]");
  const periods = [...flow.querySelectorAll("[data-period]")];
  const status = find("[data-time-status]");
  const serviceList = find("[data-service-list]");
  const template = find("[data-service-template]");
  const add = find("[data-add-service]");
  const fixedIds = find("[data-fixed-ids]");
  const master = find("[data-booking-master]");
  const day = find("[data-booking-day]");
  const contacts = find("[data-contacts]");
  const next = find("[data-continue]");
  const submit = form?.querySelector('button[type="submit"]');
  const voucher = form?.elements.voucher_id;
  const summary = find("[data-summary]");
  const summaryDuration = find("[data-summary-duration]");
  const summaryTime = find("[data-summary-time]");
  const summaryPrice = find("[data-summary-price]");
  const summaryName = find("[data-summary-name]");
  const summaryMaster = find("[data-summary-master]");
  const footerPrice = find("[data-footer-price]");
  const total = find("[data-total]");
  const fixedDuration = fixedIds ? Number(summaryDuration.textContent) : null;
  let request;
  let timeMessage = "";
  let isLoading = false;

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
    updateDates();
  }

  const messages = {
    success: "Ваш запис успішно створено!",
    taken: "На жаль, цей час вже зайнятий. Оберіть інший.",
    past_time: "Цей час вже минув. Оберіть інший.",
    blocked: "Бронювання для вашого номера тимчасово недоступне.",
  };
  const msg = messages[new URLSearchParams(location.search).get("msg")];
  if (msg) {
    const notice = find("[data-booking-notice]");
    notice.hidden = false;
    notice.textContent = translate(msg);
  }
  if (!form) return;

  const selects = () => [...flow.querySelectorAll("[data-booking-service]")];
  const options = () => selects().map((select) => select.selectedOptions[0]).filter((option) => option?.value);
  const serviceIds = () => fixedIds?.value.split(",") ?? options().map((option) => option.value);
  const rows = () => [...grid.querySelectorAll(".visit-time")];
  const chosenTime = () => grid.querySelector("input:checked")?.value || "";
  const periodOf = (time) => Number(time.slice(0, 2)) < 12 ? "morning" : Number(time.slice(0, 2)) < 17 ? "afternoon" : "evening";
  const money = (value) => new Intl.NumberFormat(document.documentElement.lang || "uk", {maximumFractionDigits: 2}).format(value);

  function updateMaster(ids) {
    if (!master?.options) return;
    for (const option of master.options) {
      const offered = (option.dataset.services || "").split(",");
      option.disabled = Boolean(option.value) && !ids.every((id) => offered.includes(id));
    }
    if (master.selectedOptions[0]?.disabled) master.value = "";
  }

  function updateSummary() {
    const selected = options();
    const length = fixedDuration ?? selected.reduce((minutes, option) => minutes + Number(option.dataset.duration), 0);
    const start = chosenTime();
    if (!fixedIds) {
      summary.hidden = !selected.length;
      total.hidden = !selected.length;
      summaryName.textContent = selected.map((option) => option.textContent).join(" + ");
      const cents = selected.reduce((sum, option) => sum + Math.round(Number(option.dataset.price) * 100), 0);
      summaryPrice.textContent = money(cents / 100);
      summaryDuration.textContent = length;
    }
    if (summaryMaster && master?.options) {
      summaryMaster.textContent = master.value ? master.selectedOptions[0].textContent : translate("Будь-який майстер");
    }
    if (start) {
      const [hour, minute] = start.split(":").map(Number);
      const end = hour * 60 + minute + length;
      summaryTime.textContent = start + " – " + String(Math.floor(end / 60) % 24).padStart(2, "0") + ":" + String(end % 60).padStart(2, "0");
    } else {
      summaryTime.textContent = "";
    }
    const discounted = voucher?.selectedOptions[0]?.dataset.cost;
    footerPrice.textContent = discounted === undefined ? summaryPrice.textContent : money(Number(discounted));
    if (next) next.disabled = !start || isLoading;
    submit.disabled = !start || isLoading || Boolean(contacts?.disabled);
  }

  function updateChoices() {
    const ids = serviceIds();
    for (const select of selects()) {
      for (const option of select.options) {
        option.disabled = !!option.value && option.value !== select.value && ids.includes(option.value);
      }
    }
    if (add) {
      add.disabled = !ids.length || ids.length !== selects().length || ids.length >= 20
        || [...selects()[0].options].filter((option) => option.value).length <= ids.length;
    }
    if (!retail) updateMaster(ids);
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
    const available = new Set(rows().map((row) => periodOf(row.querySelector("input").value)));
    for (const button of periods) button.disabled = !available.has(button.dataset.period);
    find("[data-periods]").hidden = !available.size;
    timeMessage = message;
    status.hidden = !message;
    status.textContent = translate(message);
    const selected = chosenTime();
    showPeriod(selected ? periodOf(selected) : available.values().next().value);
  }

  function renderTimes(times, message, preferred = "") {
    const fragment = document.createDocumentFragment();
    for (const time of times) {
      const label = document.createElement("label");
      label.className = "visit-time";
      const choice = document.createElement("input");
      choice.type = "radio";
      choice.name = market ? "hour" : "time";
      choice.value = time;
      choice.required = true;
      choice.checked = time === preferred;
      const text = document.createElement("span");
      text.textContent = time;
      label.append(choice, text);
      fragment.append(label);
    }
    grid.replaceChildren(fragment);
    updatePeriods(message);
  }

  function enableDates(open) {
    const available = new Set(open);
    for (const item of dateItems) item.disabled = !available.has(item.dataset.date);
  }

  function updateWallet(items, preferred) {
    if (!voucher) return;
    voucher.replaceChildren(voucher.options[0]);
    for (const item of items) {
      const option = new Option(item.title + " · " + money(item.price) + " " + translate("грн"), item.id);
      option.dataset.cost = item.price;
      voucher.add(option);
    }
    if (items.some((item) => String(item.id) === preferred)) voucher.value = preferred;
    voucher.closest("[data-wallet]").hidden = !items.length;
  }

  function syncForm() {
    const postDate = find("[data-post-date]");
    const postServices = find("[data-post-services]");
    const postMaster = find("[data-post-master]");
    if (postDate) postDate.value = day.value;
    if (postServices) postServices.value = serviceIds().join(",");
    if (postMaster) postMaster.value = master?.value || "0";
    if (login) {
      const query = new URLSearchParams({
        book: "1", service_ids: serviceIds().join(","), master_id: master?.value || "0",
        day: day.value, hour: chosenTime(),
      });
      login.elements.next.value = flow.dataset.bookingPath + "?" + query;
    }
  }

  async function loadTimes({preserve = false} = {}) {
    request?.abort();
    const preferred = preserve ? chosenTime() : "";
    const voucherId = voucher?.value;
    if (contacts) {
      contacts.hidden = contacts.disabled = true;
      next.hidden = false;
      submit.hidden = true;
    }
    updateChoices();
    syncForm();
    updateWallet([], "");
    enableDates([]);
    if (find("[data-await-selection]")) find("[data-await-selection]").hidden = false;
    const ids = serviceIds();
    if (!ids.length || (!fixedIds && ids.length !== selects().length)) {
      isLoading = false;
      renderTimes([], "Спочатку оберіть послугу");
      return;
    }
    if (!fixedIds && options().reduce((sum, item) => sum + Number(item.dataset.duration), 0) > 720) {
      isLoading = false;
      renderTimes([], "Оберіть коротший набір послуг.");
      return;
    }
    if (retail) {
      const times = Array.from({length: 22}, (_, index) => String(9 + Math.floor(index / 2)).padStart(2, "0") + (index % 2 ? ":30" : ":00"));
      isLoading = false;
      enableDates(dateItems.map((item) => item.dataset.date));
      renderTimes(times, "", preferred);
      return;
    }
    const active = new AbortController();
    request = active;
    isLoading = true;
    const query = new URLSearchParams({day: day.value, service_ids: ids.join(",")});
    if (master?.value) query.set("master_id", master.value);
    renderTimes([], "Перевіряємо вільний час…");
    try {
      const response = await fetch(flow.dataset.slotsUrl + "?" + query, {signal: active.signal, cache: "no-store"});
      if (!response.ok) throw new Error("Availability request failed");
      const {times, dates, wallet = []} = await response.json();
      if (active.signal.aborted) return;
      isLoading = false;
      enableDates(dates);
      updateWallet(wallet, voucherId);
      const message = dates.length
        ? "На цей день вільного часу немає. Оберіть іншу дату."
        : "Для обраних послуг немає вільних дат. Змініть послуги або майстра.";
      renderTimes(times, times.length ? "" : message, preferred);
    } catch {
      if (active.signal.aborted) return;
      isLoading = false;
      renderTimes([], "Не вдалося перевірити час. Змініть вибір або оновіть сторінку.");
    }
  }

  for (const button of periods) button.addEventListener("click", () => showPeriod(button.dataset.period));
  grid.addEventListener("change", updateSummary);
  voucher?.addEventListener("change", updateSummary);
  master?.addEventListener("change", () => loadTimes());
  serviceList?.addEventListener("change", () => loadTimes());
  serviceList?.addEventListener("click", (event) => {
    const button = event.target.closest("[data-remove-service]");
    if (!button) return;
    button.closest("[data-service-row]").remove();
    add.focus();
    loadTimes();
  });
  add?.addEventListener("click", () => {
    serviceList.append(template.content.cloneNode(true));
    loadTimes();
    selects().at(-1).focus();
  });
  for (const item of dateItems) item.addEventListener("click", () => {
    day.value = item.dataset.date;
    for (const other of dateItems) {
      other.classList.toggle("is-selected", other === item);
      other.setAttribute("aria-pressed", String(other === item));
    }
    loadTimes();
  });
  next?.addEventListener("click", () => {
    if (!chosenTime()) return;
    contacts.hidden = contacts.disabled = false;
    next.hidden = true;
    submit.hidden = false;
    updateSummary();
    contacts.querySelector("input").focus();
  });
  form.addEventListener("submit", (event) => {
    if (!chosenTime() || isLoading) {
      event.preventDefault();
      return;
    }
    syncForm();
    if (login) grid.querySelector("input:checked").disabled = true;
  });
  window.addEventListener("safeorbit:language-changed", () => {
    updateDates();
    status.textContent = translate(timeMessage);
    updateSummary();
  });
  loadTimes({preserve: true});
})();
