(() => {
  const workspace = document.querySelector(".settings-workspace");
  if (!workspace) return;
  const translate = (text) => window.SafeOrbitI18N?.translate(text) ?? text;

  workspace.querySelector("[data-add-hours]")?.addEventListener("click", () => {
    const start = document.getElementById("wh_start").value;
    const end = document.getElementById("wh_end").value;
    if (!start || !end) return;
    const field = document.getElementById("working_hours_input");
    const days = document.getElementById("wh_days").value;
    field.value = [field.value.trim(), days + " " + start + "-" + end].filter(Boolean).join(", ");
  });

  workspace.addEventListener("submit", async (event) => {
    const form = event.target;
    if (form.dataset.confirm && !window.confirm(translate(form.dataset.confirm))) {
      event.preventDefault();
      return;
    }
    if (!form.matches("[data-settings-form]")) return;
    event.preventDefault();
    const submit = form.querySelector('button[type="submit"]');
    const feedback = form.querySelector("[data-settings-feedback]");
    submit.disabled = true;
    feedback.hidden = true;
    let ok = false;
    try {
      const response = await fetch(form.action, {method: "POST", body: new FormData(form)});
      const result = await response.json();
      ok = response.ok && result.ok === true;
    } catch {
      ok = false;
    } finally {
      submit.disabled = false;
      feedback.classList.toggle("is-error", !ok);
      feedback.textContent = translate(ok ? "Зміни збережено." : "Не вдалося зберегти зміни.");
      feedback.hidden = false;
    }
  });

  workspace.addEventListener("click", (event) => {
    const button = event.target.closest("button");
    if (!button) return;
    if (button.matches("[data-add-recipient]")) {
      const group = button.closest("[data-recipients]");
      const row = group.querySelector("template").content.cloneNode(true);
      const input = row.querySelector("input");
      group.querySelector("[data-recipient-list]").append(row);
      input.focus();
    }
    if (button.matches("[data-remove-recipient]")) {
      const group = button.closest("[data-recipients]");
      button.closest(".settings-recipient").remove();
      group.querySelector("[data-add-recipient]").focus();
    }
    if (button.dataset.masterAccount) {
      const [id, name] = JSON.parse(button.dataset.masterAccount);
      document.getElementById("accMasterId").value = id;
      document.getElementById("accMasterName").textContent = name;
      bootstrap.Modal.getOrCreateInstance(document.getElementById("createAccountModal")).show();
    }
    if (button.matches("[data-show-key],[data-copy-key]")) {
      const input = button.closest(".settings-key-value").querySelector("input");
      if (button.matches("[data-show-key]")) {
        window.toggleApiKeyVisibility(input.id, button);
        button.setAttribute("aria-label", translate(input.type === "password" ? "Показати ключ" : "Приховати ключ"));
      } else {
        window.copyApiKey(input.id);
        const visibilityButton = button.previousElementSibling;
        visibilityButton.querySelector("i").className = "fas fa-eye";
        visibilityButton.setAttribute("aria-label", translate("Показати ключ"));
        visibilityButton.title = translate("Показати ключ");
      }
    }
    if (button.dataset.keyHistory) openHistory(...JSON.parse(button.dataset.keyHistory));
  });

  async function openHistory(id, name) {
    const body = document.getElementById("apiKeyLogsTableBody");
    const showMessage = (message) => {
      body.replaceChildren();
      const cell = body.insertRow().insertCell();
      cell.colSpan = 5;
      cell.textContent = translate(message);
    };
    document.getElementById("logKeyName").textContent = name;
    bootstrap.Modal.getOrCreateInstance(document.getElementById("apiKeyLogsModal")).show();
    showMessage("Завантаження...");
    try {
      const response = await fetch("/admin/api/api-key-logs/" + id);
      if (!response.ok) throw new Error("Unable to load request history");
      const rows = await response.json();
      if (!rows.length) {
        showMessage("Історія запитів порожня");
        return;
      }
      body.replaceChildren();
      for (const log of rows) {
        const row = body.insertRow();
        for (const value of [log.time, log.method, log.endpoint, log.ip_address || "—", log.status_code]) {
          row.insertCell().textContent = value;
        }
      }
    } catch {
      showMessage("Помилка завантаження історії");
    }
  }
})();
