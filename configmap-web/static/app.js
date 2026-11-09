const $ = (id) => document.getElementById(id);

const SAMPLE = `# 示例：一个包含内嵌配置的 ConfigMap
apiVersion: v1
kind: ConfigMap
metadata:
  name: app-config
  namespace: default
  labels:
    app: demo
data:
  app.yaml: |
    server:
        port: 8080
        host: 0.0.0.0
    logging:
        level: info
  settings.json: |
    {"debug":true,"retry":3,"endpoints":["a","b"]}
  nginx.conf: |
    server {
      listen 80;
      server_name example.com;
    }
`;

function setStatus(text, cls) {
  const el = $("status");
  el.textContent = text || "";
  el.className = "status " + (cls || "");
}

function escapeHtml(s) {
  return String(s).replace(/[&<>"]/g, (c) => ({ "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;" }[c]));
}

function showMessages(htmlList) {
  $("messages").innerHTML = htmlList.join("");
}

let currentErrors = []; // 当前渲染的错误条目（供定位/修复按钮引用）

function options() {
  return {
    indent: $("optIndent").value, // "auto" 或 "2"~"8"
    strict: $("optStrict").checked,
    formatEmbedded: $("optEmbedded").checked,
    sortTopLevel: $("optSort").checked,
  };
}

async function post(url, payload) {
  const resp = await fetch(url, {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify(payload),
  });
  return resp.json();
}

function renderErrors(errors) {
  currentErrors = [];
  return errors.map((e) => {
    const loc = e.line ? `<span class="loc">行 ${e.line}:${e.column || 1}</span>` : "";
    return `<div class="msg error">${loc}${escapeHtml(e.message)}</div>`;
  });
}

function renderValidateResults(data) {
  currentErrors = [];
  const html = [];
  const renderOne = (r, prefix, docNo, basePath) => {
    const title = `${r.apiVersion || "?"}/${r.kind || "?"}`;
    if (r.status === "valid") {
      html.push(`<div class="msg ok">${prefix}${escapeHtml(title)} ✓ 校验通过</div>`);
    } else if (r.status === "unknown") {
      html.push(`<div class="msg warn">${prefix}${escapeHtml(title)} — ${escapeHtml(r.message || "未找到 schema")}</div>`);
    } else {
      html.push(`<div class="msg error">${prefix}${escapeHtml(title)} ✗ ${r.errors.length} 个问题</div>`);
      r.errors.forEach((e) => {
        const eid = currentErrors.length;
        currentErrors.push({ line: e.line, fix: e.fix, document: docNo, basePath });
        const btns = [];
        if (e.line) btns.push(`<button class="mini" data-loc="${eid}" title="跳转到输入框对应行">定位</button>`);
        if (e.fix) btns.push(`<button class="mini fix" data-fix="${eid}" title="自动修复此处（修复前可先定位确认）">${escapeHtml(e.fix.label)}</button>`);
        const actions = btns.length ? `<span class="actions">${btns.join("")}</span>` : "";
        html.push(`<div class="msg error">${prefix}<span class="path">${escapeHtml(e.path)}</span>${escapeHtml(e.message)}${actions}</div>`);
      });
    }
  };
  (data.results || []).forEach((r) => {
    const prefix = `<span class="doc">[文档 ${r.document}]</span>`;
    renderOne(r, prefix, r.document, []);
    (r.items || []).forEach((sub, idx) => {
      const itemIdx = sub.itemIndex !== undefined ? sub.itemIndex : idx;
      renderOne(sub, `${prefix}<span class="doc">└ items[${itemIdx}]</span>`, r.document, ["items", itemIdx]);
    });
  });
  const fixable = currentErrors.filter((e) => e.fix).length;
  if (fixable > 0) {
    html.unshift(`<div class="msg warn">有 ${fixable} 处可自动修复：可逐条点击修复按钮自行决定，或 <button class="mini" id="btnFixAll">一键修复全部</button>（修复后请检查结果）</div>`);
  }
  return html;
}

async function doFormat() {
  const text = $("input").value;
  const o = options();
  const data = await post("/api/format", {
    yaml: text,
    indent: o.indent,
    formatEmbedded: o.formatEmbedded,
    sortTopLevel: o.sortTopLevel,
  });
  if (!data.ok) {
    setStatus("YAML 语法错误", "err");
    showMessages(renderErrors(data.errors || []));
    return false;
  }
  $("output").value = data.output;
  setStatus(`格式化完成（${data.documents} 个文档）`, "ok");
  showMessages([]);
  return true;
}

async function doValidate(sourceText) {
  const o = options();
  const data = await post("/api/validate", { yaml: sourceText, strict: o.strict });
  if (data.errors) {
    setStatus("YAML 语法错误", "err");
    showMessages(renderErrors(data.errors));
    return;
  }
  const html = renderValidateResults(data);
  const invalid = (data.results || []).filter((r) => r.status === "invalid").length;
  if (invalid === 0) {
    setStatus(`校验通过（Kubernetes ${data.k8sVersion}）`, "ok");
  } else {
    setStatus(`发现 ${invalid} 个不符合 Kubernetes ${data.k8sVersion} schema 的文档`, "err");
  }
  showMessages(html);
}

function jumpToLine(line) {
  const ta = $("input");
  const lines = ta.value.split("\n");
  if (!line || line < 1 || line > lines.length) return;
  let offset = 0;
  for (let i = 0; i < line - 1; i++) offset += lines[i].length + 1;
  ta.focus();
  ta.setSelectionRange(offset, offset + lines[line - 1].length);
  const lineHeight = parseFloat(getComputedStyle(ta).lineHeight) || 20;
  ta.scrollTop = Math.max(0, (line - 6) * lineHeight);
}

async function applyFix(entry) {
  try {
    const resp = await post("/api/fix", {
      yaml: $("input").value,
      fix: { ...entry.fix, document: entry.document, basePath: entry.basePath },
    });
    if (resp.ok) {
      $("input").value = resp.output;
      setStatus("已修复：" + (entry.fix.label || ""), "ok");
      scheduleLiveCheck(50);
    } else {
      setStatus("修复失败：" + (((resp.errors || [])[0] || {}).message || "未知错误"), "err");
    }
  } catch (e) {
    setStatus("修复请求失败: " + e.message, "err");
  }
}

async function fixAll() {
  const entries = currentErrors.filter((e) => e.fix);
  let applied = 0;
  for (const e of entries) {
    try {
      const resp = await post("/api/fix", {
        yaml: $("input").value,
        fix: { ...e.fix, document: e.document, basePath: e.basePath },
      });
      if (resp.ok) { $("input").value = resp.output; applied++; }
    } catch { /* 单条失败不影响其余 */ }
  }
  setStatus(`已自动修复 ${applied}/${entries.length} 处，请检查结果`, applied === entries.length ? "ok" : "err");
  scheduleLiveCheck(50);
}

// 消息区按钮（事件委托）：定位 / 单条修复 / 一键修复
$("messages").addEventListener("click", (ev) => {
  const t = ev.target;
  if (t.id === "btnFixAll") { fixAll(); return; }
  const loc = t.getAttribute("data-loc");
  if (loc != null) { jumpToLine((currentErrors[+loc] || {}).line); return; }
  const fx = t.getAttribute("data-fix");
  if (fx != null) { const entry = currentErrors[+fx]; if (entry) applyFix(entry); }
});

$("btnFormat").addEventListener("click", () => {
  doFormat().catch((e) => setStatus("请求失败: " + e.message, "err"));
});

$("btnValidate").addEventListener("click", () => {
  doValidate($("input").value).catch((e) => setStatus("请求失败: " + e.message, "err"));
});

$("btnBoth").addEventListener("click", async () => {
  try {
    const ok = await doFormat();
    if (ok) await doValidate($("output").value);
  } catch (e) {
    setStatus("请求失败: " + e.message, "err");
  }
});

$("btnCopy").addEventListener("click", async () => {
  const text = $("output").value || $("input").value;
  try {
    await navigator.clipboard.writeText(text);
    setStatus("已复制到剪贴板", "ok");
  } catch {
    $("output").value = text;
    $("output").select();
    document.execCommand("copy");
    setStatus("已复制到剪贴板", "ok");
  }
});

$("btnDownload").addEventListener("click", () => {
  const text = $("output").value || $("input").value;
  const blob = new Blob([text], { type: "text/yaml;charset=utf-8" });
  const a = document.createElement("a");
  a.href = URL.createObjectURL(blob);
  a.download = "configmap.yaml";
  a.click();
  URL.revokeObjectURL(a.href);
});

$("btnSample").addEventListener("click", () => { $("input").value = SAMPLE; scheduleLiveCheck(0); });
$("btnClear").addEventListener("click", () => {
  $("input").value = "";
  $("output").value = "";
  $("liveCheck").textContent = "";
  setStatus("");
  showMessages([]);
});

// 粘贴/输入时即时校验：先判断 YAML 语法，再对照 K8s schema
let checkTimer = null;
function scheduleLiveCheck(delay) {
  clearTimeout(checkTimer);
  checkTimer = setTimeout(liveCheck, delay);
}

async function liveCheck() {
  const text = $("input").value;
  const badge = $("liveCheck");
  if (!text.trim()) {
    badge.textContent = "";
    return;
  }
  try {
    const data = await post("/api/validate", { yaml: text, strict: $("optStrict").checked });
    if (data.errors) {
      const e = data.errors[0] || {};
      badge.textContent = e.line ? `✗ 语法错误：第 ${e.line} 行` : "✗ 语法错误";
      badge.className = "live-check err";
      setStatus("YAML 语法错误，请先修正后再格式化", "err");
      showMessages(renderErrors(data.errors));
      return;
    }
    const results = data.results || [];
    const invalid = results.filter((r) => r.status === "invalid").length;
    const unknown = results.filter((r) => r.status === "unknown").length;
    if (invalid > 0) {
      badge.textContent = `✗ ${invalid} 个文档不符合 K8s ${data.k8sVersion} schema`;
      badge.className = "live-check err";
      setStatus(`语法正确，发现 ${invalid} 个不合规文档`, "err");
      showMessages(renderValidateResults(data));
    } else if (unknown > 0) {
      badge.textContent = `✓ 语法正确（${unknown} 个文档无 v1.29 schema，仅做语法检查）`;
      badge.className = "live-check warn";
      setStatus("");
      showMessages([]);
    } else {
      badge.textContent = `✓ 语法正确，K8s ${data.k8sVersion} 校验通过`;
      badge.className = "live-check ok";
      setStatus("");
      showMessages([]);
    }
  } catch (e) {
    // 服务异常时不打断编辑
  }
}

$("input").addEventListener("input", () => scheduleLiveCheck(600));
$("input").addEventListener("paste", () => scheduleLiveCheck(50));
$("optStrict").addEventListener("change", () => scheduleLiveCheck(100));

// 启动时检查后端与 schema 是否就绪
fetch("/api/healthz")
  .then((r) => r.json())
  .then((d) => {
    $("k8sVer").textContent = d.k8sVersion || "v1.29";
    if (d.version) $("appVer").textContent = d.version;
    if (!d.schemaFiles) {
      setStatus("警告：未检测到 K8s schema 文件，校验功能不可用（格式化不受影响）", "err");
    }
  })
  .catch(() => setStatus("无法连接后端服务", "err"));
