const printBookingQr = document.getElementById("print-booking-qr");
if (printBookingQr) {
  printBookingQr.hidden = false;
  printBookingQr.addEventListener("click", () => window.print());
}

const bookingQrName = document.getElementById("booking-qr-name");
const bookingQrCardName = document.getElementById("booking-qr-card-name");

if (bookingQrName && bookingQrCardName) {
  const updateCardName = () => {
    const name = bookingQrName.value.trim();
    bookingQrCardName.textContent = name;
    bookingQrCardName.hidden = name === "";
  };
  bookingQrName.closest("label").hidden = false;
  bookingQrName.addEventListener("input", updateCardName);
  updateCardName();
}
