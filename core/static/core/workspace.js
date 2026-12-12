const scanning = document.querySelector("[data-scan]");
if (scanning) {
  const poll = async () => {
    try {
      const response = await fetch("/scan/status/", {cache:"no-store"});
      if (response.ok && !["queued", "running"].includes((await response.json()).state)) {
        window.location.reload();
        return;
      }
    } catch { /* A restarting worker can be checked again. */ }
    window.setTimeout(poll, 4500);
  };
  window.setTimeout(poll, 3500);
}
