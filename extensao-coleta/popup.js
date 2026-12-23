const API_BASE = "http://127.0.0.1:8765";

const statusServerEl = document.getElementById("statusServer");
const queueCountEl = document.getElementById("queueCount");
const delaySecEl = document.getElementById("delaySec");
const forceRefreshEl = document.getElementById("forceRefresh");
const btnStart = document.getElementById("btnStart");
const btnStop = document.getElementById("btnStop");
const stateTextEl = document.getElementById("stateText");
const progressTextEl = document.getElementById("progressText");
const progressBarEl = document.getElementById("progressBar");
const logEl = document.getElementById("log");

async function refreshServerQueue() {
  try {
    const resp = await fetch(`${API_BASE}/api/extension/queue`, { cache: "no-store" });
    if (!resp.ok) throw new Error(`HTTP ${resp.status}`);
    const data = await resp.json();
    statusServerEl.textContent = "Conectado";
    statusServerEl.className = "ok";
    queueCountEl.textContent = `${data.total || 0} SKUs`;
  } catch (e) {
    statusServerEl.textContent = "Offline (abra iniciar_auditor.bat)";
    statusServerEl.className = "err";
    queueCountEl.textContent = "-";
  }
}

function renderState(st) {
  if (!st) return;
  const total = st.total || 0;
  const done = st.done || 0;
  const pct = total > 0 ? Math.min(100, Math.round((done / total) * 100)) : 0;
  progressTextEl.textContent = `${done}/${total}`;
  progressBarEl.style.width = `${pct}%`;

  if (st.running) {
    stateTextEl.textContent = st.message || "Coletando...";
    stateTextEl.className = "warn";
    btnStart.disabled = true;
    btnStop.style.display = "block";
  } else {
    stateTextEl.textContent = st.message || "Pronto.";
    stateTextEl.className = st.lastError ? "err" : (done > 0 && done === total ? "ok" : "muted");
    btnStart.disabled = false;
    btnStop.style.display = "none";
  }

  if (Array.isArray(st.logs) && st.logs.length > 0) {
    logEl.textContent = st.logs.slice(-40).join("\n");
    logEl.scrollTop = logEl.scrollHeight;
  }
}

btnStart.addEventListener("click", async () => {
  const delaySec = Math.max(1.5, parseFloat(delaySecEl.value) || 2.5);
  const forceRefresh = Boolean(forceRefreshEl.checked);
  chrome.runtime.sendMessage({ type: "START_COLLECTION", delaySec, forceRefresh });
});

btnStop.addEventListener("click", () => {
  chrome.runtime.sendMessage({ type: "STOP_COLLECTION" });
});

chrome.runtime.onMessage.addListener((msg) => {
  if (msg && msg.type === "STATE_UPDATE") {
    renderState(msg.state);
  }
});

chrome.runtime.sendMessage({ type: "GET_STATE" }, (res) => {
  if (res && res.state) renderState(res.state);
});

refreshServerQueue();
