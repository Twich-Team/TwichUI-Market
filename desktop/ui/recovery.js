/* Last-resort recovery. Loaded before app.js and independent of it, so it still works when the
   main window script fails or never finishes (a blank window). It only appears in the installed
   app, never in a browser preview, and never after the main window has drawn successfully. */
(() => {
  'use strict';
  const invoke = window.__TAURI__?.core?.invoke;
  const panel = document.getElementById('recovery');
  if (!invoke || !panel) return;
  const reason = document.getElementById('recovery-reason');
  const ask = document.getElementById('recovery-reset');
  const run = document.getElementById('recovery-confirm');
  const cancel = document.getElementById('recovery-cancel');
  let ready = false;
  const show = why => { if (ready) return; reason.textContent = why; panel.hidden = false; };
  window.addEventListener('error', () => show('The companion window hit an error while starting.'));
  window.addEventListener('unhandledrejection', () => show('The companion could not finish starting.'));
  const timer = window.setTimeout(() => show('The companion is taking longer than expected to start.'), 10000);
  // app.js calls this after every complete render.
  window.__companionReady = () => { ready = true; window.clearTimeout(timer); panel.hidden = true; };
  // app.js reports a failed first render here so the offer appears at once, not after the timer.
  window.__companionFailed = why => show(why);
  const choose = confirming => { ask.hidden = confirming; run.hidden = !confirming; cancel.hidden = !confirming; };
  ask.onclick = () => choose(true);
  cancel.onclick = () => choose(false);
  run.onclick = async () => {
    run.disabled = true;
    reason.textContent = 'Clearing saved data and restarting…';
    try { await invoke('reset_local_data'); }
    catch (error) { run.disabled = false; reason.textContent = String(error?.message || error); }
  };
})();
