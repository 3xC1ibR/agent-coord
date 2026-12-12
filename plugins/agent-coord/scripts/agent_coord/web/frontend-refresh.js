"use strict";

function createFrontendRefresh({loadedVersion, storage, busy, showPrompt, reload}) {
  let pendingVersion = null;
  let reloading = false;

  function updatePrompt() {
    if (pendingVersion) showPrompt(true, busy());
  }

  function requestReload(version, automatic) {
    try {
      const key = "ribbon.frontendReload:" + version;
      const session = storage();
      if (automatic && session.getItem(key)) return false;
      session.setItem(key, "attempted");
    } catch {
      // Without storage, only a deliberate reload is safe against a stale cache.
      if (automatic) return false;
    }
    reloading = true;
    reload();
    return true;
  }

  return {
    observe(version) {
      if (!loadedVersion || !version || reloading) return;
      if (version === loadedVersion) {
        if (pendingVersion) showPrompt(false, false);
        pendingVersion = null;
        return;
      }
      // Once deferred, keep the user's control over when the page reloads.
      if (!pendingVersion && !busy() && requestReload(version, true)) return;
      pendingVersion = version;
      updatePrompt();
    },
    updatePrompt,
    reloadWhenReady() {
      if (!pendingVersion || reloading || busy()) return false;
      return requestReload(pendingVersion, false);
    },
  };
}

if (typeof module !== "undefined") module.exports = {createFrontendRefresh};
