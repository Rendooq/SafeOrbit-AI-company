(() => {
  const tool = document.getElementById("salon-cost-tool");
  if (!tool) return;

  const form = document.getElementById("salon-cost-form");
  const resultHeading = document.getElementById("cost-result-title");
  const summary = document.getElementById("salon-cost-summary");
  const empty = document.getElementById("salon-cost-empty");
  const unreachable = document.getElementById("salon-cost-unreachable");
  const sample = { price: 800, materials: 80, commission: 40, visits: 60, fixed: 15000 };
  const resultFields = Object.fromEntries(
    ["variable", "contribution", "break-even", "month"].map(key => [
      key, document.getElementById(`salon-cost-${key}`),
    ]),
  );

  function calculate() {
    if (!form.checkValidity()) return;

    const number = name => form.elements.namedItem(name).valueAsNumber;
    const price = Math.round(number("price") * 100);
    const materials = Math.round(number("materials") * 100);
    const commission = Math.round(number("commission") * 100);
    const fixed = Math.round(number("fixed") * 100);
    const visits = number("visits");
    const variable = materials + Math.round(price * commission / 10000);
    const contribution = price - variable;
    const breakEven = contribution < 0 || (contribution === 0 && fixed > 0)
      ? null
      : (fixed === 0 ? 0 : Math.ceil(fixed / contribution));
    const month = contribution * visits - fixed;

    const locale = document.documentElement.lang || "uk";
    const money = new Intl.NumberFormat(locale, { style: "currency", currency: "UAH" });
    const count = new Intl.NumberFormat(locale);
    resultFields.variable.textContent = money.format(variable / 100);
    resultFields.contribution.textContent = money.format(contribution / 100);
    resultFields["break-even"].textContent = breakEven === null ? "—" : count.format(breakEven);
    resultFields.month.textContent = money.format(month / 100);
    unreachable.hidden = breakEven !== null;
    summary.hidden = false;
    empty.hidden = true;
  }

  form.addEventListener("submit", event => {
    event.preventDefault();
    calculate();
    if (!summary.hidden) resultHeading.focus();
  });
  form.addEventListener("input", () => {
    if (form.checkValidity() && !summary.hidden) {
      calculate();
      return;
    }
    summary.hidden = true;
    empty.hidden = false;
  });
  document.getElementById("salon-cost-sample").addEventListener("click", () => {
    for (const [name, value] of Object.entries(sample)) {
      form.elements.namedItem(name).value = value;
    }
    calculate();
    if (!summary.hidden) resultHeading.focus();
  });
  window.addEventListener("safeorbit:language-changed", () => {
    if (!summary.hidden) calculate();
  });
  tool.hidden = false;
})();
