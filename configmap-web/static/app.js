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
        const onOut = renderValidateResults.target === "output";
        currentErrors.push({ line: onOut ? null : e.line, outLine: onOut ? e.line : null, fix: onOut ? null : e.fix, document: docNo, basePath });
        const btns = [];
        if (e.line) btns.push(`<button class="mini" data-loc="${eid}" title="跳转到输入框对应行">定位</button>`);
        if (e.fix && renderValidateResults.target !== "output") btns.push(`<button class="mini fix" data-fix="${eid}" title="自动修复此处（修复前可先定位确认）">${escapeHtml(e.fix.label)}</button>`);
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

async function doValidate(sourceText, target) {
  renderValidateResults.target = target || "input";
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

// 定位：在指定输入框滚动到某行并高亮（左右两侧可同时高亮）
const hlState = { input: 0, output: 0 };
function placeHl(which) {
  const ta = $(which), hl = $(which === "input" ? "hlInput" : "hlOutput");
  const line = hlState[which];
  if (!line) { hl.style.display = "none"; return; }
  const cs = getComputedStyle(ta);
  const lh = parseFloat(cs.lineHeight) || 20;
  const top = parseFloat(cs.paddingTop) + (line - 1) * lh - ta.scrollTop;
  hl.style.top = top + "px";
  hl.style.height = lh + "px";
  hl.style.display = top + lh < 0 || top > ta.clientHeight ? "none" : "block";
}
function jumpPane(which, line, select) {
  const ta = $(which);
  const lines = ta.value.split("\n");
  if (!line || line < 1 || line > lines.length) { hlState[which] = 0; placeHl(which); return; }
  const lh = parseFloat(getComputedStyle(ta).lineHeight) || 20;
  ta.scrollTop = Math.max(0, (line - 6) * lh);
  hlState[which] = line;
  placeHl(which);
  if (select) {
    let offset = 0;
    for (let i = 0; i < line - 1; i++) offset += lines[i].length + 1;
    ta.focus();
    ta.setSelectionRange(offset, offset + lines[line - 1].length);
    ta.scrollTop = Math.max(0, (line - 6) * lh);
    placeHl(which);
  }
}
function jumpTo(entry) {
  if (!entry) return;
  // 先定位右侧（不抢焦点），再定位并选中左侧
  if (entry.outLine) jumpPane("output", entry.outLine, false); else { hlState.output = 0; placeHl("output"); }
  if (entry.line) jumpPane("input", entry.line, true); else { hlState.input = 0; placeHl("input"); }
}
function jumpToLine(line) { jumpTo({ line }); }
["input", "output"].forEach((id) => {
  $(id).addEventListener("scroll", () => placeHl(id));
});
$("input").addEventListener("input", () => { hlState.input = 0; placeHl("input"); });
window.addEventListener("resize", () => { placeHl("input"); placeHl("output"); });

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
  if (loc != null) { jumpTo(currentErrors[+loc]); return; }
  const fx = t.getAttribute("data-fix");
  if (fx != null) { const entry = currentErrors[+fx]; if (entry) applyFix(entry); }
});

$("btnFormat").addEventListener("click", () => {
  doFormat().catch((e) => setStatus("请求失败: " + e.message, "err"));
});


