/* Kokoro TTS Lab WebUI — 无构建、无外部依赖、离线可用 */
(function () {
  "use strict";

  const $ = (sel, root = document) => root.querySelector(sel);
  const $$ = (sel, root = document) => Array.from(root.querySelectorAll(sel));

  const SAMPLES = {
    short: "你好，世界。今天天气真好呀！",
    numbers: "今天是2026年12月17日，气温26.5度，约有3个人在等车，票价是12.5元。",
    mixed: "这是 Kokoro TTS 的中英混读测试，API 版本 v1.1，支持 OpenAI 兼容接口。",
    long: "千里之行，始于足下。这是本地部署的中文语音合成测试，用来验证长文任务队列、进度轮询、多批切分和时间轴对齐。我们会继续读一段更长的文字，看看停顿、语速和语气在批次之间是否稳定。中文标点符号，比如逗号、句号、问号、感叹号，都应该被正确识别。2026年12月17日，天气晴朗，适合测试语音合成服务。",
  };
  const SAMPLE_LABELS = {
    short: "短句",
    numbers: "数字/标点",
    mixed: "中英混读",
    long: "长文",
  };
  const PRESET_VOICES = ["zf_043", "zf_075", "zf_088", "zf_021", "zf_094", "zm_009"];
  const RECOMMENDED = new Set(["zf_043", "zf_075"]);
  const FORMAT_EXT = { pcm: "wav", wav: "wav", mp3: "mp3", opus: "opus", aac: "aac", flac: "flac" };

  const state = {
    options: null,
    voices: [],
    health: null,
    metaLoading: false,
    blend: [],
    history: [],
    stream: null,
    batchSelected: new Set(),
    batchResults: [],
    batchAbort: null,
    batchAudio: null,
    currentJobId: null,
    jobTimer: null,
    ktv: { words: [], chars: [] },
  };

  // ---------- 基础工具 ----------

  function escapeHtml(value) {
    return String(value).replace(/[&<>"']/g, (c) => ({
      "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;",
    }[c]));
  }

  function apiKey() {
    return localStorage.getItem("kokoro_api_key") || "";
  }

  function apiHeaders(json = true) {
    const headers = {};
    if (json) headers["Content-Type"] = "application/json";
    const key = apiKey().trim();
    if (key) headers["Authorization"] = "Bearer " + key;
    return headers;
  }

  async function readError(res) {
    try {
      const data = await res.json();
      if (data && data.error) return data.error.message || JSON.stringify(data.error);
    } catch (_) { /* ignore */ }
    try { return await res.text(); } catch (_) { return "HTTP " + res.status; }
  }

  function fmtNum(value, digits = 2) {
    const n = Number(value);
    return Number.isFinite(n) ? n.toFixed(digits) : "-";
  }

  function fmtBytes(n) {
    if (!Number.isFinite(n)) return "-";
    if (n < 1024) return n + " B";
    if (n < 1024 * 1024) return (n / 1024).toFixed(1) + " KB";
    return (n / 1024 / 1024).toFixed(2) + " MB";
  }

  function downloadBlob(blob, filename) {
    const url = URL.createObjectURL(blob);
    const a = document.createElement("a");
    a.href = url;
    a.download = filename;
    document.body.appendChild(a);
    a.click();
    a.remove();
    setTimeout(() => URL.revokeObjectURL(url), 5000);
  }

  function pcmToWav(pcmBytes, sampleRate = 24000, channels = 1) {
    const dataLen = pcmBytes.byteLength;
    const buffer = new ArrayBuffer(44 + dataLen);
    const view = new DataView(buffer);
    const writeStr = (offset, text) => {
      for (let i = 0; i < text.length; i++) view.setUint8(offset + i, text.charCodeAt(i));
    };
    writeStr(0, "RIFF");
    view.setUint32(4, 36 + dataLen, true);
    writeStr(8, "WAVE");
    writeStr(12, "fmt ");
    view.setUint32(16, 16, true);
    view.setUint16(20, 1, true);
    view.setUint16(22, channels, true);
    view.setUint32(24, sampleRate, true);
    view.setUint32(28, sampleRate * channels * 2, true);
    view.setUint16(32, channels * 2, true);
    view.setUint16(34, 16, true);
    writeStr(36, "data");
    view.setUint32(40, dataLen, true);
    new Uint8Array(buffer, 44).set(pcmBytes);
    return new Blob([buffer], { type: "audio/wav" });
  }

  function playableBlob(bytes, format, contentType) {
    if (format === "pcm") return pcmToWav(bytes, state.options?.sample_rate || 24000);
    return new Blob([bytes], { type: contentType || "application/octet-stream" });
  }

  function base64ToBytes(b64) {
    const binary = atob(b64 || "");
    const bytes = new Uint8Array(binary.length);
    for (let i = 0; i < binary.length; i++) bytes[i] = binary.charCodeAt(i);
    return bytes;
  }

  // ---------- 选项读取 ----------

  function activeVoiceMode() {
    const checked = document.querySelector('input[name="voice-mode"]:checked');
    return checked ? checked.value : "single";
  }

  function getVoiceSpec() {
    if (activeVoiceMode() === "blend") {
      const parts = state.blend
        .filter((item) => item.voice && Number(item.weight) > 0)
        .map((item) => `${item.voice}:${item.weight}`);
      if (parts.length) return parts.join(",");
    }
    const single = $("#voice-single").value;
    return single || state.options?.default_voice || "";
  }

  function updateVoiceCurrent() {
    const spec = getVoiceSpec();
    const currentEl = $("#voice-current");
    if (currentEl) currentEl.textContent = spec || "(未选择)";
    const previewEl = $("#blend-preview");
    if (previewEl) {
      previewEl.textContent = activeVoiceMode() === "blend"
        ? (state.blend.length ? "混合表达式：" + spec : "还没有添加声线")
        : "";
    }
  }

  function getSpeed() {
    const value = parseFloat($("#speed-num").value);
    if (!Number.isFinite(value)) return state.options?.speed?.default || 1.0;
    return Math.min(2.0, Math.max(0.5, value));
  }

  function getCommonBody() {
    const chunkRaw = parseInt($("#chunk").value, 10);
    const chunk = Number.isFinite(chunkRaw) && chunkRaw > 0 ? Math.min(510, chunkRaw) : 0;
    return {
      voice: getVoiceSpec(),
      speed: getSpeed(),
      continuous: $("#continuous").checked,
      sentence_pause: Number.isFinite(parseFloat($("#sentence-pause").value)) ? parseFloat($("#sentence-pause").value) : 0.25,
      clause_pause: Number.isFinite(parseFloat($("#clause-pause").value)) ? parseFloat($("#clause-pause").value) : 0.1,
      trim: $("#trim").checked,
      uniform_style: $("#uniform-style").checked,
      chunk,
    };
  }

  // ---------- 文本与示例 ----------

  function updateCounts() {
    const limits = state.options?.limits || {};
    const items = [
      ["#text-single", "#single-count", limits.sync_chars || 1000, "sync"],
      ["#text-timings", "#timings-count", limits.sync_chars || 1000, "sync"],
      ["#text-jobs", "#jobs-count", limits.job_chars || 100000, "job"],
      ["#text-batch", "#batch-count-text", limits.sync_chars || 1000, "sync"],
    ];
    for (const [textSel, countSel, limit, kind] of items) {
      const el = $(textSel);
      const counter = $(countSel);
      if (!el || !counter) continue;
      const length = el.value.length;
      let text = `${length} 字`;
      if (length > limit) text += `（超过${kind === "job" ? "任务" : "同步"}上限 ${limit}，将失败）`;
      else if (kind === "sync" && length > 1000) text += "（长文请用任务）";
      counter.textContent = text;
      counter.style.color = length > limit ? "var(--danger)" : "";
    }
  }

  function initSamples() {
    for (const box of $$(".sample-chips[data-target]")) {
      const target = $("#" + box.dataset.target);
      for (const key of Object.keys(SAMPLES)) {
        const btn = document.createElement("button");
        btn.type = "button";
        btn.textContent = SAMPLE_LABELS[key];
        btn.addEventListener("click", () => {
          target.value = SAMPLES[key];
          target.dispatchEvent(new Event("input", { bubbles: true }));
        });
        box.appendChild(btn);
      }
    }
    for (const sel of ["#text-single", "#text-timings", "#text-jobs", "#text-batch"]) {
      const el = $(sel);
      if (el) el.addEventListener("input", updateCounts);
    }
    updateCounts();
  }

  // ---------- 声线 UI ----------

  function filteredVoices() {
    const q = ($("#voice-search").value || "").trim().toLowerCase();
    const filter = $("#voice-gender").value;
    return state.voices.filter((v) => {
      if (q && !v.id.toLowerCase().includes(q)) return false;
      if (!filter) return true;
      if (filter === "zh-CN" || filter === "en-US") return v.language === filter;
      return v.gender === filter;
    });
  }

  function renderVoiceSelect() {
    const sel = $("#voice-single");
    const previous = sel.value || state.options?.default_voice || state.voices[0]?.id || "";
    const list = filteredVoices();
    sel.innerHTML = list.map((v) => {
      const gender = v.gender === "Female" ? "女" : v.gender === "Male" ? "男" : "?";
      const mark = RECOMMENDED.has(v.id) ? " ★" : "";
      return `<option value="${escapeHtml(v.id)}">${escapeHtml(v.id)} · ${gender} · ${escapeHtml(v.language || "")}${mark}</option>`;
    }).join("");
    if (list.some((v) => v.id === previous)) sel.value = previous;
    else if (list.length) sel.value = list[0].id;
    updateVoiceCurrent();
  }

  function renderPresets() {
    const box = $("#voice-presets");
    box.innerHTML = "";
    for (const voice of PRESET_VOICES) {
      if (state.voices.length && !state.voices.some((v) => v.id === voice)) continue;
      const btn = document.createElement("button");
      btn.type = "button";
      btn.className = "btn tiny";
      btn.textContent = voice;
      btn.addEventListener("click", () => {
        const radio = document.querySelector('input[name="voice-mode"][value="single"]');
        radio.checked = true;
        toggleVoicePanels();
        if (state.voices.some((v) => v.id === voice)) {
          $("#voice-search").value = "";
          $("#voice-gender").value = "";
          renderVoiceSelect();
          $("#voice-single").value = voice;
          updateVoiceCurrent();
        }
      });
      box.appendChild(btn);
    }
  }

  function renderBlendList() {
    const list = $("#blend-list");
    list.innerHTML = "";
    state.blend.forEach((item, index) => {
      const row = document.createElement("div");
      row.className = "blend-row";
      const name = document.createElement("span");
      name.textContent = item.voice;
      const weight = document.createElement("input");
      weight.type = "number";
      weight.min = "1";
      weight.step = "1";
      weight.value = item.weight;
      weight.addEventListener("input", () => {
        item.weight = Math.max(0, parseFloat(weight.value) || 0);
        updateVoiceCurrent();
      });
      const remove = document.createElement("button");
      remove.type = "button";
      remove.className = "btn small remove";
      remove.textContent = "×";
      remove.title = "移除";
      remove.addEventListener("click", () => {
        state.blend.splice(index, 1);
        renderBlendList();
      });
      row.append(name, weight, remove);
      list.appendChild(row);
    });
    updateVoiceCurrent();
  }

  function renderBlendSelect() {
    const sel = $("#blend-add-select");
    const current = sel.value;
    sel.innerHTML = state.voices.map((v) => `<option value="${escapeHtml(v.id)}">${escapeHtml(v.id)}</option>`).join("");
    if (state.voices.some((v) => v.id === current)) sel.value = current;
    else if (state.options?.default_voice && state.voices.some((v) => v.id === state.options.default_voice)) sel.value = state.options.default_voice;
  }

  function toggleVoicePanels() {
    const blend = activeVoiceMode() === "blend";
    $("#voice-single-panel").hidden = blend;
    $("#voice-blend-panel").hidden = !blend;
    updateVoiceCurrent();
  }

  function initVoiceUI() {
    for (const radio of $$('input[name="voice-mode"]')) {
      radio.addEventListener("change", toggleVoicePanels);
    }
    $("#voice-search").addEventListener("input", renderVoiceSelect);
    $("#voice-gender").addEventListener("change", renderVoiceSelect);
    $("#voice-single").addEventListener("change", updateVoiceCurrent);
    $("#blend-add-btn").addEventListener("click", () => {
      const voice = $("#blend-add-select").value;
      if (!voice) return;
      if (state.blend.some((item) => item.voice === voice)) {
        updateVoiceCurrent();
        return;
      }
      state.blend.push({ voice, weight: 100 });
      renderBlendList();
    });
  }

  // ---------- 元数据 ----------

  async function loadMeta() {
    if (state.metaLoading) return;
    state.metaLoading = true;
    try {
      const [optRes, voiceRes] = await Promise.all([
        fetch("/v1/audio/options"),
        fetch("/v1/audio/voices"),
      ]);
      if (!optRes.ok) throw new Error(await readError(optRes));
      if (!voiceRes.ok) throw new Error(await readError(voiceRes));
      const options = await optRes.json();
      const voiceData = await voiceRes.json();
      state.options = options;
      state.voices = voiceData.data || [];

      // 速度默认值
      const firstInit = !state.metaInitialized;
      const defaultSpeed = options.speed?.default ?? 1.0;
      $("#speed-range").min = options.speed?.min ?? 0.5;
      $("#speed-range").max = options.speed?.max ?? 2.0;
      $("#speed-num").min = options.speed?.min ?? 0.5;
      $("#speed-num").max = options.speed?.max ?? 2.0;
      if (firstInit) {
        $("#speed-range").value = defaultSpeed;
        $("#speed-num").value = defaultSpeed;
        $("#speed-label").textContent = Number(defaultSpeed).toFixed(2);
        $("#uniform-style").checked = !!options.uniform_style_default;
      }

      // 格式列表
      const fmtSel = $("#format");
      const currentFmt = fmtSel.value;
      const formats = options.formats || ["pcm", "wav", "mp3", "opus", "aac", "flac"];
      fmtSel.innerHTML = formats.map((f) => {
        const label = f === "pcm" ? "pcm（裸 PCM，前端自动转 WAV 试听）" : f;
        return `<option value="${escapeHtml(f)}">${escapeHtml(label)}</option>`;
      }).join("");
      if (firstInit) {
        // 桌面/手机 WebUI 试听优先 wav；DeskSpirit 仍默认请求 pcm
        fmtSel.value = formats.includes("wav") ? "wav" : formats[0];
      } else if (formats.includes(currentFmt)) {
        fmtSel.value = currentFmt;
      }
      state.metaInitialized = true;

      $("#limits-info").textContent =
        `同步 ${options.limits?.sync_chars ?? "-"} 字 · 流式 ${options.limits?.stream_chars ?? "-"} 字 · ` +
        `任务 ${options.limits?.job_chars ?? "-"} 字 · timings=${options.supports?.timings ? "支持" : "不支持"}`;

      renderVoiceSelect();
      renderPresets();
      renderBlendSelect();
      renderBlendList();
      renderBatchVoices();
      if (!state.batchSelected.size && state.options?.default_voice) {
        state.batchSelected.add(state.options.default_voice);
        renderBatchVoices();
      }
      updateCounts();
    } catch (err) {
      console.error(err);
    } finally {
      state.metaLoading = false;
    }
  }

  async function refreshHealth() {
    const pill = $("#status-pill");
    const meta = $("#status-meta");
    try {
      const res = await fetch("/healthz");
      const health = await res.json();
      state.health = health;
      if (health.status === "ok") {
        pill.textContent = "就绪";
        pill.className = "badge ok";
      } else if (health.error) {
        pill.textContent = "加载失败";
        pill.className = "badge error";
      } else {
        pill.textContent = "加载中…";
        pill.className = "badge loading";
      }
      const rtf = health.rtf_last != null ? fmtNum(health.rtf_last) : "-";
      meta.textContent = `${health.model || "-"} · ${health.voice_count ?? 0} 声线 · ${health.threads ?? "-"} 线程 · RTF ${rtf} · 队列 ${health.queue_depth ?? 0}`;
      if (health.status === "ok" && state.voices.length === 0) loadMeta();
    } catch (_) {
      pill.textContent = "无法连接";
      pill.className = "badge error";
      meta.textContent = "请确认服务正在运行";
    }
  }

  // ---------- 单句合成 ----------

  function setSpeakBusy(busy) {
    $("#btn-speak").disabled = busy;
    $("#btn-stream").disabled = busy;
  }

  function addHistory(entry) {
    state.history.unshift(entry);
    state.history = state.history.slice(0, 10);
    renderHistory();
  }

  function renderHistory() {
    const box = $("#history");
    if (!state.history.length) {
      box.innerHTML = '<div class="hint">还没有记录</div>';
      return;
    }
    box.innerHTML = "";
    state.history.forEach((item) => {
      const div = document.createElement("div");
      div.className = "history-item";
      const top = document.createElement("div");
      top.className = "top";
      top.innerHTML = `<b>${escapeHtml(item.voice)}</b><span class="hint">${escapeHtml(item.meta)}</span>`;
      const snippet = document.createElement("div");
      snippet.className = "snippet";
      snippet.textContent = item.text;
      const audio = document.createElement("audio");
      audio.controls = true;
      audio.src = item.url;
      const actions = document.createElement("div");
      actions.className = "actions";
      const dl = document.createElement("a");
      dl.className = "btn small";
      dl.href = item.url;
      dl.download = item.filename;
      dl.textContent = "下载";
      actions.appendChild(dl);
      div.append(top, snippet, audio, actions);
      box.appendChild(div);
    });
  }

  async function speak() {
    const text = $("#text-single").value.trim();
    if (!text) { $("#speak-status").textContent = "请输入文本"; return; }
    setSpeakBusy(true);
    $("#speak-status").textContent = "合成中…";
    const format = $("#format").value;
    const body = { ...getCommonBody(), input: text, response_format: format };
    const t0 = performance.now();
    try {
      const res = await fetch("/v1/audio/speech", {
        method: "POST",
        headers: apiHeaders(),
        body: JSON.stringify(body),
      });
      if (!res.ok) throw new Error(await readError(res));
      const raw = new Uint8Array(await res.arrayBuffer());
      const elapsed = (performance.now() - t0) / 1000;
      const contentType = res.headers.get("Content-Type") || "";
      const blob = playableBlob(raw, format, contentType);
      const url = URL.createObjectURL(blob);
      const duration = parseFloat(res.headers.get("X-Duration") || "0");
      const rtf = parseFloat(res.headers.get("X-Synth-RTF") || "0");
      const player = $("#player-single");
      player.src = url;
      player.play().catch(() => {});
      $("#speak-result").hidden = false;
      const metaText =
        `音频 ${fmtNum(duration, 2)}s · 耗时 ${fmtNum(elapsed, 2)}s · RTF ${fmtNum(rtf, 2)} · ` +
        `${fmtBytes(raw.byteLength)} · 格式 ${format}${format === "pcm" ? "（已转 WAV 试听）" : ""}`;
      $("#speak-meta").textContent = metaText +
        (res.headers.get("X-Voice") ? ` · voice=${res.headers.get("X-Voice")}` : "");
      const ext = FORMAT_EXT[format] || format;
      const filename = `kokoro-${getVoiceSpec().replace(/[^\w.-]+/g, "_")}-${Date.now()}.${ext}`;
      const dl = $("#download-single");
      dl.href = url;
      dl.download = filename;
      $("#speak-status").textContent = "完成";
      addHistory({
        voice: getVoiceSpec(),
        meta: `${fmtNum(duration, 2)}s · RTF ${fmtNum(rtf, 2)} · ${format}`,
        text,
        url,
        filename,
      });
    } catch (err) {
      console.error(err);
      $("#speak-status").textContent = "失败：" + err.message;
    } finally {
      setSpeakBusy(false);
    }
  }

  // ---------- 流式播放 ----------

  function stopStream() {
    if (state.stream) {
      state.stream.stop = true;
      for (const src of state.stream.sources) {
        try { src.stop(); } catch (_) { /* ignore */ }
      }
      try { state.stream.ctx.close(); } catch (_) { /* ignore */ }
      state.stream = null;
    }
    $("#btn-stop-stream").disabled = true;
  }

  async function streamSpeak() {
    const text = $("#text-single").value.trim();
    if (!text) { $("#speak-status").textContent = "请输入文本"; return; }
    stopStream();
    const AudioCtx = window.AudioContext || window.webkitAudioContext;
    if (!AudioCtx) { $("#speak-status").textContent = "浏览器不支持 Web Audio"; return; }
    const ctx = new AudioCtx();
    state.stream = { ctx, stop: false, sources: [], nextTime: ctx.currentTime + 0.05 };
    $("#btn-stop-stream").disabled = false;
    $("#speak-status").textContent = "流式播放中…";
    try {
      if (ctx.state === "suspended") await ctx.resume();
      const res = await fetch("/v1/audio/speech/stream", {
        method: "POST",
        headers: apiHeaders(),
        body: JSON.stringify({ ...getCommonBody(), input: text }),
      });
      if (!res.ok) throw new Error(await readError(res));
      const reader = res.body.getReader();
      let carry = new Uint8Array(0);
      while (state.stream && !state.stream.stop) {
        const { done, value } = await reader.read();
        if (done) break;
        if (!value || !value.length) continue;
        let data;
        if (carry.length) {
          data = new Uint8Array(carry.length + value.length);
          data.set(carry);
          data.set(value, carry.length);
        } else {
          data = value;
        }
        const even = data.length - (data.length % 2);
        if (even > 0) {
          const copy = data.slice(0, even);
          const pcm = new Int16Array(copy.buffer, copy.byteOffset, copy.byteLength / 2);
          const f32 = new Float32Array(pcm.length);
          for (let i = 0; i < pcm.length; i++) f32[i] = pcm[i] / 32768;
          const buffer = state.stream.ctx.createBuffer(1, f32.length, 24000);
          buffer.copyToChannel(f32, 0);
          const src = state.stream.ctx.createBufferSource();
          src.buffer = buffer;
          src.connect(state.stream.ctx.destination);
          const now = state.stream.ctx.currentTime;
          if (state.stream.nextTime < now + 0.02) state.stream.nextTime = now + 0.02;
          src.start(state.stream.nextTime);
          state.stream.nextTime += buffer.duration;
          state.stream.sources.push(src);
        }
        carry = even < data.length ? data.slice(even) : new Uint8Array(0);
      }
      if (state.stream && !state.stream.stop) {
        const left = Math.max(0, state.stream.nextTime - state.stream.ctx.currentTime);
        $("#speak-status").textContent = "流式合成完成，正在播放…";
        setTimeout(() => {
          if (state.stream) {
            stopStream();
            $("#speak-status").textContent = "流式播放完成";
          }
        }, Math.ceil(left * 1000) + 150);
      }
    } catch (err) {
      console.error(err);
      $("#speak-status").textContent = "流式失败：" + err.message;
      stopStream();
    }
  }

  // ---------- 时间轴 KTV ----------

  function renderKtvContainer(items, container) {
    container.innerHTML = "";
    if (!items || !items.length) {
      container.innerHTML = '<span class="hint">（没有对齐到的时间单元）</span>';
      return;
    }
    items.forEach((item) => {
      const chip = document.createElement("button");
      chip.type = "button";
      chip.className = "ktv-chip";
      chip.textContent = item.text;
      chip.dataset.start = item.start;
      chip.dataset.end = item.end;
      chip.title = `${fmtNum(item.start, 2)}s – ${fmtNum(item.end, 2)}s`;
      chip.addEventListener("click", () => {
        const player = $("#player-timings");
        player.currentTime = item.start;
        player.play().catch(() => {});
      });
      container.appendChild(chip);
    });
  }

  function updateKtvHighlight(time) {
    for (const [items, containerSel] of [[state.ktv.words, "#ktv-words"], [state.ktv.chars, "#ktv-chars"]]) {
      const chips = $$(".ktv-chip", $(containerSel));
      chips.forEach((chip, index) => {
        const item = items[index];
        if (!item) return;
        const active = time >= item.start && time < item.end;
        const done = time >= item.end;
        chip.classList.toggle("active", active);
        chip.classList.toggle("done", done && !active);
      });
    }
  }

  async function makeTimings() {
    const text = $("#text-timings").value.trim();
    if (!text) { $("#timings-status").textContent = "请输入文本"; return; }
    $("#btn-timings").disabled = true;
    $("#timings-status").textContent = "生成中…";
    try {
      const body = { ...getCommonBody(), input: text, response_format: "pcm" };
      const res = await fetch("/v1/audio/speech/timings", {
        method: "POST",
        headers: apiHeaders(),
        body: JSON.stringify(body),
      });
      if (!res.ok) throw new Error(await readError(res));
      const data = await res.json();
      const bytes = base64ToBytes(data.audio_base64);
      const wav = pcmToWav(bytes, data.sample_rate || 24000);
      const url = URL.createObjectURL(wav);
      const player = $("#player-timings");
      player.src = url;
      player.onloadedmetadata = () => updateKtvHighlight(0);
      player.ontimeupdate = () => updateKtvHighlight(player.currentTime);
      player.play().catch(() => {});
      $("#download-timings").href = url;
      $("#download-timings").download = "kokoro-timings.wav";
      state.ktv = { words: data.words || [], chars: data.chars || [] };
      renderKtvContainer(state.ktv.words, $("#ktv-words"));
      renderKtvContainer(state.ktv.chars, $("#ktv-chars"));
      $("#timings-meta").textContent =
        `音频 ${fmtNum(data.duration, 2)}s · 采样率 ${data.sample_rate} Hz · ` +
        `词 ${state.ktv.words.length} 个 · 字 ${state.ktv.chars.length} 个`;
      $("#timings-result").hidden = false;
      $("#timings-status").textContent = "完成";
    } catch (err) {
      console.error(err);
      $("#timings-status").textContent = "失败：" + err.message;
    } finally {
      $("#btn-timings").disabled = false;
    }
  }

  // ---------- 长文任务 ----------

  function jobStatusClass(status) {
    if (status === "done") return "ok";
    if (status === "error") return "error";
    return "loading";
  }

  async function fetchJob(id) {
    const res = await fetch(`/v1/audio/jobs/${encodeURIComponent(id)}`, { headers: apiHeaders(false) });
    if (!res.ok) throw new Error(await readError(res));
    return res.json();
  }

  async function downloadJobFile(id, kind, filename) {
    const res = await fetch(`/v1/audio/jobs/${encodeURIComponent(id)}/${kind}`, { headers: apiHeaders(false) });
    if (!res.ok) throw new Error(await readError(res));
    const blob = await res.blob();
    downloadBlob(blob, filename);
  }

  async function cancelOrDeleteJob(id) {
    const res = await fetch(`/v1/audio/jobs/${encodeURIComponent(id)}`, {
      method: "DELETE",
      headers: apiHeaders(false),
    });
    if (!res.ok) throw new Error(await readError(res));
    await renderJobList();
    if (state.currentJobId === id) {
      const job = await fetchJob(id).catch(() => null);
      if (job) renderCurrentJob(job);
    }
  }

  function renderCurrentJob(job) {
    const box = $("#job-current");
    box.hidden = false;
    $("#job-current-id").textContent = job.id;
    const status = $("#job-current-status");
    status.textContent = job.status;
    status.className = "badge " + jobStatusClass(job.status);
    const percent = job.progress?.percent ?? 0;
    $("#job-progress").value = percent;
    const meta = [
      `进度 ${job.progress?.done ?? 0}/${job.progress?.total ?? 0} (${percent}%)`,
      `音频 ${fmtNum(job.duration, 2)}s`,
      `${job.chars ?? 0} 字`,
      `voice=${job.voice || "-"}`,
      `format=${job.format || "-"}`,
      job.error ? `错误：${job.error}` : "",
    ].filter(Boolean).join(" · ");
    $("#job-current-meta").textContent = meta;
    const actions = $("#job-current-actions");
    actions.innerHTML = "";
    if (job.status === "done") {
      if (job.audio_url) {
        const btn = document.createElement("button");
        btn.type = "button";
        btn.className = "btn small";
        btn.textContent = "下载音频";
        btn.addEventListener("click", () => downloadJobFile(job.id, "audio", `kokoro-${job.id}.${job.format}`).catch((e) => alert(e.message)));
        actions.appendChild(btn);
      }
      if (job.timings_url) {
        const btn = document.createElement("button");
        btn.type = "button";
        btn.className = "btn small";
        btn.textContent = "下载 timings";
        btn.addEventListener("click", () => downloadJobFile(job.id, "timings", `kokoro-${job.id}-timings.json`).catch((e) => alert(e.message)));
        actions.appendChild(btn);
      }
      const del = document.createElement("button");
      del.type = "button";
      del.className = "btn small danger";
      del.textContent = "删除";
      del.addEventListener("click", () => cancelOrDeleteJob(job.id).catch((e) => alert(e.message)));
      actions.appendChild(del);
    } else if (job.status === "queued" || job.status === "running") {
      const cancel = document.createElement("button");
      cancel.type = "button";
      cancel.className = "btn small danger";
      cancel.textContent = "取消";
      cancel.addEventListener("click", () => cancelOrDeleteJob(job.id).catch((e) => alert(e.message)));
      actions.appendChild(cancel);
    }
  }

  async function pollCurrentJob(id) {
    if (state.jobTimer) clearTimeout(state.jobTimer);
    try {
      const job = await fetchJob(id);
      renderCurrentJob(job);
      renderJobList().catch(() => {});
      if (job.status === "queued" || job.status === "running") {
        state.jobTimer = setTimeout(() => pollCurrentJob(id), 1500);
      } else {
        state.jobTimer = null;
        $("#job-status").textContent = job.status === "done" ? "任务完成" : `任务${job.status}`;
      }
    } catch (err) {
      console.error(err);
      $("#job-status").textContent = "轮询失败：" + err.message;
    }
  }

  async function submitJob() {
    const text = $("#text-jobs").value.trim();
    if (!text) { $("#job-status").textContent = "请输入文本"; return; }
    $("#btn-job-submit").disabled = true;
    $("#job-status").textContent = "提交中…";
    try {
      const format = $("#format").value;
      const body = {
        ...getCommonBody(),
        input: text,
        response_format: format,
        timings: $("#job-timings").checked,
      };
      const res = await fetch("/v1/audio/jobs", {
        method: "POST",
        headers: apiHeaders(),
        body: JSON.stringify(body),
      });
      if (!res.ok) throw new Error(await readError(res));
      const job = await res.json();
      state.currentJobId = job.id;
      renderCurrentJob(job);
      $("#job-status").textContent = "已提交，排队中…";
      renderJobList().catch(() => {});
      pollCurrentJob(job.id);
    } catch (err) {
      console.error(err);
      $("#job-status").textContent = "提交失败：" + err.message;
    } finally {
      $("#btn-job-submit").disabled = false;
    }
  }

  async function renderJobList() {
    const box = $("#job-list");
    try {
      const res = await fetch("/v1/audio/jobs", { headers: apiHeaders(false) });
      if (!res.ok) throw new Error(await readError(res));
      const data = await res.json();
      const jobs = data.data || [];
      if (!jobs.length) {
        box.innerHTML = '<div class="hint">暂无任务</div>';
        return;
      }
      box.innerHTML = "";
      jobs.slice(0, 30).forEach((job) => {
        const item = document.createElement("div");
        item.className = "job-item";
        const top = document.createElement("div");
        top.className = "top";
        top.innerHTML =
          `<b>${escapeHtml(job.id)}</b>` +
          `<span><span class="badge ${jobStatusClass(job.status)}">${escapeHtml(job.status)}</span></span>`;
        const meta = document.createElement("div");
        meta.className = "hint";
        meta.textContent = `${job.chars ?? 0} 字 · ${fmtNum(job.duration, 2)}s · voice=${job.voice || "-"} · format=${job.format || "-"}` +
          (job.error ? ` · 错误：${job.error}` : "");
        const actions = document.createElement("div");
        actions.className = "actions";
        const view = document.createElement("button");
        view.type = "button";
        view.className = "btn tiny";
        view.textContent = "查看";
        view.addEventListener("click", () => {
          state.currentJobId = job.id;
          renderCurrentJob(job);
          if (job.status === "queued" || job.status === "running") pollCurrentJob(job.id);
        });
        actions.appendChild(view);
        if (job.status === "done" && job.audio_url) {
          const dl = document.createElement("button");
          dl.type = "button";
          dl.className = "btn tiny";
          dl.textContent = "音频";
          dl.addEventListener("click", () => downloadJobFile(job.id, "audio", `kokoro-${job.id}.${job.format}`).catch((e) => alert(e.message)));
          actions.appendChild(dl);
        }
        if (job.status === "done" && job.timings_url) {
          const dl = document.createElement("button");
          dl.type = "button";
          dl.className = "btn tiny";
          dl.textContent = "timings";
          dl.addEventListener("click", () => downloadJobFile(job.id, "timings", `kokoro-${job.id}-timings.json`).catch((e) => alert(e.message)));
          actions.appendChild(dl);
        }
        if (job.status === "queued" || job.status === "running") {
          const cancel = document.createElement("button");
          cancel.type = "button";
          cancel.className = "btn tiny danger";
          cancel.textContent = "取消";
          cancel.addEventListener("click", () => cancelOrDeleteJob(job.id).catch((e) => alert(e.message)));
          actions.appendChild(cancel);
        }
        item.append(top, meta, actions);
        box.appendChild(item);
      });
    } catch (err) {
      box.innerHTML = `<div class="hint">加载任务列表失败：${escapeHtml(err.message)}</div>`;
    }
  }

  // ---------- 批量测试 ----------

  function renderBatchVoices() {
    const grid = $("#batch-voices");
    const q = ($("#batch-voice-search").value || "").trim().toLowerCase();
    const list = state.voices.filter((v) => !q || v.id.toLowerCase().includes(q));
    grid.innerHTML = "";
    for (const voice of list) {
      const label = document.createElement("label");
      const cb = document.createElement("input");
      cb.type = "checkbox";
      cb.checked = state.batchSelected.has(voice.id);
      cb.addEventListener("change", () => {
        if (cb.checked) state.batchSelected.add(voice.id);
        else state.batchSelected.delete(voice.id);
        updateBatchCount();
      });
      const span = document.createElement("span");
      span.textContent = voice.id;
      span.title = `${voice.gender} · ${voice.language}`;
      label.append(cb, span);
      if (voice.gender === "Female") label.title = "女声";
      grid.appendChild(label);
    }
    updateBatchCount();
  }

  function updateBatchCount() {
    $("#batch-count").textContent = `已选 ${state.batchSelected.size} 个`;
  }

  function parseBatchSpeeds() {
    const raw = $("#batch-speeds").value.trim();
    const speeds = raw.split(/[,，\s]+/).map((s) => parseFloat(s)).filter((n) => Number.isFinite(n));
    return speeds.map((s) => Math.min(2.0, Math.max(0.5, s)));
  }

  function renderBatchTable() {
    const tbody = $("#batch-body");
    if (!state.batchResults.length) {
      tbody.innerHTML = '<tr><td colspan="8" class="hint">还没有批量结果</td></tr>';
      return;
    }
    tbody.innerHTML = "";
    state.batchResults.forEach((r, idx) => {
      const tr = document.createElement("tr");
      if (r.status === "error") tr.className = "error-row";
      const statusText = r.status === "pending" ? "等待…" : r.status === "running" ? "合成中…" :
        r.status === "done" ? "完成" : r.status === "cancelled" ? "已取消" : ("失败：" + (r.error || ""));
      tr.innerHTML =
        `<td>${idx + 1}</td>` +
        `<td>${escapeHtml(r.voice)}</td>` +
        `<td>${fmtNum(r.speed, 2)}</td>` +
        `<td class="wrap">${escapeHtml(statusText)}</td>` +
        `<td>${r.duration != null ? fmtNum(r.duration, 2) : "-"}</td>` +
        `<td>${r.elapsed != null ? fmtNum(r.elapsed, 2) : "-"}</td>` +
        `<td>${r.rtf != null ? fmtNum(r.rtf, 2) : "-"}</td>`;
      const actions = document.createElement("td");
      if (r.status === "done" && r.url) {
        const play = document.createElement("button");
        play.type = "button";
        play.className = "btn tiny";
        play.textContent = "播放";
        play.addEventListener("click", () => {
          if (state.batchAudio) {
            try { state.batchAudio.pause(); } catch (_) { /* ignore */ }
          }
          state.batchAudio = new Audio(r.url);
          state.batchAudio.play().catch((e) => alert(e.message));
        });
        const dl = document.createElement("a");
        dl.className = "btn tiny";
        dl.href = r.url;
        dl.download = r.filename;
        dl.textContent = "下载";
        actions.append(play, dl);
      }
      tr.appendChild(actions);
      tbody.appendChild(tr);
    });
  }

  function batchRow(voice, speed) {
    return { voice, speed, status: "pending", duration: null, elapsed: null, rtf: null, error: null, url: null, filename: null, bytes: null };
  }

  async function runBatch() {
    const text = $("#text-batch").value.trim();
    if (!text) { $("#batch-status").textContent = "请输入文本"; return; }
    const voices = Array.from(state.batchSelected);
    if (!voices.length) { $("#batch-status").textContent = "请至少选择一个声线"; return; }
    const speeds = parseBatchSpeeds();
    if (!speeds.length) { $("#batch-status").textContent = "语速列表无效"; return; }
    const total = voices.length * speeds.length;
    if (total > 150 && !window.confirm(`即将运行 ${total} 组合成，可能耗时很久，确定继续？`)) return;

    if (state.batchAudio) { try { state.batchAudio.pause(); } catch (_) { /* ignore */ } }
    state.batchResults = [];
    for (const voice of voices) for (const speed of speeds) state.batchResults.push(batchRow(voice, speed));
    renderBatchTable();
    state.batchAbort = new AbortController();
    $("#btn-batch-run").disabled = true;
    $("#btn-batch-stop").disabled = false;
    $("#btn-batch-export").disabled = true;
    $("#batch-progress").value = 0;
    const format = $("#format").value;
    const common = getCommonBody();
    let completed = 0;

    try {
      for (let i = 0; i < state.batchResults.length; i++) {
        if (state.batchAbort.signal.aborted) break;
        const row = state.batchResults[i];
        row.status = "running";
        renderBatchTable();
        $("#batch-status").textContent = `${i + 1}/${total} · ${row.voice} @ ${fmtNum(row.speed, 2)}`;
        const body = { ...common, voice: row.voice, speed: row.speed, input: text, response_format: format };
        const t0 = performance.now();
        try {
          const res = await fetch("/v1/audio/speech", {
            method: "POST",
            headers: apiHeaders(),
            body: JSON.stringify(body),
            signal: state.batchAbort.signal,
          });
          if (!res.ok) throw new Error(await readError(res));
          const raw = new Uint8Array(await res.arrayBuffer());
          const elapsed = (performance.now() - t0) / 1000;
          const contentType = res.headers.get("Content-Type") || "";
          const blob = playableBlob(raw, format, contentType);
          const ext = FORMAT_EXT[format] || format;
          row.url = URL.createObjectURL(blob);
          row.filename = `kokoro-${row.voice}-s${fmtNum(row.speed, 2)}.${ext}`;
          row.bytes = raw.byteLength;
          row.duration = parseFloat(res.headers.get("X-Duration") || "0") || 0;
          row.elapsed = elapsed;
          row.rtf = parseFloat(res.headers.get("X-Synth-RTF") || "0") || 0;
          row.status = "done";
          completed += 1;
        } catch (err) {
          if (err.name === "AbortError") {
            row.status = "cancelled";
          } else {
            row.status = "error";
            row.error = err.message;
          }
        }
        $("#batch-progress").value = Math.round(((i + 1) / total) * 100);
        renderBatchTable();
      }
    } finally {
      state.batchAbort = null;
      $("#btn-batch-run").disabled = false;
      $("#btn-batch-stop").disabled = true;
      $("#btn-batch-export").disabled = false;
      const cancelled = state.batchResults.some((r) => r.status === "cancelled");
      $("#batch-status").textContent = (cancelled ? "已停止" : "完成") + ` · 成功 ${completed}/${total}`;
    }
  }

  function stopBatch() {
    if (state.batchAbort) state.batchAbort.abort();
  }

  function exportBatchReport() {
    const report = {
      exported_at: new Date().toISOString(),
      model: state.options?.model || null,
      sample_rate: state.options?.sample_rate || 24000,
      voice_count: state.options?.voice_count ?? state.voices.length,
      text: $("#text-batch").value,
      format: $("#format").value,
      options: getCommonBody(),
      speeds: parseBatchSpeeds(),
      results: state.batchResults.map((r) => ({
        voice: r.voice, speed: r.speed, status: r.status,
        duration: r.duration, elapsed: r.elapsed, rtf: r.rtf,
        bytes: r.bytes, error: r.error, filename: r.filename,
      })),
    };
    const blob = new Blob([JSON.stringify(report, null, 2)], { type: "application/json" });
    downloadBlob(blob, `kokoro-report-${Date.now()}.json`);
  }

  // ---------- 绑定 ----------

  function bindTabs() {
    for (const btn of $$("#tabs button")) {
      btn.addEventListener("click", () => {
        for (const b of $$("#tabs button")) b.classList.toggle("active", b === btn);
        for (const tab of $$(".tab")) tab.classList.toggle("active", tab.id === `tab-${btn.dataset.tab}`);
      });
    }
  }

  function bindControls() {
    const range = $("#speed-range");
    const num = $("#speed-num");
    const syncSpeed = (source) => {
      const value = Math.min(2, Math.max(0.5, parseFloat(source.value) || 1));
      range.value = value;
      num.value = value;
      $("#speed-label").textContent = Number(value).toFixed(2);
    };
    range.addEventListener("input", () => syncSpeed(range));
    num.addEventListener("input", () => syncSpeed(num));

    const keyInput = $("#api-key");
    keyInput.value = apiKey();
    keyInput.addEventListener("input", () => {
      if (keyInput.value.trim()) localStorage.setItem("kokoro_api_key", keyInput.value.trim());
      else localStorage.removeItem("kokoro_api_key");
    });

    $("#btn-speak").addEventListener("click", speak);
    $("#btn-stream").addEventListener("click", streamSpeak);
    $("#btn-stop-stream").addEventListener("click", () => {
      stopStream();
      $("#speak-status").textContent = "已停止流式播放";
    });
    $("#btn-replay-single").addEventListener("click", () => {
      const player = $("#player-single");
      player.currentTime = 0;
      player.play().catch(() => {});
    });

    $("#btn-timings").addEventListener("click", makeTimings);
    $("#btn-job-submit").addEventListener("click", submitJob);
    $("#btn-job-refresh").addEventListener("click", () => renderJobList());
    $("#btn-batch-run").addEventListener("click", runBatch);
    $("#btn-batch-stop").addEventListener("click", stopBatch);
    $("#btn-batch-export").addEventListener("click", exportBatchReport);

    $("#batch-voice-search").addEventListener("input", renderBatchVoices);
    $("#batch-all").addEventListener("click", () => {
      for (const v of state.voices) state.batchSelected.add(v.id);
      renderBatchVoices();
    });
    $("#batch-none").addEventListener("click", () => {
      state.batchSelected.clear();
      renderBatchVoices();
    });
    $("#batch-female").addEventListener("click", () => {
      state.batchSelected.clear();
      for (const v of state.voices) if (v.gender === "Female") state.batchSelected.add(v.id);
      renderBatchVoices();
    });
    $("#batch-male").addEventListener("click", () => {
      state.batchSelected.clear();
      for (const v of state.voices) if (v.gender === "Male") state.batchSelected.add(v.id);
      renderBatchVoices();
    });
  }

  function init() {
    bindTabs();
    bindControls();
    initSamples();
    initVoiceUI();
    renderBatchVoices();
    renderHistory();
    refreshHealth();
    loadMeta();
    renderJobList();
    setInterval(refreshHealth, 5000);
  }

  if (document.readyState === "loading") document.addEventListener("DOMContentLoaded", init);
  else init();
})();
