(() => {
  const variants = document.getElementById("variants-container");
  const template = document.getElementById("inventory-variant");
  const add = document.querySelector("[data-add-variant]");
  if (!variants || !template || !add) return;

  function showRemoveButtons() {
    const buttons = variants.querySelectorAll("[data-remove-variant]");
    for (const button of buttons) button.hidden = buttons.length < 2;
  }

  add.hidden = false;
  add.addEventListener("click", () => {
    const row = template.content.cloneNode(true);
    const first = row.querySelector("input");
    variants.append(row);
    showRemoveButtons();
    first.focus();
  });
  variants.addEventListener("click", (event) => {
    const button = event.target.closest("[data-remove-variant]");
    if (!button || button.hidden) return;
    button.closest("[data-variant]").remove();
    showRemoveButtons();
    add.focus();
  });

  const photo = document.getElementById("product-photo");
  const filename = document.querySelector("[data-photo-name]");
  if (photo && filename) {
    photo.addEventListener("change", () => { filename.textContent = photo.files[0]?.name || ""; });
  }
})();