$("btnBoth").addEventListener("click", async () => {
  try {
    const d = await post("/api/syntax", { yaml: $("input").value });
    currentErrors = [];
    const row = (e, cls, tag) => {
      const eid = currentErrors.length; currentErrors.push({ line: e.line });
      const loc = e.line ? `<span class="loc">行 ${e.line}${e.column ? ":" + e.column : ""}</span>` : "";
      const btn = e.line ? `<span class="actions"><button class="mini" data-loc="${eid}">定位</button></span>` : "";
      return `<div class="msg ${cls}">${loc}[${tag}] ${escapeHtml(e.message)}${btn}</div>`;
    };
    if (!d.ok) {
      setStatus(`YAML 语法错误 ${(d.errors || []).length} 处，请按行号修改后再格式化`, "err");
      showMessages((d.errors || []).map((e) => row(e, "error", "错误")).concat((d.warnings || []).map((e) => row(e, "info", "提示"))));
      return;
    }
    const ok = await doFormat();
    if (ok) {
      setStatus(`语法校验通过（${d.documents} 个文档），已格式化到右侧`, "ok");
      showMessages((d.warnings || []).map((e) => row(e, "info", "提示")));
    }
  } catch (e) { setStatus("请求失败: " + e.message, "err"); }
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
    if (currentMod === "k8s") {
      const d = await post("/api/syntax", { yaml: text });
      if (d.ok) { badge.textContent = `✓ YAML 语法正确（${d.documents} 个文档）`; badge.className = "live-check ok"; }
      else {
        const e = (d.errors || [])[0] || {};
        badge.textContent = e.line ? `✗ 语法错误：第 ${e.line} 行` : "✗ 语法错误";
        badge.className = "live-check err";
      }
      return;
    }
    // 没有 apiVersion/kind：视为只给了 data 内容，按 data 规则检查（值必须全是字符串）
    if (!/^apiVersion\s*:/m.test(text) && !/^kind\s*:/m.test(text)) {
      const d = await post("/api/datafix", { yaml: text });
      const fixes = (d.issues || []).length;
      const errs = (d.errors || []).length;
      if (errs > 0) {
        badge.textContent = `✗ data 内容：${errs} 处需手动处理`;
        badge.className = "live-check err";
      } else if (fixes > 0) {
        badge.textContent = `! data 内容：${fixes} 处不规范（如数字/布尔未加引号），点「data 校验/修复」`;
        badge.className = "live-check warn";
      } else {
        badge.textContent = `✓ data 内容：${d.keys} 个键，值均为字符串`;
        badge.className = "live-check ok";
      }
      setStatus("");
      showMessages([]);
      return;
    }
    renderValidateResults.target = "input";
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


// ---------------- v1.1.0：清洗粘贴内容 / 包装为 ConfigMap ----------------
function changeMsgs(changes, warnings) {
  const html = (changes || []).map((c) => `<div class="msg ok">[清洗] ${escapeHtml(c)}</div>`);
  (warnings || []).forEach((w) => html.push(`<div class="msg warn">[提示] ${escapeHtml(w)}</div>`));
  return html;
}

$("btnClean").addEventListener("click", async () => {
  try {
    const d = await post("/api/clean", { yaml: $("input").value });
    if (!d.ok) { setStatus("清洗失败", "err"); showMessages(renderErrors(d.errors || [])); return; }
    $("input").value = d.output;
    const html = changeMsgs(d.changes);
    if (d.syntaxError) {
      html.push(...renderErrors([d.syntaxError]));
      setStatus("已清洗，但仍有 YAML 语法错误，请按行号手动修改", "err");
    } else if (!d.isK8s) {
      html.push(`<div class="msg warn">内容不含 apiVersion/kind，属于普通配置，可点「包装为 ConfigMap」</div>`);
      setStatus(d.changed ? "已清洗，语法正确" : "无需清洗，语法正确", "ok");
    } else {
      setStatus(d.changed ? "已清洗" : "无需清洗", "ok");
    }
    showMessages(html);
    if (d.isK8s && !d.syntaxError) scheduleLiveCheck(50);
  } catch (e) { setStatus("请求失败: " + e.message, "err"); }
});

$("btnData").addEventListener("click", async () => {
  try {
    const d = await post("/api/datafix", { yaml: $("input").value, fileKey: $("fileKey").value });
    // 清洗改变了行结构时，把清洗后的原文写回左侧，保证左右行号对应
    if (d.inputChanged && d.cleaned) $("input").value = d.cleaned;
    $("output").value = d.output || "";
    hlState.input = 0; hlState.output = 0; placeHl("input"); placeHl("output");
    currentErrors = [];
    const html = changeMsgs(d.changes);
    if (d.inputChanged) html.unshift(`<div class="msg ok">[提示] 左侧原文已做基础清洗（转义/空行/缩进），以便左右行号一一对应</div>`);
    const row = (e, cls, tag) => {
      const eid = currentErrors.length; currentErrors.push({ line: e.line, outLine: e.outLine });
      const loc = e.line ? `<span class="loc">原 ${e.line} 行${e.outLine ? ` → 新 ${e.outLine} 行` : ""}</span>` : "";
      const btn = e.line ? `<span class="actions"><button class="mini" data-loc="${eid}">定位</button></span>` : "";
      return `<div class="msg ${cls}">${loc}[${tag}] ${escapeHtml(e.message)}${btn}</div>`;
    };
    (d.issues || []).forEach((e) => html.push(row(e, "warn", "已修复")));
    (d.errors || []).forEach((e) => html.push(row(e, "error", "需手动处理")));
    const what = d.mode === "configmap" ? "完整 ConfigMap" : d.mode === "file" ? `配置文件 → data.${d.fileKey}` : "data 内容";
    if (d.ok && d.mode === "file") {
      setStatus(`${what}：层级已原样保留，可直接复制右侧输出`, "ok");
    } else if (d.ok) {
      setStatus(`${what}：${d.keys} 个键，修复 ${(d.issues || []).length} 处，所有值均为字符串，可直接复制右侧输出`, "ok");
    } else {
      setStatus(`${what}：有 ${(d.errors || []).length} 处需手动处理（右侧已尽量修复）`, "err");
    }
    showMessages(html);
  } catch (e) { setStatus("请求失败: " + e.message, "err"); }
});

$("btnDeploy").addEventListener("click", async () => {
  try {
    const d = await post("/api/deployfix", { yaml: $("input").value, strict: $("optStrict").checked });
    if (d.inputChanged && d.cleaned) $("input").value = d.cleaned;
    $("output").value = d.output || "";
    hlState.input = 0; hlState.output = 0; placeHl("input"); placeHl("output");
    currentErrors = [];
    const html = changeMsgs(d.changes);
    const row = (e, cls, tag) => {
      const eid = currentErrors.length; currentErrors.push({ line: e.line, outLine: e.outLine });
      const parts = [];
      if (e.line) parts.push(`原 ${e.line} 行`);
      if (e.outLine) parts.push(`新 ${e.outLine} 行`);
      const loc = parts.length ? `<span class="loc">${parts.join(" → ")}</span>` : "";
      const btn = (e.line || e.outLine) ? `<span class="actions"><button class="mini" data-loc="${eid}">定位</button></span>` : "";
      return `<div class="msg ${cls}">${loc}[${tag}] ${escapeHtml(e.message)}${btn}</div>`;
    };
    (d.errors || []).forEach((e) => html.push(row(e, "error", "需手动处理")));
    (d.issues || []).forEach((e) => html.push(row(e, "warn", "已修复")));
    (d.warnings || []).forEach((e) => html.push(row(e, "info", "建议")));
    if (!d.output) {
      setStatus("Deployment/Service 校验失败", "err");
    } else if (d.ok) {
      const sm = d.summary ? `${d.summary.workloads} 个工作负载 + ${d.summary.services} 个 Service` : `${d.workloads} 个资源`;
      setStatus(`${sm}：修复 ${(d.issues || []).length} 处，建议 ${(d.warnings || []).length} 条，schema 校验通过，可复制右侧输出`, "ok");
    } else {
      const sm = d.summary ? `${d.summary.workloads} 个工作负载 + ${d.summary.services} 个 Service` : `${d.workloads} 个资源`;
      setStatus(`${sm}：修复 ${(d.issues || []).length} 处，仍有 ${(d.errors || []).length} 处需手动处理`, "err");
    }
    showMessages(html);
  } catch (e) { setStatus("请求失败: " + e.message, "err"); }
});

// ---------------- v1.6.0：左侧模块切换 ----------------
const MOD_PLACEHOLDER = {
  configmap: "粘贴开发给的 data 内容（KEY: 值 或有层级的配置文件），也可粘贴完整 ConfigMap …",
  deploy: "粘贴 Deployment / Service YAML，多个资源用 --- 分隔 …",
  k8s: "粘贴任意 K8s 资源 YAML（含 apiVersion / kind）…",
};
const MOD_SAMPLE = {
  deploy: `apiVersion: apps/v1
kind: Deployment
metadata:
  labels:
    app: $Service$
  name: $Service$
spec:
  selector:
    matchLabels:
      app: $Service$
  template:
    metadata:
      labels:
        app: $Service$
    spec:
      schedulerName: crane-scheduler
      containers:
      - name: $Service$
        image: $Service$
        envFrom:  # 批量导入环境变量
        - configMapRef:
            name: agent-router-env
        resources:
            requests:
              memory: "1000Mi"
              cpu: "1"
            limits:
              memory: "2200Mi"
              cpu: "2"
        tty: true
---
apiVersion: v1
kind: Service
metadata:
  name: $Service$
  labels:
    app: $Service$
spec:
  selector:
    app: $Service$
  type: NodePort
  ports:
  - name: $Service$
    port: 9000
    nodePort: {{.agentrouterPort}}
`,
};
let currentMod = localStorage.getItem("mod") || "configmap";
const modText = {};  // 每个模块各自保留输入/输出，切换不丢
function switchMod(mod) {
  if (!MOD_PLACEHOLDER[mod]) mod = "configmap";
  if (currentMod) modText[currentMod] = { i: $("input").value, o: $("output").value };
  currentMod = mod;
  localStorage.setItem("mod", mod);
  document.querySelectorAll(".nav-item").forEach((n) => n.classList.toggle("active", n.dataset.mod === mod));
  document.querySelectorAll(".mod").forEach((m) => { m.hidden = m.dataset.mod !== mod; });
  const t = modText[mod] || { i: "", o: "" };
  $("input").value = t.i; $("output").value = t.o;
  $("input").placeholder = MOD_PLACEHOLDER[mod];
  $("liveCheck").textContent = "";
  $("btnSample").hidden = mod !== "deploy";
  hlState.input = 0; hlState.output = 0; placeHl("input"); placeHl("output");
  setStatus(""); showMessages([]);
  if (t.i.trim()) scheduleLiveCheck(50);
}
document.querySelectorAll(".nav-item").forEach((n) => n.addEventListener("click", () => {
  if (n.dataset.mod !== currentMod) switchMod(n.dataset.mod);
}));
modText[currentMod] = { i: "", o: "" };
{ const m = currentMod; currentMod = null; switchMod(m); }

// 示例按模块给
$("btnSample").addEventListener("click", (ev) => {
  if (MOD_SAMPLE[currentMod]) {
    ev.stopImmediatePropagation();
    $("input").value = MOD_SAMPLE[currentMod];
    scheduleLiveCheck(0);
  }
}, true);

// 侧栏收起
$("btnCollapse").addEventListener("click", () => {
  const sb = $("sidebar"); sb.classList.toggle("mini");
  $("btnCollapse").innerHTML = sb.classList.contains("mini") ? "&raquo;" : "&laquo;";
  localStorage.setItem("sbMini", sb.classList.contains("mini") ? "1" : "");
});
if (localStorage.getItem("sbMini")) { $("sidebar").classList.add("mini"); $("btnCollapse").innerHTML = "&raquo;"; }

// 结果区折叠：有消息时自动展开
$("resultHead").addEventListener("click", () => {
  const f = $("resultBox").classList.toggle("folded");
  $("resultToggle").textContent = f ? "展开" : "收起";
});
new MutationObserver(() => {
  const has = $("messages").children.length > 0;
  $("resultToggle").style.visibility = has ? "visible" : "hidden";
  if (has) { $("resultBox").classList.remove("folded"); $("resultToggle").textContent = "收起"; }
}).observe($("messages"), { childList: true });

// Ctrl+Enter 执行当前模块主功能
document.addEventListener("keydown", (e) => {
  if (e.ctrlKey && e.key === "Enter") {
    e.preventDefault();
    ({ configmap: "btnData", deploy: "btnDeploy", k8s: "btnBoth" })[currentMod] && $(({ configmap: "btnData", deploy: "btnDeploy", k8s: "btnBoth" })[currentMod]).click();
  }
});

// ---------------- v1.7.0：行号 + YAML 语法高亮 + 问题行标记 ----------------
const esc = (s) => s.replace(/[&<>]/g, (c) => ({ "&": "&amp;", "<": "&lt;", ">": "&gt;" }[c]));
function hlValue(v) {
  if (!v) return "";
  let m = v.match(/^(.*?)(\s+#.*)$/);
  let tail = "";
  if (m && !/^["']/.test(v)) { v = m[1]; tail = `<span class="c">${esc(m[2])}</span>`; }
  const t = v.trim();
  let cls = "";
  if (/\{\{.*?\}\}|\$[A-Za-z_][\w.\-]*\$|\$\{[A-Za-z_][\w.\-]*\}/.test(t)) cls = "t";
  else if (/^["'].*["']$/.test(t)) cls = "s";
  else if (/^[-+]?(\d[\d_]*)?(\.\d+)?([eE][-+]?\d+)?$/.test(t) && /\d/.test(t)) cls = "n";
  else if (/^(true|false|yes|no|on|off|null|~)$/i.test(t)) cls = "b";
  else if (/^[|>][-+0-9]*$/.test(t)) cls = "p";
  return (cls ? `<span class="${cls}">${esc(v)}</span>` : esc(v)) + tail;
}
function hlLine(l) {
  if (/^\s*#/.test(l)) return `<span class="c">${esc(l)}</span>`;
  if (/^(---|\.\.\.)\s*$/.test(l)) return `<span class="d">${esc(l)}</span>`;
  const m = l.match(/^(\s*)(-\s+)?([^\s#'"{\[][^:#]*?|"[^"]*"|'[^']*')(\s*:)(\s+.*|$)/);
  if (m) {
    return esc(m[1]) + (m[2] ? `<span class="p">${esc(m[2])}</span>` : "") +
      `<span class="k">${esc(m[3])}</span><span class="p">${esc(m[4])}</span>` + hlValue(m[5]);
  }
  const d = l.match(/^(\s*)(-\s*)(.*)$/);
  if (d) return esc(d[1]) + `<span class="p">${esc(d[2])}</span>` + hlValue(d[3]);
  return esc(l);
}
const marks = { input: {}, output: {} };   // 行号 -> "err" | "warn"
function renderCode(which) {
  const ta = $(which);
  const syn = $(which === "input" ? "synInput" : "synOutput");
  const gut = $(which === "input" ? "gutInput" : "gutOutput");
  const text = ta.value;
  const lines = text.split("\n");
  const mk = marks[which];
  // 超大文本只显示行号不着色，避免卡顿
  const big = text.length > 300000;
  syn.innerHTML = '<span class="inner">' + lines.map((l, i) => {
    const body = big ? esc(l) : hlLine(l);
    const m = mk[i + 1];
    return m ? `<span class="${m === "err" ? "eline" : "wline"}">${body || " "}</span>` : body;
  }).join("\n") + "\n</span>";
  gut.innerHTML = lines.map((_, i) => {
    const m = mk[i + 1];
    return `<span class="ln${m ? " mark-" + m : ""}" data-ln="${i + 1}">${i + 1}</span>`;
  }).join("");
  syncScroll(which);
}
function syncScroll(which) {
  const ta = $(which);
  const syn = $(which === "input" ? "synInput" : "synOutput");
  const gut = $(which === "input" ? "gutInput" : "gutOutput");
  syn.firstChild && (syn.firstChild.style.transform = `translate(${-ta.scrollLeft}px, ${-ta.scrollTop}px)`);
  gut.scrollTop = ta.scrollTop;
}
let renderTimer = { input: null, output: null };
function scheduleRender(which, delay) {
  clearTimeout(renderTimer[which]);
  renderTimer[which] = setTimeout(() => renderCode(which), delay || 0);
}
["input", "output"].forEach((id) => {
  const ta = $(id);
  ta.addEventListener("scroll", () => syncScroll(id));
  ta.addEventListener("input", () => { marks[id] = {}; scheduleRender(id, 30); });
  // 程序写入 value 时也刷新
  const desc = Object.getOwnPropertyDescriptor(HTMLTextAreaElement.prototype, "value");
  Object.defineProperty(ta, "value", {
    get() { return desc.get.call(this); },
    set(v) { desc.set.call(this, v); scheduleRender(id, 0); },
  });
  // 点击行号 = 定位该行
  $(id === "input" ? "gutInput" : "gutOutput").addEventListener("click", (e) => {
    const n = +(e.target.dataset && e.target.dataset.ln);
    if (n) jumpPane(id, n, id === "input");
  });
});
// 根据当前消息里的行号标红/标黄
function collectMarks() {
  marks.input = {}; marks.output = {};
  document.querySelectorAll("#messages .msg").forEach((el) => {
    const lv = el.classList.contains("error") ? "err" : (el.classList.contains("warn") ? "warn" : null);
    if (!lv) return;
    const btn = el.querySelector("[data-loc]");
    let e = btn ? currentErrors[+btn.getAttribute("data-loc")] : null;
    if (!e) {
      const m = (el.textContent || "").match(/行\s*(\d+)/);
      if (m) e = { line: +m[1] };
    }
    if (!e) return;
    if (e.line && marks.input[e.line] !== "err") marks.input[e.line] = lv;
    if (e.outLine && marks.output[e.outLine] !== "err") marks.output[e.outLine] = lv;
  });
  renderCode("input"); renderCode("output");
}
new MutationObserver(collectMarks).observe($("messages"), { childList: true });
window.addEventListener("resize", () => { syncScroll("input"); syncScroll("output"); });
renderCode("input"); renderCode("output");
