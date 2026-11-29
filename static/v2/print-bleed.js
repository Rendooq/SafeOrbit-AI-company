(() => {
  const calculator = document.getElementById("print-bleed");
  const form = document.getElementById("print-bleed-form");
  const fields = ["print-width", "print-height", "print-margin"].map(id => document.getElementById(id));
  const result = document.getElementById("print-bleed-result");
  const unit = document.getElementById("print-bleed-unit");
  const error = document.getElementById("print-bleed-error");

  function updateSize() {
    const valid = fields.every(input => input.validity.valid && Number.isFinite(input.valueAsNumber));
    error.hidden = valid;
    unit.hidden = !valid;
    if (!valid) {
      result.value = "—";
      return;
    }

    const [width, height, bleed] = fields.map(input => input.valueAsNumber);
    const format = new Intl.NumberFormat(document.documentElement.lang, { maximumFractionDigits: 2 });
    result.value = `${format.format(width + 2 * bleed)} × ${format.format(height + 2 * bleed)}`;
  }

  form.addEventListener("submit", event => event.preventDefault());
  form.addEventListener("input", updateSize);
  window.addEventListener("safeorbit:language-changed", updateSize);
  updateSize();
  calculator.hidden = false;
})();
