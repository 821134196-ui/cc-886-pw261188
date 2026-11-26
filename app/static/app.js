/* 多段对象服务演示页面（原生 JS，无依赖） */
"use strict";

const $ = (id) => document.getElementById(id);
const state = {
  key: null,
  uploadId: null,
  file: null,
  partSize: 0,
  parts: [],            // [{part_number, size, digest}]
  wholeDigest: null,    // 浏览器端对整个文件计算的 sha256，用于下载核对
  committed: null,
};

// ---------------------------------------------------------------- 工具 ----
function log(level, msg) {
  const box = $("opLog");
  const line = document.createElement("div");
  line.className = level;
  line.textContent = `[${new Date().toLocaleTimeString()}] ${msg}`;
  box.appendChild(line);
  box.scrollTop = box.scrollHeight;
}

async function api(method, path, body, headers = {}) {
  const opts = { method, headers: { ...headers } };
  if (body !== undefined) {
    if (body instanceof ArrayBuffer || ArrayBuffer.isView(body)) {
      opts.body = body;
    } else {
      opts.headers["Content-Type"] = "application/json";
      opts.body = JSON.stringify(body);
    }
  }
  const resp = await fetch(path, opts);
  const text = await resp.text();
  let payload = null;
  try { payload = text ? JSON.parse(text) : null; } catch { payload = { raw: text }; }
  if (!resp.ok) {
    const err = new Error(payload?.message || `HTTP ${resp.status}`);
    err.status = resp.status;
    err.payload = payload;
    throw err;
  }
  return payload;
}

async function sha256Hex(buffer) {
  const digest = await crypto.subtle.digest("SHA-256", buffer);
  return [...new Uint8Array(digest)].map((b) => b.toString(16).padStart(2, "0")).join("");
}

const short16 = (hex) => hex.slice(0, 16);
const fmtTime = (ts) => ts ? new Date(ts * 1000).toLocaleTimeString() : "-";

function renderParts() {
  const wrap = $("partTableWrap");
  wrap.hidden = state.parts.length === 0;
  $("partRows").innerHTML = state.parts.map((p) => `
    <tr>
      <td>${p.part_number}</td>
      <td>${p.size}</td>
      <td><code>${short16(p.digest)}</code></td>
      <td>${p.retransmitted ? '<span class="warn">已重传</span>' : '<span class="ok">已上传</span>'}</td>
    </tr>`).join("");
}

function setBusy(btn, busy, text) {
  btn.disabled = busy;
  if (text) btn.textContent = text;
}

// ------------------------------------------------ ① 初始化与分段上传 ----
$("fileInput").addEventListener("change", () => {
  state.file = $("fileInput").files[0] || null;
  $("initBtn").disabled = !state.file;
});

$("initBtn").addEventListener("click", async () => {
  try {
    state.key = $("objKey").value.trim();
    const created = await api("POST", "/api/uploads", { key: state.key });
    state.uploadId = created.upload_id;
    state.parts = [];
    state.committed = null;
    renderParts();
    $("commitResult").hidden = true;
    $("downloadResult").hidden = true;
    $("uploadBtn").disabled = false;
    log("ok", `初始化上传成功 uploadId=${state.uploadId}，TTL 至 ${fmtTime(created.expires_at)}`);
    await refreshAll();
  } catch (e) { log("err", `初始化失败: ${e.message}`); }
});

async function readPart(index) {
  const start = index * state.partSize;
  const end = Math.min(start + state.partSize, state.file.size);
  return state.file.slice(start, end).arrayBuffer();
}

async function putOnePart(partNumber, buffer, expectedDigest) {
  const headers = { "Content-Digest": `sha256=:${expectedDigest}:` };
  return api("PUT", `/api/uploads/${state.uploadId}/parts/${partNumber}`, buffer, headers);
}

$("uploadBtn").addEventListener("click", async () => {
  const btn = $("uploadBtn");
  try {
    state.partSize = parseInt($("partSize").value, 10);
    const count = Math.ceil(state.file.size / state.partSize);
    state.parts = [];
    let whole = new Uint8Array(0);
    const chunks = [];
    setBusy(btn, true, "上传中……");
    for (let i = 0; i < count; i++) {
      const buffer = await readPart(i);
      const digest = await sha256Hex(buffer);
      const result = await putOnePart(i + 1, buffer, digest);
      state.parts.push({ part_number: i + 1, size: result.size, digest, retransmitted: false });
      chunks.push(new Uint8Array(buffer));
      renderParts();
      log("ok", `分段 ${i + 1}/${count} 上传完成（${result.size} 字节，sha256=${short16(digest)}）`);
    }
    // 浏览器端计算整文件摘要，供下载后核对
    whole = concatChunks(chunks);
    state.wholeDigest = await sha256Hex(whole.buffer);
    ["retransmitBtn", "retransmitOkBtn", "commitBtn"].forEach((id) => ($(id).disabled = false));
    log("ok", `全部分段上传完成，本地整文件 sha256=${state.wholeDigest}`);
  } catch (e) {
    log("err", `分段上传失败: ${e.message}`);
  } finally {
    setBusy(btn, false, "2. 上传全部分段");
  }
});

