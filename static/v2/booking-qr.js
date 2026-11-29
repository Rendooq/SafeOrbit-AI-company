const printBookingQr = document.getElementById("print-booking-qr");
if (printBookingQr) {
  printBookingQr.hidden = false;
  printBookingQr.addEventListener("click", () => window.print());
}
