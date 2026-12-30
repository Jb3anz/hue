(() => {
  const stream = document.getElementById("chat-stream");
  const input = document.getElementById("prompt-input");
  const statusPill = document.getElementById("status-pill");
  const statusText = document.getElementById("status-text");
  const vramPill = document.getElementById("vram-pill");
  const voiceLabel = document.getElementById("voice-label");
  const progWrap = document.getElementById("progress-wrap");
  const progStage = document.getElementById("progress-stage");
  const progPct = document.getElementById("progress-pct");
  const progFill = document.getElementById("progress-fill");
  const meterFill = document.getElementById("meter-fill");
  const meterThresh = document.getElementById("meter-thresh");
  const btnCtrl = document.getElementById("btn-ctrl");
  const btnWeb = document.getElementById("btn-web");
  const btnBrain = document.getElementById("btn-brain");
  const btnMem = document.getElementById("btn-memories");
  const btnPin = document.getElementById("btn-pin");
  const btnOg = document.getElementById("btn-og");
  const btnTalk = document.getElementById("btn-talk");
  const btnMic = document.getElementById("btn-mic");
  const logDrawer = document.getElementById("log-drawer");
  const logLines = document.getElementById("log-lines");

  let activeHue = null;

  function scrollBottom(el) {
    el.scrollTop = el.scrollHeight;
  }

  function formatTime() {
    const d = new Date();
    return d.toTimeString().slice(0, 5);
  }

  function updateVram(v) {
    if (!v) return;
    vramPill.textContent = `VRAM ${v.used_mb}/${v.total_mb} MiB (${v.pct}%)`;
  }

  function updateMeter(m) {
    if (!m || !meterFill || !meterThresh) return;
    const scale = 0.14;
    const rms = Number(m.rms || 0);
    const thr = Number(m.thresh || 0.02);
    const pct = Math.max(0, Math.min(100, (rms / scale) * 100));
    const thrPct = Math.max(0, Math.min(99, (thr / scale) * 100));
    meterFill.style.width = `${pct.toFixed(1)}%`;
    meterFill.style.background = rms > 0.095 ? "var(--red)" : (rms > thr ? "var(--green)" : "var(--cyan)");
    meterThresh.style.left = `${thrPct.toFixed(1)}%`;
  }

  function setStatus(state) {
    const s = String(state || "ready").toLowerCase();
    statusText.textContent = s.toUpperCase();
    statusPill.className = `pill pill-${s}`;
  }

  function setProgress(data) {
    if (!data || !data.active) {
      progWrap.classList.add("hidden");
      progFill.classList.remove("indeterminate");
      return;
    }
    progWrap.classList.remove("hidden");
    progStage.textContent = data.stage || "Loading...";
    if (data.indeterminate || data.pct == null) {
      progPct.textContent = data.elapsed ? `${data.elapsed}s` : "...";
      progFill.classList.add("indeterminate");
    } else {
      const pct = Math.max(0, Math.min(100, Number(data.pct)));
      progFill.classList.remove("indeterminate");
      progFill.style.width = `${pct}%`;
      progPct.textContent = `${Math.round(pct)}%` + (data.elapsed ? ` · ${data.elapsed}s` : "");
    }
  }

  function addChip(text) {
    const el = document.createElement("div");
    let cls = "";
    if (text.startsWith("Error:")) cls = "error";
    else if (text.startsWith("Learned:") || text.startsWith("Timer done:") || text.startsWith("Barge-in")) cls = "warn";
    else if (text.startsWith("Tool:") || text.startsWith("Captured") || text.startsWith("Brain set")) cls = "info";
    el.className = `sys-chip ${cls}`;
    el.textContent = text;
    stream.appendChild(el);
    scrollBottom(stream);
  }

  function addUserBubble(text) {
    const row = document.createElement("div");
    row.className = "row row-user";
    row.innerHTML = `<article class="bubble bubble-user">
      <div class="bubble-hdr"><span class="who">You</span><span class="ts">${formatTime()}</span></div>
      <div class="bubble-body"></div>
    </article>`;
    row.querySelector(".bubble-body").textContent = text;
    stream.appendChild(row);
    scrollBottom(stream);
  }

  function startHueBubble() {
    const row = document.createElement("div");
    row.className = "row row-hue";
    row.innerHTML = `<article class="bubble bubble-hue">
      <div class="bubble-hdr">
        <span class="who">H.U.E.</span>
        <span class="ts">${formatTime()}</span>
        <div class="bubble-actions">
          <button class="mini-link" data-copy>Copy</button>
          <button class="mini-link" data-replay>Replay</button>
          <button class="mini-link" data-read>Read aloud</button>
        </div>
      </div>
      <div class="bubble-body thinking">Thinking...</div>
    </article>`;
    stream.appendChild(row);
    activeHue = { row, body: row.querySelector(".bubble-body"), text: "", thinking: true };
    scrollBottom(stream);
  }

  function appendHueToken(piece) {
    if (!activeHue) startHueBubble();
    if (activeHue.thinking) {
      activeHue.thinking = false;
      activeHue.body.classList.remove("thinking");
    }
    activeHue.text += piece;
    activeHue.body.textContent = activeHue.text;
    scrollBottom(stream);
  }

  function finishHueBubble(info) {
    if (!activeHue) return;
    const text = String((info && info.text) || activeHue.text || "").trim();
    if (!text) {
      activeHue.row.remove();
      activeHue = null;
      return;
    }
    activeHue.body.classList.remove("thinking");
    activeHue.body.textContent = text + (info && info.stopped ? "  [stopped]" : "");
    activeHue = null;
    scrollBottom(stream);
  }

  function appendLog(entry) {
    if (!entry) return;
    const div = document.createElement("div");
    div.className = `log-line lvl-${String(entry.level || "info").toLowerCase()}`;
    div.innerHTML = `<span class="log-ts"></span> <span class="log-lvl"></span> <span class="log-tag"></span> <span class="log-msg"></span>`;
    div.querySelector(".log-ts").textContent = `[${entry.ts}]`;
    div.querySelector(".log-lvl").textContent = entry.level;
    div.querySelector(".log-tag").textContent = `|${entry.tag}|`;
    div.querySelector(".log-msg").textContent = entry.msg;
    logLines.appendChild(div);
    while (logLines.children.length > 260) logLines.firstChild.remove();
    scrollBottom(logLines);
  }

  function syncState(st) {
    if (!st) return;
    if (typeof st.control_on === "boolean") {
      btnCtrl.textContent = `Control: ${st.control_on ? "ON" : "OFF"}`;
      btnCtrl.classList.toggle("active-amber", st.control_on);
    }
    if (typeof st.web_on === "boolean") {
      btnWeb.textContent = `Web: ${st.web_on ? "ON" : "OFF"}`;
      btnWeb.classList.toggle("active-green", st.web_on);
    }
    if (st.brain_short) {
      btnBrain.textContent = `Brain: ${st.brain_short}`;
      btnBrain.classList.toggle("active-green", st.brain_short === "35b");
      btnBrain.classList.toggle("active-cyan", st.brain_short === "9b");
    }
    if (st.memories_label && btnMem) {
      btnMem.textContent = st.memories_label;
    }
    if (typeof st.pinned === "boolean" && btnPin) {
      btnPin.textContent = st.pinned ? "Pinned" : "Pin";
      btnPin.classList.toggle("active-cyan", st.pinned);
    }
    if (typeof st.og_visible === "boolean" && btnOg) {
      btnOg.classList.toggle("active-cyan", st.og_visible);
    }
    if (typeof st.talking === "boolean" && btnTalk) {
      btnTalk.textContent = st.talking ? "Done" : "Talk";
      btnTalk.classList.toggle("active-red", st.talking);
    }
    if (st.mic_mode && btnMic) {
      btnMic.classList.remove("active-green", "active-cyan", "btn-muted");
      if (st.mic_mode === "handsfree") {
        btnMic.textContent = "Hands-free";
        btnMic.classList.add("active-green");
      } else if (st.mic_mode === "wake") {
        btnMic.textContent = "Wake: Hey Hue";
        btnMic.classList.add("active-cyan");
      } else {
        btnMic.textContent = "Mic: OFF";
        btnMic.classList.add("btn-muted");
      }
    }
    if (st.voice_label) voiceLabel.textContent = st.voice_label;
    if (st.vram) updateVram(st.vram);
    if (st.meter) updateMeter(st.meter);
  }

  async function post(path, body = {}) {
    try {
      await fetch(path, {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify(body),
      });
    } catch (e) {
      addChip(`Error: Web UI lost connection to H.U.E. (${e.message})`);
    }
  }

  function sendPrompt() {
    const text = input.value.trim();
    if (!text) return;
    input.value = "";
    post("/api/send", { text });
  }

  stream.addEventListener("click", (e) => {
    const copyBtn = e.target.closest("[data-copy]");
    if (copyBtn) {
      const txt = copyBtn.closest(".bubble").querySelector(".bubble-body").textContent;
      navigator.clipboard?.writeText(txt);
      copyBtn.textContent = "Copied";
      setTimeout(() => { copyBtn.textContent = "Copy"; }, 1000);
    }
    const replayBtn = e.target.closest("[data-replay]");
    if (replayBtn) {
      const txt = replayBtn.closest(".bubble").querySelector(".bubble-body").textContent;
      post("/api/replay", { text: txt });
    }
    const readBtn = e.target.closest("[data-read]");
    if (readBtn) {
      const txt = readBtn.closest(".bubble").querySelector(".bubble-body").textContent;
      const clean = txt.replace(/\s*\[stopped\]\s*$/, "").trim();
      readBtn.textContent = "Reading…";
      post("/api/read", { text: clean });
      setTimeout(() => { readBtn.textContent = "Read aloud"; }, 1200);
    }
  });

  // Panel openers (Memories, Docs, View, Voice)
  document.querySelectorAll("[data-open]").forEach((btn) => {
    btn.addEventListener("click", () => post("/api/open", { panel: btn.dataset.open }));
  });

  document.getElementById("btn-send").addEventListener("click", sendPrompt);
  document.getElementById("btn-stop").addEventListener("click", () => post("/api/stop"));
  document.getElementById("btn-clear").addEventListener("click", () => post("/api/clear"));
  btnTalk.addEventListener("click", () => post("/api/toggle", { target: "talk" }));
  btnMic.addEventListener("click", () => post("/api/toggle", { target: "mic" }));
  document.getElementById("btn-screen").addEventListener("click", () => {
    const text = input.value.trim();
    input.value = "";
    post("/api/screen", { text });
  });
  document.getElementById("btn-cam").addEventListener("click", () => {
    const text = input.value.trim();
    input.value = "";
    post("/api/cam", { text });
  });
  document.getElementById("btn-research").addEventListener("click", () => {
    const text = input.value.trim();
    if (!text) {
      addChip("Type a topic in the box first, then click Research (Ctrl+R).");
      return;
    }
    input.value = "";
    post("/api/send", { text: `deep research ${text}` });
  });
  btnCtrl.addEventListener("click", () => post("/api/toggle", { target: "control" }));
  btnWeb.addEventListener("click", () => post("/api/toggle", { target: "web" }));
  btnBrain.addEventListener("click", () => post("/api/toggle", { target: "brain" }));
  document.getElementById("btn-mini").addEventListener("click", () => post("/api/toggle", { target: "mini" }));
  btnPin.addEventListener("click", () => post("/api/toggle", { target: "pin" }));
  btnOg.addEventListener("click", () => post("/api/toggle", { target: "og" }));
  document.getElementById("btn-logs").addEventListener("click", () => {
    logDrawer.classList.toggle("hidden");
    scrollBottom(logLines);
  });
  document.getElementById("btn-close-logs").addEventListener("click", () => logDrawer.classList.add("hidden"));

  // Keyboard shortcuts matching OG H.U.E. Assistant
  document.addEventListener("keydown", (e) => {
    if (e.key === "Escape") {
      post("/api/stop");
    } else if (e.ctrlKey && !e.shiftKey && e.key.toLowerCase() === "l") {
      e.preventDefault(); post("/api/clear");
    } else if (e.ctrlKey && !e.shiftKey && e.key.toLowerCase() === "m") {
      e.preventDefault(); post("/api/toggle", { target: "talk" });
    } else if (e.ctrlKey && !e.shiftKey && e.key.toLowerCase() === "h") {
      e.preventDefault(); post("/api/toggle", { target: "mic" });
    } else if (e.ctrlKey && !e.shiftKey && e.key.toLowerCase() === "s") {
      e.preventDefault(); document.getElementById("btn-screen").click();
    } else if (e.ctrlKey && !e.shiftKey && e.key.toLowerCase() === "w") {
      e.preventDefault(); document.getElementById("btn-cam").click();
    } else if (e.ctrlKey && !e.shiftKey && e.key.toLowerCase() === "r") {
      e.preventDefault(); document.getElementById("btn-research").click();
    } else if (e.ctrlKey && !e.shiftKey && e.key.toLowerCase() === "p") {
      e.preventDefault(); post("/api/toggle", { target: "pin" });
    }
  });

  input.addEventListener("keydown", (e) => {
    if (e.key === "Enter" && !e.shiftKey) {
      e.preventDefault();
      sendPrompt();
    }
  });

  if (window.HUE_INITIAL) {
    setStatus(window.HUE_INITIAL.status);
    updateVram(window.HUE_INITIAL.vram);
    syncState({
      memories_label: window.HUE_INITIAL.memoriesLabel,
      pinned: window.HUE_INITIAL.pinned,
      mic_mode: window.HUE_INITIAL.micMode,
      talking: window.HUE_INITIAL.talking,
    });
  }
  scrollBottom(stream);

  const es = new EventSource("/api/events");
  es.onmessage = (ev) => {
    let msg;
    try { msg = JSON.parse(ev.data); } catch { return; }
    switch (msg.type) {
      case "status": setStatus(msg.data); break;
      case "state": syncState(msg.data); break;
      case "meter": updateMeter(msg.data); break;
      case "progress": setProgress(msg.data); break;
      case "chip": addChip(msg.data); break;
      case "user_msg": addUserBubble(msg.data); break;
      case "hue_start": startHueBubble(); break;
      case "hue_token": appendHueToken(msg.data); break;
      case "hue_done": finishHueBubble(msg.data); break;
      case "clear":
        stream.innerHTML = "";
        activeHue = null;
        addChip("Chat cleared — memories, notes, and timers kept intact.");
        break;
      case "log": appendLog(msg.data); break;
    }
  };
  es.onerror = () => setStatus("error");
})();