function concatChunks(chunks) {
  const total = chunks.reduce((n, c) => n + c.byteLength, 0);
  const out = new Uint8Array(total);
  let off = 0;
  for (const c of chunks) { out.set(c, off); off += c.byteLength; }
  return out;
}

// 重传（1）：损坏的内容 + 原始摘要头，服务端复核必须拒绝
$("retransmitBtn").addEventListener("click", async () => {
  try {
    const original = await readPart(0);
    const corrupted = new Uint8Array(original.slice(0));
    corrupted[0] ^= 0xff;
    const originalDigest = state.parts[0].digest;
    await putOnePart(1, corrupted.buffer, originalDigest);
    log("err", "异常：损坏分段竟然上传成功？！");
  } catch (e) {
    log("warn", `损坏分段被服务端拒绝（HTTP ${e.status}）：${e.message}`);
  }
});

// 重传（2）：原始内容重新上传，应覆盖成功并标记 retransmitted
$("retransmitOkBtn").addEventListener("click", async () => {
  try {
    const buffer = await readPart(0);
    const digest = await sha256Hex(buffer);
    const result = await putOnePart(1, buffer, digest);
    state.parts[0].retransmitted = result.retransmitted;
    renderParts();
    log("ok", `第 1 段重传成功，retransmitted=${result.retransmitted}，摘要不变=${short16(digest)}`);
  } catch (e) {
    log("err", `正常重传失败: ${e.message}`);
  }
});

// ------------------------------------------------------- ② 提交与重放 ----
function commitBody() {
  return { parts: state.parts.map((p) => ({ part_number: p.part_number, digest: p.digest })) };
}

$("commitBtn").addEventListener("click", async () => {
  try {
    const result = await api("POST", `/api/uploads/${state.uploadId}/commit`, commitBody());
    state.committed = result;
    showCommit(result);
    $("replayBtn").disabled = false;
    $("badReplayBtn").disabled = false;
    $("downloadBtn").disabled = false;
    log("ok", `提交完成：对象 sha256=${result.object_digest}，固定 ${result.manifest.parts.length} 个分段摘要`);
    await refreshAll();
  } catch (e) { log("err", `提交失败: ${e.message}`); }
});

$("replayBtn").addEventListener("click", async () => {
  try {
    const result = await api("POST", `/api/uploads/${state.uploadId}/commit`, commitBody());
    showCommit(result);
    log(result.replay ? "ok" : "warn",
      result.replay ? "重复提交被识别为幂等重放（replay=true），响应与首次完全一致" : `未返回 replay 标记：${JSON.stringify(result)}`);
  } catch (e) { log("err", `重放提交失败: ${e.message}`); }
});

$("badReplayBtn").addEventListener("click", async () => {
  try {
    const bad = commitBody();
    bad.parts[0].digest = bad.parts[0].digest.replace(/^./, (c) => (c === "0" ? "1" : "0"));
    await api("POST", `/api/uploads/${state.uploadId}/commit`, bad);
    log("err", "异常：篡改摘要的提交竟然成功？！");
  } catch (e) {
    log("warn", `篡改摘要的提交被拒绝（HTTP ${e.status}）：${e.message}`);
  }
});

function showCommit(result) {
  const box = $("commitResult");
  box.hidden = false;
  box.innerHTML = `
    <div><b>Key：</b>${result.key}</div>
    <div><b>对象 sha256：</b><code>${result.object_digest}</code></div>
    <div><b>大小：</b>${result.size} 字节 · <b>段数：</b>${result.manifest.part_count} · <b>幂等重放：</b>${result.replay}</div>
    <div><b>固定的每段摘要：</b></div>
    ${result.manifest.parts.map((p) => `<div>&nbsp;&nbsp;#${p.part_number} (${p.size}B) <code>${p.digest}</code></div>`).join("")}`;
}

// ----------------------------------------------------------- ③ 下载 ----
$("downloadBtn").addEventListener("click", async () => {
  try {
    const resp = await fetch(`/download/${encodeURIComponent(state.key)}`);
    if (!resp.ok) throw new Error(`HTTP ${resp.status}`);
    const buffer = await resp.arrayBuffer();
    const downloadedDigest = await sha256Hex(buffer);
    const headerDigest = (resp.headers.get("Content-Digest") || "").replace(/^sha256=:/, "").replace(/:$/, "");
    const expected = state.committed.object_digest;
    const okObject = downloadedDigest === expected;
    const okHeader = headerDigest === expected;
    const okLocal = downloadedDigest === state.wholeDigest;
    const box = $("downloadResult");
    box.hidden = false;
    box.innerHTML = `
      <div>下载大小：<b>${buffer.byteLength}</b> 字节（原始文件 ${state.file.size} 字节，${buffer.byteLength === state.file.size ? '<span class="ok">一致</span>' : '<span class="err">不一致</span>'}）</div>
      <div>下载内容 sha256：<code>${downloadedDigest}</code></div>
      <div>清单固定摘要：<code>${expected}</code> <span class="${okObject ? "ok" : "err"}">${okObject ? "✓ 匹配" : "✗ 不匹配"}</span></div>
      <div>响应 Content-Digest：<code>${headerDigest}</code> <span class="${okHeader ? "ok" : "err"}">${okHeader ? "✓ 匹配" : "✗ 不匹配"}</span></div>
      <div>本地原文件 sha256：<code>${state.wholeDigest}</code> <span class="${okLocal ? "ok" : "err"}">${okLocal ? "✓ 匹配" : "✗ 不匹配"}</span></div>`;
    log(okObject && okHeader && okLocal ? "ok" : "err",
      `下载核对：对象摘要=${okObject} 响应头=${okHeader} 本地文件=${okLocal}`);
  } catch (e) { log("err", `下载失败: ${e.message}`); }
});

