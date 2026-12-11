"use strict";

// Reports the error alerts this interface shows, and its uncaught exceptions,
// to the runtime's alert ledger. An error response the server already recorded
// is not reported again. Reporting is silent: its own failure raises no alert,
// and a repeating alert is reported at most once per interval.
function createErrorAlertReporter({send, context = () => ({}), now = Date.now, interval = 60000, limit = 64}) {
  const reported = new Map();
  const NOISE = /^Script error\.?$|ResizeObserver loop/;
  const text = (value, length) => String(value ?? "").slice(0, length);
  function submit(source, alert) {
    try {
      const message = text(alert.message, 1000).trim();
      if (!message || NOISE.test(message)) return false;
      const key = [source, alert.error_class, message.replace(/[0-9a-f]{8}-[0-9a-f-]{27}|\d+/gi, "#")].join("|").slice(0, 400);
      const at = now(), last = reported.get(key);
      if (last !== undefined && at - last < interval) return false;
      reported.delete(key);
      if (reported.size >= limit) reported.delete(reported.keys().next().value);
      reported.set(key, at);
      const {threadId = null, page = ""} = context() || {};
      const details = Object.fromEntries(Object.entries({page: text(page, 200), ...alert.details})
        .filter(([, value]) => value !== undefined && value !== null && value !== ""));
      Promise.resolve(send({source, message, error_class: text(alert.error_class || "Error", 80),
        route: text(alert.route || page, 200), http_status: Number.isInteger(alert.http_status) ? alert.http_status : null,
        thread_id: typeof threadId === "string" && threadId ? threadId : null, details})).catch(() => {});
      return true;
    } catch { return false; }
  }
  const failure = (error, source) => {
    // Pairing and change-token refusals are gates, not failures; the server keeps none of them either.
    if (!error || error.alertRecorded || error.status === 401 || error.status === 403) return false;
    return submit(source, {message: error.message || String(error), error_class: error.name,
      route: error.path ? "/api/browser/" + error.path : "", http_status: error.status,
      details: {code: error.code, stack: text(error.stack, 1500)}});
  };
  return {
    // An error banner or dialog error the user saw.
    toast: error => failure(error, "client_toast"),
    // A window "error" event: an exception no handler caught.
    exception(event) {
      if (!event || !event.message) return false;
      return submit("client_exception", {message: event.message, error_class: event.error?.name || "Error",
        details: {file: text(event.filename, 200).split("/").pop().split("?")[0], line: event.lineno, column: event.colno,
          stack: text(event.error?.stack, 1500)}});
    },
    // A window "unhandledrejection" event. A cancelled request is not a failure.
    rejection(event) {
      const reason = event?.reason;
      if (reason == null || reason.name === "AbortError") return false;
      return failure(typeof reason === "object" ? reason : {message: String(reason), name: "UnhandledRejection"}, "client_exception");
    },
  };
}

if (typeof module !== "undefined") module.exports = createErrorAlertReporter;
