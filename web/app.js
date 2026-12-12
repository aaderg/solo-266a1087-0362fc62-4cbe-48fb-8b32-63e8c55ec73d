/* 调度录音归档台 —— 纯原生 JS，无构建步骤 */
(function () {
  "use strict";

  const $ = (id) => document.getElementById(id);
  const els = {
    healthDot: $("health-dot"), healthText: $("health-text"), storeStats: $("store-stats"),
    newTitle: $("new-title"), newCid: $("new-cid"), btnCreate: $("btn-create"),
    callList: $("call-list"), btnRefreshList: $("btn-refresh-list"),
    detailEmpty: $("detail-empty"), detail: $("detail"),
    dTitle: $("d-title"), dId: $("d-id"), dCreated: $("d-created"),
    dFinishedWrap: $("d-finished-wrap"), dFinished: $("d-finished"), dStatus: $("d-status"),
    btnDownload: $("btn-download"), dlDuration: $("dl-duration"), btnRaw: $("btn-raw"),
    reasonBanner: $("reason-banner"), reasonIcon: $("reason-icon"),
    reasonTitle: $("reason-title"), reasonMsg: $("reason-msg"), reasonFacts: $("reason-facts"),
    mDuration: $("m-duration"), mDurationPcm: $("m-duration-pcm"),
    mPages: $("m-pages"), mBytes: $("m-bytes"), mOffset: $("m-offset"),
    mPreskip: $("m-preskip"), mHeaders: $("m-headers"), mArchive: $("m-archive"),
    player: $("player"), playerNote: $("player-note"), btnLoadPlayer: $("btn-load-player"),
    uploadCard: $("upload-card"), uploadFile: $("upload-file"),
    btnUploadOnce: $("btn-upload-once"), progressTrack: $("progress-track"),
    progressBar: $("progress-bar"), progressLabel: $("progress-label"),
    simChunk: $("sim-chunk"), simInterval: $("sim-interval"),
    btnSimStart: $("btn-sim-start"), btnSimStop: $("btn-sim-stop"),
    btnSimDrop: $("btn-sim-drop"), simStatus: $("sim-status"),
    btnAbort: $("btn-abort"), toast: $("toast"),
  };

  const state = {
    calls: [],
    selectedId: null,
    detail: null,
    playerArmedFor: null,
    uploadXhr: null,
    sim: { running: false, stopRequested: false, dropped: false, controller: null },
    toastTimer: null,
  };

  const STATUS_META = {
    uploading: { label: "上传中 · 实时校验", cls: "badge-uploading", spin: true },
    completed: { label: "已完整归档", cls: "badge-completed", spin: false },
    aborted: { label: "已中止 · 前缀已归档", cls: "badge-aborted", spin: false },
    rejected: { label: "整份不收", cls: "badge-rejected", spin: false },
  };

  // --------------------------------------------------------------- utils

  function esc(s) {
    return String(s == null ? "" : s)
      .replace(/&/g, "&amp;").replace(/</g, "&lt;").replace(/>/g, "&gt;")
      .replace(/"/g, "&quot;").replace(/'/g, "&#39;");
  }

  function fmtClock(sec) {
    sec = Math.max(0, Number(sec) || 0);
    const tenths = Math.round(sec * 10);
    const h = Math.floor(tenths / 36000);
    const m = Math.floor((tenths % 36000) / 600);
    const s = Math.floor((tenths % 600) / 10);
    const t = tenths % 10;
    const mm = String(m).padStart(2, "0");
    const ss = String(s).padStart(2, "0");
    if (h > 0) return `${h}:${mm}:${ss}.${t}`;
    return `${mm}:${ss}.${t}`;
  }

  function fmtBytes(n) {
    n = Number(n) || 0;
    if (n < 1024) return `${n} B`;
    const units = ["KiB", "MiB", "GiB", "TiB"];
    let v = n / 1024, i = 0;
    while (v >= 1024 && i < units.length - 1) { v /= 1024; i++; }
    return `${v >= 100 ? v.toFixed(0) : v.toFixed(1)} ${units[i]}`;
  }

  function fmtTime(iso) {
    if (!iso) return "—";
    const d = new Date(iso);
    if (isNaN(d.getTime())) return iso;
    const p = (x) => String(x).padStart(2, "0");
    return `${d.getFullYear()}-${p(d.getMonth() + 1)}-${p(d.getDate())} ` +
           `${p(d.getHours())}:${p(d.getMinutes())}:${p(d.getSeconds())}`;
  }

  function sleep(ms) { return new Promise((r) => setTimeout(r, ms)); }

  function toast(msg, kind) {
    els.toast.textContent = msg;
    els.toast.className = "toast" + (kind ? " toast-" + kind : "");
    clearTimeout(state.toastTimer);
    state.toastTimer = setTimeout(() => els.toast.classList.add("hidden"), 3600);
  }

  async function api(path, options) {
    const resp = await fetch(path, options);
    let data = null;
    const text = await resp.text();
    if (text) { try { data = JSON.parse(text); } catch { data = { raw: text }; } }
    return { status: resp.status, data };
  }
  const apiGet = (path) => api(path);
  const apiPost = (path, body) => api(path, {
    method: "POST",
    headers: body ? { "Content-Type": "application/json" } : undefined,
    body: body ? JSON.stringify(body) : undefined,
  });

  // --------------------------------------------------------------- routing

  function hashId() {
    const m = location.hash.match(/^#call\/([^/?]+)/);
    return m ? decodeURIComponent(m[1]) : null;
  }

  function selectCall(id, updateHash) {
    state.selectedId = id || null;
    state.detail = null;
    state.playerArmedFor = null;
    els.player.removeAttribute("src");
    try { els.player.load(); } catch (_) {}
    if (updateHash && id) location.hash = `#call/${encodeURIComponent(id)}`;
    renderList();
    if (id) refreshDetail();
    else { els.detail.classList.add("hidden"); els.detailEmpty.classList.remove("hidden"); }
  }

  window.addEventListener("hashchange", () => {
    const id = hashId();
    if (id !== state.selectedId) selectCall(id, false);
  });

  // --------------------------------------------------------------- list

  async function refreshList() {
    let res;
    try { res = await apiGet("/api/calls"); } catch { return; }
    if (res.status !== 200) return;
    state.calls = res.data.calls || [];
    renderList();
    if (state.selectedId && !state.calls.some((c) => c.id === state.selectedId)) {
      // selected call vanished (should not happen)
    }
  }

  function renderList() {
    if (!state.calls.length) {
      els.callList.innerHTML = `<div class="empty-mini">暂无通话，先在上方创建</div>`;
      return;
    }
    els.callList.innerHTML = state.calls.map((c) => {
      const meta = STATUS_META[c.status] || STATUS_META.uploading;
      const active = c.id === state.selectedId ? " active" : "";
      const reason = c.abort_reason_label
        ? `<span title="${esc(c.abort_reason_label)}">${esc(c.abort_reason_label)}</span>`
        : "";
      return `
        <button class="call-item${active}" data-id="${esc(c.id)}" type="button">
          <div class="call-item-top">
            <span class="call-item-title">${esc(c.title || c.id)}</span>
            <span class="badge badge-${esc(c.status)}">${meta.spin ? '<span class="spin"></span>' : ""}${esc(meta.label)}</span>
          </div>
          <div class="call-item-id">${esc(c.id)}</div>
          <div class="call-item-meta">
            <span class="call-item-dur">${fmtClock(c.duration_seconds)}</span>
            <span>${fmtBytes(c.raw_bytes)} · ${esc(fmtTime(c.created_at).slice(5))}</span>
          </div>
          ${reason ? `<div class="call-item-meta"><span style="color:var(--amber)">⚠ ${reason}</span></div>` : ""}
        </button>`;
    }).join("");
  }

  els.callList.addEventListener("click", (e) => {
    const item = e.target.closest(".call-item");
    if (item) selectCall(item.dataset.id, true);
  });
  els.btnRefreshList.addEventListener("click", () => refreshList());

  // --------------------------------------------------------------- detail

  async function refreshDetail() {
    if (!state.selectedId) return;
    let res;
    try { res = await apiGet(`/api/calls/${encodeURIComponent(state.selectedId)}`); }
    catch { return; }
    if (res.status === 404) {
      toast("通话不存在", "error");
      return;
    }
    if (res.status === 200) {
      state.detail = res.data;
      renderDetail(res.data);
    }
  }

  function renderDetail(m) {
    els.detailEmpty.classList.add("hidden");
    els.detail.classList.remove("hidden");

    const sm = STATUS_META[m.status] || STATUS_META.uploading;
    els.dTitle.textContent = m.title || m.id;
    els.dId.textContent = m.id;
    els.dCreated.textContent = fmtTime(m.created_at);
    if (m.finished_at) {
      els.dFinishedWrap.classList.remove("hidden");
      els.dFinished.textContent = fmtTime(m.finished_at);
    } else {
      els.dFinishedWrap.classList.add("hidden");
    }
    els.dStatus.className = `badge badge-${m.status}`;
    els.dStatus.innerHTML = (sm.spin ? '<span class="spin"></span>' : "") + esc(sm.label);

    // links
    els.btnDownload.href = `/api/calls/${encodeURIComponent(m.id)}/download`;
    els.btnRaw.href = `/api/calls/${encodeURIComponent(m.id)}/raw`;
    els.dlDuration.textContent = m.duration_seconds > 0 ? `· ${fmtClock(m.duration_seconds)}` : "";

    // metrics
    els.mDuration.textContent = fmtClock(m.duration_seconds);
    const pcm = Math.max(0, (m.checkpoint_granule || 0) - (m.pre_skip || 0));
    els.mDurationPcm.textContent =
      `granule ${m.checkpoint_granule ?? "—"} · pre-skip ${m.pre_skip ?? "—"} · PCM ${pcm} 采样 @48k`;
    els.mPages.textContent = `${m.page_count}${m.last_seq != null ? `（seq ${m.last_seq}）` : ""}`;
    els.mBytes.textContent = fmtBytes(m.raw_bytes);
    els.mOffset.textContent = `${m.valid_offset ?? 0} B`;
    els.mPreskip.textContent = m.pre_skip != null ? `${m.pre_skip} 采样` : "—";
    els.mHeaders.innerHTML =
      `<span style="color:${m.head_seen ? "var(--green)" : "var(--red)"}">Head ${m.head_seen ? "✓" : "✗"}</span>` +
      ` / <span style="color:${m.tags_seen ? "var(--green)" : "var(--red)"}">Tags ${m.tags_seen ? "✓" : "✗"}</span>`;
    els.mArchive.textContent = m.archive_bytes != null
      ? `${fmtBytes(m.archive_bytes)}${m.archive_sha256 ? " · " + m.archive_sha256.slice(0, 10) : ""}`
      : (m.status === "rejected" ? "不归档" : "—");

    renderBanner(m);
    renderUploadState(m);

    // Auto-arm the player once audio exists (fixed snapshot, no autoplay).
    if (state.playerArmedFor !== m.id && m.head_seen && m.duration_seconds > 0 &&
        m.status !== "rejected") {
      state.playerArmedFor = m.id;
      armPlayer(false);
    }
  }

  function renderBanner(m) {
    const b = els.reasonBanner;
    b.className = "banner hidden";
    if (m.status === "aborted") {
      b.classList.remove("hidden");
      b.classList.add("aborted");
      els.reasonIcon.textContent = "⚠";
      els.reasonTitle.textContent = `上传已中止 —— 坏页/断网位置之前的已校验内容已存档`;
      els.reasonMsg.textContent = m.abort_message || m.abort_reason_label || m.abort_reason || "";
      els.reasonFacts.innerHTML = factsHtml(m);
    } else if (m.status === "rejected") {
      b.classList.remove("hidden");
      b.classList.add("rejected");
      els.reasonIcon.textContent = "✕";
      els.reasonTitle.textContent = "该份录音整份不收（缺少必要头或无法恢复）";
      els.reasonMsg.textContent = m.abort_message || m.abort_reason_label || m.abort_reason || "";
      els.reasonFacts.innerHTML = factsHtml(m);
    } else if (m.status === "completed") {
      b.classList.remove("hidden");
      b.classList.add("completed-note");
      els.reasonIcon.textContent = "✓";
      els.reasonTitle.textContent = "通话上传完整结束，已按原始 Ogg 流归档";
      els.reasonMsg.textContent = "流中包含 EOS 结束页，归档文件与上传字节一致。";
      els.reasonFacts.innerHTML =
        `<span>归档 <b>${esc(fmtBytes(m.archive_bytes || 0))}</b></span>` +
        (m.archive_sha256 ? `<span>sha256 <b>${esc(m.archive_sha256.slice(0, 24))}…</b></span>` : "");
    }
  }

  function factsHtml(m) {
    const parts = [];
    const off = m.abort_offset != null ? m.abort_offset : m.bad_offset;
    if (off != null) {
      parts.push(`<span>中止/坏页字节偏移 <b>${off.toLocaleString()}</b> B（0x${Number(off).toString(16)}，约 ${esc(fmtBytes(off))}）</span>`);
    }
    if (m.abort_reason) {
      parts.push(`<span>原因码 <b>${esc(m.abort_reason)}</b></span>`);
    }
    const bp = m.bad_page;
    if (bp) {
      if (bp.actual_seq != null) parts.push(`<span>实际 seq <b>${bp.actual_seq}</b> / 期望 <b>${bp.expected_seq}</b></span>`);
      if (bp.actual_serial) parts.push(`<span>页 serial <b>${esc(bp.actual_serial)}</b> / 流 <b>${esc(bp.expected_serial || "")}</b></span>`);
      if (bp.stored_crc) parts.push(`<span>CRC 存储 <b>${esc(bp.stored_crc)}</b> / 计算 <b>${esc(bp.calculated_crc)}</b></span>`);
      if (bp.actual_version != null) parts.push(`<span>实际版本 <b>${bp.actual_version}</b></span>`);
      if (bp.actual_magic) parts.push(`<span>实际魔数 <b>${esc(bp.actual_magic)}</b></span>`);
    }
    return parts.join("");
  }

  function renderUploadState(m) {
    const terminal = m.status !== "uploading";
    const busy = state.uploadXhr || state.sim.running;
    els.uploadFile.disabled = terminal || !!busy;
    els.btnUploadOnce.disabled = terminal || !!busy;
    els.btnSimStart.disabled = terminal || !!busy;
    els.btnAbort.disabled = terminal || !!busy;
    els.btnSimStop.disabled = !state.sim.running || state.sim.stopRequested;
    els.btnSimDrop.disabled = !state.sim.running;
    if (terminal) {
      els.simStatus.textContent = m.status === "uploading" ? "" :
        `该通话已收尾（${STATUS_META[m.status].label}），上传控件已锁定；可下载/试听归档。`;
      els.progressTrack.classList.add("hidden");
    }
  }

  // --------------------------------------------------------------- player

  async function armPlayer(autoplay) {
    if (!state.selectedId) return;
    const res = await apiPost(`/api/calls/${encodeURIComponent(state.selectedId)}/snapshots`);
    if (res.status !== 201 || !res.data.snapshot_id) {
      toast("暂无可播放的已校验音频（等待第一个音频页）", "error");
      return;
    }
    const url = res.data.audio_url;
    els.player.src = url;
    els.player.preload = "auto";
    els.playerNote.innerHTML =
      `当前播放器固定于创建快照时刻的校验位置：<b>${fmtClock(res.data.duration_seconds)}</b>` +
      `（${fmtBytes(res.data.total_bytes)}，前缀页与上传字节一致 + EOS 收尾页）。`;
    if (autoplay) {
      try { await els.player.play(); } catch (_) { /* 浏览器可能阻止自动播放，用户可点播放 */ }
    }
  }
  els.btnLoadPlayer.addEventListener("click", () => armPlayer(true));

  // --------------------------------------------------------------- create

  async function createCall() {
    const title = els.newTitle.value.trim();
    const cid = els.newCid.value.trim();
    els.btnCreate.disabled = true;
    try {
      const res = await apiPost("/api/calls", { title: title || undefined, call_id: cid || undefined });
      if (res.status === 201) {
        toast(`通话已创建：${res.data.id}`, "ok");
        els.newCid.value = "";
        await refreshList();
        selectCall(res.data.id, true);
      } else {
        toast(`创建失败：${res.data?.message || res.status}`, "error");
      }
    } catch (e) {
      toast("无法连接服务：" + e.message, "error");
    } finally {
      els.btnCreate.disabled = false;
    }
  }
  els.btnCreate.addEventListener("click", createCall);
  [els.newTitle, els.newCid].forEach((inp) => inp.addEventListener("keydown", (e) => {
    if (e.key === "Enter") createCall();
  }));

  // --------------------------------------------------------------- once upload (XHR)

  els.btnUploadOnce.addEventListener("click", () => {
    const m = state.detail;
    const file = els.uploadFile.files && els.uploadFile.files[0];
    if (!m) return toast("请先选择通话", "error");
    if (!file) return toast("请先选择一个 .ogg / .opus 文件", "error");
    if (m.status !== "uploading") return toast("该通话已收尾，请新建通话", "error");

    const xhr = new XMLHttpRequest();
    state.uploadXhr = xhr;
    els.progressTrack.classList.remove("hidden");
    els.progressBar.style.width = "0%";
    els.progressLabel.textContent = `上传 ${file.name} · 0 / ${fmtBytes(file.size)}`;
    renderUploadState(m);

    xhr.open("POST", `/api/calls/${encodeURIComponent(m.id)}/stream`);
    xhr.setRequestHeader("Content-Type", "application/ogg");
    xhr.upload.onprogress = (e) => {
      if (e.lengthComputable) {
        const pct = Math.min(100, (e.loaded / e.total) * 100);
        els.progressBar.style.width = pct.toFixed(1) + "%";
        els.progressLabel.textContent =
          `上传 ${file.name} · ${fmtBytes(e.loaded)} / ${fmtBytes(e.total)}（${pct.toFixed(0)}%）`;
      }
    };
    xhr.onload = () => {
      state.uploadXhr = null;
      let meta = null;
      try { meta = JSON.parse(xhr.responseText); } catch (_) {}
      els.progressBar.style.width = "100%";
      if (xhr.status >= 200 && xhr.status < 300 && meta) {
        els.progressLabel.textContent = `上传结束 → ${STATUS_META[meta.status]?.label || meta.status}` +
          (meta.duration_seconds ? ` · 已校验 ${fmtClock(meta.duration_seconds)}` : "");
        toast(`上传完成：${STATUS_META[meta.status]?.label || meta.status}`,
          meta.status === "completed" ? "ok" : "error");
      } else {
        els.progressLabel.textContent = `服务端判定异常（HTTP ${xhr.status}）：${meta?.abort_reason || meta?.error || ""}`;
        toast(`上传中止/拒收：${meta?.abort_reason_label || meta?.abort_reason || xhr.status}`, "error");
      }
      refreshDetail(); refreshList();
    };
    xhr.onerror = () => {
      state.uploadXhr = null;
      els.progressLabel.textContent = "上传连接错误；服务端会按断网中止并归档已校验部分";
      toast("上传网络错误", "error");
      refreshDetail(); refreshList();
    };
    xhr.send(file);
  });

  // --------------------------------------------------------------- chunk simulator

  els.btnSimStart.addEventListener("click", async () => {
    const m = state.detail;
    const file = els.uploadFile.files && els.uploadFile.files[0];
    if (!m) return toast("请先选择通话", "error");
    if (!file) return toast("请先选择一个 .ogg / .opus 文件", "error");
    if (m.status !== "uploading") return toast("该通话已收尾，请新建通话", "error");

    const chunkSize = parseInt(els.simChunk.value, 10) || 16384;
    const intervalMs = parseFloat(els.simInterval.value) * 1000;

    state.sim = { running: true, stopRequested: false, dropped: false, controller: null };
    els.progressTrack.classList.remove("hidden");
    els.progressBar.style.width = "0%";
    els.simStatus.textContent = `开始分段推送：${file.name}，块 ${fmtBytes(chunkSize)}，间隔 ${intervalMs} ms`;
    renderUploadState(state.detail);

    let offset = 0;
    try {
      while (offset < file.size) {
        if (state.sim.stopRequested) break;
        const end = Math.min(offset + chunkSize, file.size);
        const chunk = file.slice(offset, end);
        const ctrl = new AbortController();
        state.sim.controller = ctrl;
        try {
          const resp = await fetch(
            `/api/calls/${encodeURIComponent(m.id)}/chunks`,
            { method: "POST", body: chunk, headers: { "Content-Type": "application/ogg" },
              signal: ctrl.signal });
          const meta = await resp.json();
          state.detail = meta;
          renderDetail(meta);
          els.progressBar.style.width = ((end / file.size) * 100).toFixed(1) + "%";
          els.simStatus.textContent =
            `已推 ${fmtBytes(end)} / ${fmtBytes(file.size)} · 第 ${meta.page_count} 页 · ` +
            `已校验 ${fmtClock(meta.duration_seconds)} · 状态 ${STATUS_META[meta.status]?.label || meta.status}`;
          if (meta.status !== "uploading") break;
        } catch (e) {
          if (e.name === "AbortError") {
            state.sim.dropped = true;
            els.simStatus.textContent = "已模拟断网：在途分块连接被中断，服务端按连接中断收尾归档…";
          } else {
            els.simStatus.textContent = "推送出错：" + e.message;
          }
          break;
        }
        offset = end;
        if (intervalMs > 0 && !state.sim.stopRequested) await sleep(intervalMs);
      }
    } finally {
      state.sim.running = false;
      state.sim.controller = null;
    }

    if (state.sim.stopRequested) {
      els.simStatus.textContent += " 正在调用中止接口并归档…";
      await apiPost(`/api/calls/${encodeURIComponent(m.id)}/abort`);
      toast("已停止推送，已校验内容归档", "ok");
    } else if (state.sim.dropped) {
      // 服务端通常已在读取中断时按 client_disconnect 收尾；兜底确保归档。
      await sleep(400);
      const r = await apiGet(`/api/calls/${encodeURIComponent(m.id)}`);
      if (r.data && r.data.status === "uploading") {
        await apiPost(`/api/calls/${encodeURIComponent(m.id)}/abort`);
      }
      toast("模拟断网完成，已校验部分已归档", "ok");
    } else {
      // 全部块推完：显式 complete（夹具自带 EOS 时会判为 completed）
      await apiPost(`/api/calls/${encodeURIComponent(m.id)}/complete`);
      toast("分段推送完成", "ok");
    }
    await refreshDetail();
    refreshList();
  });

  els.btnSimStop.addEventListener("click", () => {
    state.sim.stopRequested = true;
    els.btnSimStop.disabled = true;
    els.simStatus.textContent = "收到停止指令，将在当前块后中止并归档…";
  });

  els.btnSimDrop.addEventListener("click", () => {
    state.sim.dropped = true;
    if (state.sim.controller) {
      try { state.sim.controller.abort(); } catch (_) {}
    }
  });

  // --------------------------------------------------------------- manual abort

  els.btnAbort.addEventListener("click", async () => {
    if (!state.selectedId) return;
    if (!confirm("确定中止该通话上传？坏页/中断点之前已校验的内容将立即归档为完整录音。")) return;
    els.btnAbort.disabled = true;
    const res = await apiPost(`/api/calls/${encodeURIComponent(state.selectedId)}/abort`);
    if (res.status === 200) toast("已中止并归档：" + (res.data.abort_reason_label || res.data.abort_reason), "ok");
    else toast("中止失败", "error");
    await refreshDetail();
    refreshList();
  });

  // --------------------------------------------------------------- health + polling

  async function refreshHealth() {
    try {
      const res = await apiGet("/api/health");
      if (res.status === 200 && res.data.ok) {
        els.healthDot.className = "dot dot-ok";
        els.healthText.textContent = "服务正常";
        const s = res.data.store || {};
        els.storeStats.textContent = `通话 ${s.calls ?? 0} · 上传中 ${s.uploading ?? 0}`;
      } else throw new Error("bad health");
    } catch {
      els.healthDot.className = "dot dot-bad";
      els.healthText.textContent = "服务不可达";
      els.storeStats.textContent = "";
    }
  }

  async function tick() {
    await refreshList();
    if (state.selectedId) await refreshDetail();
  }

  // --------------------------------------------------------------- boot

  async function boot() {
    await refreshHealth();
    setInterval(refreshHealth, 5000);
    await refreshList();
    const hId = hashId();
    if (hId && state.calls.some((c) => c.id === hId)) {
      selectCall(hId, false);
    } else if (state.calls.length) {
      selectCall(state.calls[0].id, true);
    }
    setInterval(tick, 1000);
  }

  boot();
})();
