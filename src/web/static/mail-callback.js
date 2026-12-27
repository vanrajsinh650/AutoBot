(async function () {
  "use strict";
  const query = new URLSearchParams(location.search);
  history.replaceState(null, "", location.pathname);
  const status = document.querySelector('[role="status"]');
  if (!query.get("code") || !query.get("state") || query.has("error")) {
    status.textContent = "Gmail was not connected. You can still check your inbox manually.";
    return;
  }
  try {
    const response = await fetch("/api/v1/mailbox/complete", {
      method: "POST", headers: {"Content-Type":"application/json"},
      body: JSON.stringify({code:query.get("code"), state:query.get("state")})
    });
    const result = await response.json();
    if (response.ok && result.connected) location.replace("/#mailbox");
    else status.textContent = result.error || "Please sign in and connect again.";
  } catch {
    status.textContent = "The connection could not be verified. Please try again.";
  }
})();