// ----------------------------------------------------------- ④ 清理 ----
$("createAbandonedBtn").addEventListener("click", async () => {
  try {
    const key = `abandoned/${Date.now()}.bin`;
    const created = await api("POST", "/api/uploads", { key });
    const payload = new TextEncoder().encode("orphan part — 这个上传永远不会被提交");
    const digest = await sha256Hex(payload.buffer);
    await api("PUT", `/api/uploads/${created.upload_id}/parts/1`, payload.buffer,
      { "Content-Digest": `sha256=:${digest}:` });
    log("warn", `已创建废弃上传 ${created.upload_id.slice(0, 8)}…（只传 1 段，不提交，等 TTL 到期被清理）`);
    await refreshAll();
  } catch (e) { log("err", `创建废弃上传失败: ${e.message}`); }
});

// 提交进行中持锁：COMMITTING 状态下并发触发清理，分段必须保留、提交必须成功
$("holdCommitBtn").addEventListener("click", async () => {
  try {
    const key = `hold-demo/${Date.now()}.bin`;
    const created = await api("POST", "/api/uploads", { key });
    const payload = new TextEncoder().encode("hold demo payload ".repeat(1000));
    const digest = await sha256Hex(payload.buffer);
    await api("PUT", `/api/uploads/${created.upload_id}/parts/1`, payload.buffer,
      { "Content-Digest": `sha256=:${digest}:` });
    log("warn", `持锁演示：上传 ${created.upload_id.slice(0, 8)}… 开始提交（服务端 hold 3 秒），期间并发清理`);

    const commitPromise = api("POST", `/api/uploads/${created.upload_id}/commit`,
      { parts: [{ part_number: 1, digest }] }, { "X-Test-Hold-Seconds": "3" });
    await new Promise((r) => setTimeout(r, 800));
    const sweep = await api("POST", "/api/admin/sweep", {});
    const skipped = !sweep.events.some((e) => e.upload_id === created.upload_id);
    log(skipped ? "ok" : "err",
      skipped ? "清理执行时提交正在进行：COMMITTING/持锁的上传被跳过，分段未被误删" : "异常：清理误删了提交中的上传！");
    const result = await commitPromise;
    log("ok", `持锁提交最终成功，对象 sha256=${short16(result.object_digest)}…，可在对象列表中看到`);
    await refreshAll();
  } catch (e) { log("err", `持锁演示失败: ${e.message}`); }
});

$("sweepBtn").addEventListener("click", async () => {
  try {
    const result = await api("POST", "/api/admin/sweep", {});
    log(result.removed ? "warn" : "ok",
      result.removed ? `手动清理移除了 ${result.removed} 个超时上传` : "手动清理：没有到期的 OPEN 上传（其余受保护）");
    await refreshAll();
  } catch (e) { log("err", `清理失败: ${e.message}`); }
});

$("refreshBtn").addEventListener("click", refreshAll);

async function refreshAll() {
  try {
    const [{ uploads }, { objects }, { events }] = await Promise.all([
      api("GET", "/api/uploads"),
      api("GET", "/api/objects"),
      api("GET", "/api/admin/sweeps"),
    ]);
    $("uploadRows").innerHTML = uploads.map((u) => `
      <tr>
        <td><code>${u.upload_id.slice(0, 8)}</code></td>
        <td>${u.key}</td>
        <td><span class="pill ${u.state}">${u.state}</span></td>
        <td>${u.part_count}</td>
        <td>${fmtTime(u.expires_at)}</td>
      </tr>`).join("") || '<tr><td colspan="5" style="color:var(--muted)">暂无</td></tr>';

    $("objectRows").innerHTML = objects.map((o) => `
      <tr>
        <td>${o.key}</td><td>${o.size}</td><td>${o.part_count}</td>
        <td><code>${short16(o.object_digest)}</code></td>
      </tr>`).join("") || '<tr><td colspan="4" style="color:var(--muted)">暂无</td></tr>';

    $("sweepLog").textContent = events.length
      ? events.slice().reverse().map((e) => JSON.stringify(e)).join("\n")
      : "（暂无）";
  } catch (e) {
    log("err", `刷新列表失败: ${e.message}`);
  }
}

refreshAll();
setInterval(refreshAll, 2000);
log("ok", "页面已就绪，请选择样例文件开始（建议先用文本/小压缩包，分段大小选 64 KiB 观察多段）");
