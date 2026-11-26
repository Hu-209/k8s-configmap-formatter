# -*- coding: utf-8 -*-
"""ConfigMap 格式处理工具 —— YAML 格式化 + Kubernetes v1.29 Schema 校验"""
import io
import json
import os
import re
import textwrap
from functools import lru_cache

import jsonschema
from flask import Flask, jsonify, request, send_from_directory
from ruamel.yaml import YAML
from ruamel.yaml.comments import CommentedMap
from ruamel.yaml.scalarstring import LiteralScalarString, DoubleQuotedScalarString

BASE_DIR = os.path.dirname(os.path.abspath(__file__))
SCHEMA_DIR = os.path.join(BASE_DIR, "schemas", "v1.29-standalone-strict")
K8S_VERSION = "v1.29"
VERSION = "1.9.0"  # 工具版本号：每次迭代更新，并同步到压缩包名与镜像标签
TOP_KEY_ORDER = ("apiVersion", "kind", "metadata")
MAX_ERRORS = 100

app = Flask(__name__, static_folder="static", static_url_path="")
app.config["MAX_CONTENT_LENGTH"] = 8 * 1024 * 1024  # 请求体最大 8MB


def make_yaml(indent=2):
    """round-trip 模式：保留注释、键顺序与引号，仅重排缩进"""
    y = YAML()
    y.preserve_quotes = True
    y.width = 1_000_000  # 不自动折行
    y.indent(mapping=indent, sequence=indent + 2, offset=indent)
    return y


def yaml_error(err):
    """从 ruamel 的异常中提取行号/列号"""
    mark = getattr(err, "problem_mark", None)
    msg = getattr(err, "problem", None) or str(err).splitlines()[0]
    out = {"message": str(msg)}
    if mark is not None:
        out["line"] = mark.line + 1
        out["column"] = mark.column + 1
    return out


def format_embedded_configmap(doc, yaml_rt):
    """把 ConfigMap data 里内嵌的 JSON/YAML 字符串重新格式化，并以块标量（|）输出"""
    if not isinstance(doc, CommentedMap):
        return
    if str(doc.get("kind", "")).lower() != "configmap":
        return
    data = doc.get("data")
    if not isinstance(data, CommentedMap):
        return
    for key in list(data.keys()):
        val = data[key]
        if not isinstance(val, str) or "\n" not in val.strip():
            continue
        stripped = val.strip()
        new_text = None
        if stripped[0] in "{[":
            # 内嵌 JSON：美化输出
            try:
                new_text = json.dumps(json.loads(stripped), indent=2, ensure_ascii=False) + "\n"
            except Exception:
                new_text = None
        if new_text is None:
            # 内嵌 YAML：解析后按统一缩进重排（解析失败则保持原样）
            try:
                parsed = yaml_rt.load(val)
            except Exception:
                continue
            if not isinstance(parsed, (dict, list)) or not parsed:
                continue
            buf = io.StringIO()
            yaml_rt.dump(parsed, buf)
            new_text = buf.getvalue()
        data[key] = LiteralScalarString(new_text)


def reorder_top_keys(doc):
    """顶层字段按 apiVersion/kind/metadata 提前（注释随键移动）"""
    if not isinstance(doc, CommentedMap):
        return
    for key in reversed([k for k in TOP_KEY_ORDER if k in doc]):
        try:
            doc.move_to_end(key, last=False)
        except Exception:
            break


def detect_indent(text, default=2):
    """从原文推断缩进宽度：取第一个有缩进且非列表项的行"""
    for line in text.splitlines():
        stripped = line.strip()
        if not stripped or stripped.startswith("#"):
            continue
        m = re.match(r"^( +)(\S)", line)
        if m and m.group(2) != "-":
            return min(8, max(2, len(m.group(1))))
    return default


def schema_filename(api_version, kind):
    """apiVersion + kind -> yannh/kubernetes-json-schema 的文件名
    例: apps/v1 Deployment -> deployment-apps-v1.json
        networking.k8s.io/v1 Ingress -> ingress-networking-k8s-io-v1.json
        v1 ConfigMap -> configmap-v1.json
    """
    if not api_version or not kind:
        return None
    if "/" in api_version:
        group, version = api_version.split("/", 1)
    else:
        group, version = "", api_version
    name = str(kind).lower()
    if group:
        name += "-" + group.replace(".", "-")
    return f"{name}-{str(version).lower()}.json"


@lru_cache(maxsize=128)
def load_schema(filename):
    path = os.path.join(SCHEMA_DIR, filename)
    if not os.path.isfile(path):
        return None
    with open(path, "r", encoding="utf-8") as f:
        return json.load(f)


def err_path(err):
    p = "$"
    for part in err.absolute_path:
        if isinstance(part, int):
            p += f"[{part}]"
        elif str(part).isidentifier():
            p += f".{part}"
        else:
            p += f"[{part!r}]"
    return p


def resolve_node(node, path):
    """沿路径取值（round-trip / 安全解析结果均适用），失败返回 None"""
    try:
        for part in path:
            if isinstance(node, list) and isinstance(part, int):
                if part < 0 or part >= len(node):
                    return None
                node = node[part]
            elif isinstance(node, dict) and not isinstance(part, int) and part in node:
                node = node[part]
            else:
                return None
        return node
    except Exception:
        return None


def locate_line(rt_node, path, key=None):
    """在 round-trip 文档中定位路径对应的 1-based 行号；key 给定时定位到末端映射中的该键"""
    line = None
    if rt_node is None:
        return None
    try:
        node = rt_node
        for part in path:
            if isinstance(node, CommentedMap):
                line = node.lc.key(part)[0] + 1
                node = node[part]
            elif isinstance(node, list) and isinstance(part, int) and 0 <= part < len(node):
                try:
                    line = node.lc.item(part)[0] + 1
                except Exception:
                    pass
                node = node[part]
            else:
                return line
        if key is not None and isinstance(node, CommentedMap) and key in node:
            line = node.lc.key(key)[0] + 1
    except Exception:
        pass
    return line


def try_convert(value, expected):
    """尝试把字符串转为 schema 要求的类型，失败返回 None"""
    try:
        s = value.strip()
        if expected == "integer":
            return int(s)
        if expected == "number":
            return float(s)
        if expected == "boolean":
            low = s.lower()
            if low in ("true", "false"):
                return low == "true"
    except (ValueError, AttributeError):
        pass
    return None


def validate_resource(obj, strict, rt_node=None):
    api_version = obj.get("apiVersion")
    kind = obj.get("kind")
    result = {"kind": kind, "apiVersion": api_version, "status": "valid", "errors": []}
    if not api_version or not kind:
        result["status"] = "invalid"
        result["errors"].append({"path": "$", "message": "缺少 apiVersion 或 kind 字段"})
        return result
    filename = schema_filename(str(api_version), str(kind))
    schema = load_schema(filename) if filename else None
    if schema is None:
        result["status"] = "unknown"
        result["message"] = (
            f"未找到 {api_version}/{kind} 的 {K8S_VERSION} schema"
            "（可能是 CRD 或更高版本资源），仅校验了 YAML 语法"
        )
        return result
    validator_cls = jsonschema.validators.validator_for(schema)
    validator = validator_cls(schema)
    errors = sorted(validator.iter_errors(obj), key=lambda e: list(e.absolute_path))
    if not strict:
        # 非严格模式：忽略“未知字段”（additionalProperties: false 触发）错误
        errors = [e for e in errors if e.validator != "additionalProperties"]
    for e in errors[:MAX_ERRORS]:
        item = {"path": err_path(e), "message": e.message}
        path = list(e.absolute_path)
        line = None
        fix = None
        if e.validator == "additionalProperties":
            # 未知字段（如拼错的字段名）：建议删除
            fields = re.findall(r"'([^']+)'", e.message)
            if fields:
                fix = {"kind": "remove-fields", "path": path, "fields": fields,
                       "label": "删除 " + ", ".join(fields)}
                line = locate_line(rt_node, path, key=fields[0])
        elif e.validator == "type":
            # 类型写错（如 replicas: "3"）：建议转换类型
            expected = e.validator_value
            if isinstance(expected, list):
                expected = next((t for t in expected if t != "null"), None)
            current = resolve_node(obj, path)
            if expected == "string" and not isinstance(current, (dict, list)):
                sval = "" if current is None else (str(current).lower() if isinstance(current, bool) else str(current))
                fix = {"kind": "convert", "path": path, "value": sval, "toString": True,
                       "label": f"{json.dumps(current)} → \"{sval}\""}
            elif expected in ("integer", "number", "boolean") and isinstance(current, str):
                converted = try_convert(current, expected)
                if converted is not None:
                    fix = {"kind": "convert", "path": path, "value": converted,
                           "label": f"'{current}' → {json.dumps(converted)}"}
        if line is None:
            line = locate_line(rt_node, path)
        if line:
            item["line"] = line
        if fix:
            item["fix"] = fix
        result["errors"].append(item)
    if len(errors) > MAX_ERRORS:
        result["errors"].append(
            {"path": "$", "message": f"……其余 {len(errors) - MAX_ERRORS} 个错误从略"}
        )
    result["status"] = "invalid" if result["errors"] else "valid"
    return result


@app.route("/")
def index():
    return send_from_directory(app.static_folder, "index.html")


@app.route("/api/healthz")
def healthz():
    n = 0
    if os.path.isdir(SCHEMA_DIR):
        n = sum(1 for f in os.listdir(SCHEMA_DIR) if f.endswith(".json"))
    return jsonify({"ok": True, "version": VERSION, "k8sVersion": K8S_VERSION, "schemaFiles": n})


@app.route("/api/format", methods=["POST"])
def api_format():
    body = request.get_json(silent=True) or {}
    text = body.get("yaml", "")
    if not isinstance(text, str):
        text = ""

    # indent: "auto" 保持原缩进（自动推断），或 2~8 的空格数
    raw_indent = str(body.get("indent", "auto")).lower()
    if raw_indent in ("auto", "", "none"):
        indent = detect_indent(text)
    else:
        try:
            indent = min(8, max(2, int(raw_indent)))
        except ValueError:
            indent = 2
    fmt_embedded = bool(body.get("formatEmbedded", True))
    sort_top = bool(body.get("sortTopLevel", False))

    if not isinstance(text, str) or not text.strip():
        return jsonify({"ok": False, "errors": [{"message": "内容为空"}]})

    text, restore, phs = mask_placeholders(text)
    yaml_rt = make_yaml(indent)
    try:
        docs = list(yaml_rt.load_all(text))
    except Exception as e:
        return jsonify({"ok": False, "errors": [friendly_yaml_error(e)]})

    docs = [d for d in docs if d is not None]  # 丢弃空文档
    if not docs:
        return jsonify({"ok": False, "errors": [{"message": "没有有效的 YAML 文档"}]})

    for doc in docs:
        if sort_top:
            reorder_top_keys(doc)
        if fmt_embedded:
            format_embedded_configmap(doc, yaml_rt)

    buf = io.StringIO()
    yaml_rt.dump_all(docs, buf)
    return jsonify({"ok": True, "output": restore(buf.getvalue()), "documents": len(docs)})


@app.route("/api/validate", methods=["POST"])
def api_validate():
    body = request.get_json(silent=True) or {}
    text = body.get("yaml", "")
    strict = bool(body.get("strict", True))

    if not isinstance(text, str) or not text.strip():
        return jsonify({"ok": False, "errors": [{"message": "内容为空"}]})

    text, restore, phs = mask_placeholders(text)
    yaml_safe = YAML(typ="safe")
    yaml_safe.version = (1, 2)  # K8s 使用 YAML 1.2：on/yes/no 不再被当作布尔值
    try:
        docs = list(yaml_safe.load_all(text))
    except Exception as e:
        return jsonify({"ok": False, "errors": [friendly_yaml_error(e)]})

    # 再用 round-trip 解析一次，用于错误行号定位（注释/格式不影响校验，只取行号）
    yaml_rt = make_yaml()
    try:
        docs_rt = list(yaml_rt.load_all(text))
    except Exception:
        docs_rt = []

    results = []
    for i, doc in enumerate(docs):
        if doc is None:
            continue
        rt_doc = docs_rt[i] if i < len(docs_rt) else None
        item = {"document": i + 1}
        if not isinstance(doc, dict):
            item.update({
                "kind": None, "apiVersion": None, "status": "invalid",
                "errors": [{"path": "$", "message": "文档不是 Kubernetes 资源对象（应为 YAML 映射）"}],
            })
            results.append(item)
            continue
        # 支持 kind: List 的批量资源清单一并校验
        if str(doc.get("kind", "")).lower() == "list" and isinstance(doc.get("items"), list):
            rt_items = rt_doc.get("items") if isinstance(rt_doc, CommentedMap) else None
            subs = []
            for j, it in enumerate(doc["items"]):
                if not isinstance(it, dict):
                    continue
                rt_it = rt_items[j] if isinstance(rt_items, list) and j < len(rt_items) else None
                sub = validate_resource(it, strict, rt_it)
                sub["itemIndex"] = j
                subs.append(sub)
            item.update({
                "kind": "List", "apiVersion": doc.get("apiVersion"),
                "status": "invalid" if any(s["status"] == "invalid" for s in subs) else "valid",
                "items": subs, "errors": [],
            })
            results.append(item)
            continue
        item.update(validate_resource(doc, strict, rt_doc))
        results.append(item)

    def strip_ph(r):
        r["errors"] = [e for e in r.get("errors", []) if not (has_ph(e.get("message")) or has_ph(e.get("path")))]
        if r.get("status") == "invalid" and not r["errors"]:
            r["status"] = "valid"
        for sub in r.get("items", []) or []:
            strip_ph(sub)
        if r.get("items") is not None:
            r["status"] = "invalid" if any(x["status"] == "invalid" for x in r["items"]) else "valid"
        for k in ("kind", "apiVersion"):
            r[k] = restore(r.get(k))
    for r in results:
        strip_ph(r)
    ok = bool(results) and all(r["status"] in ("valid", "unknown") for r in results)
    return jsonify({"ok": ok, "results": results, "k8sVersion": K8S_VERSION, "placeholders": phs})


@app.route("/api/fix", methods=["POST"])
def api_fix():
    """对输入 YAML 应用单条自动修复（保留注释与原缩进），返回修复后的完整文本"""
    body = request.get_json(silent=True) or {}
    text = body.get("yaml", "")
    fix = body.get("fix") or {}
    if not isinstance(text, str) or not text.strip():
        return jsonify({"ok": False, "errors": [{"message": "内容为空"}]})

    kind = fix.get("kind")
    if kind not in ("remove-fields", "convert"):
        return jsonify({"ok": False, "errors": [{"message": "未知的修复类型"}]})
    try:
        doc_no = int(fix.get("document", 1))
    except (TypeError, ValueError):
        doc_no = 1
    full_path = list(fix.get("basePath") or []) + list(fix.get("path") or [])

    yaml_rt = make_yaml(detect_indent(text))
    try:
        docs = list(yaml_rt.load_all(text))
    except Exception as e:
        return jsonify({"ok": False, "errors": [yaml_error(e)]})
    if not (1 <= doc_no <= len(docs)):
        return jsonify({"ok": False, "errors": [{"message": "文档序号超出范围"}]})
    doc = docs[doc_no - 1]

    try:
        if kind == "remove-fields":
            node = resolve_node(doc, full_path)
            removed = []
            if isinstance(node, CommentedMap):
                for f in fix.get("fields", []):
                    if f in node:
                        del node[f]
                        removed.append(f)
            if not removed:
                return jsonify({"ok": False, "errors": [{"message": "未找到要删除的字段（内容可能已变化，请重新校验后再修复）"}]})
        else:  # convert
            if not full_path:
                return jsonify({"ok": False, "errors": [{"message": "修复路径为空"}]})
            parent = resolve_node(doc, full_path[:-1])
            key = full_path[-1]
            if not isinstance(parent, CommentedMap) or key not in parent:
                return jsonify({"ok": False, "errors": [{"message": "未找到要修改的字段（内容可能已变化，请重新校验后再修复）"}]})
            val = fix.get("value")
            parent[key] = DoubleQuotedScalarString(val) if fix.get("toString") else val
    except Exception as e:
        return jsonify({"ok": False, "errors": [{"message": f"修复失败：{e}"}]})

    buf = io.StringIO()
    yaml_rt.dump_all([d for d in docs if d is not None], buf)
    return jsonify({"ok": True, "output": buf.getvalue()})


# ---------------- v1.1.0：粘贴内容清洗 + 包装为 ConfigMap ----------------
# 从聊天工具 / Markdown / 网页复制的配置常带有：Markdown 转义（\# \_）、不换行空格、
# 全角空格、零宽字符、Tab 缩进、整体多一层缩进、行尾空格、key=value 写法等，
# 这些都会导致 YAML 解析失败或放进 ConfigMap data 后格式错乱。
MD_ESCAPE_RE = re.compile(r"\\([#_*`\[\]{}()<>|~!+\-])")
ZERO_WIDTH_RE = re.compile("[\u200b\u200c\u200d\u2060\ufeff]")
ODD_SPACE_RE = re.compile("[\u00a0\u1680\u2000-\u200a\u202f\u205f\u3000]")
KEY_EQ_RE = re.compile(r"^(\s*)([A-Za-z_][\w.\-]*)\s*=\s*(\S.*)$")
QUOTE_MAP = str.maketrans({"\u201c": '"', "\u201d": '"', "\u2018": "'", "\u2019": "'"})
DNS1123_RE = re.compile(r"^[a-z0-9]([-a-z0-9]*[a-z0-9])?(\.[a-z0-9]([-a-z0-9]*[a-z0-9])?)*$")
CM_KEY_RE = re.compile(r"^[-._a-zA-Z0-9]+$")


def clean_text(text, fix_key_equals=True):
    """清洗粘贴的配置文本，返回 (清洗后文本, 变更说明列表)"""
    changes = []
    t = text.replace("\r\n", "\n").replace("\r", "\n")

    n = len(ZERO_WIDTH_RE.findall(t))
    if n:
        t = ZERO_WIDTH_RE.sub("", t)
        changes.append(f"删除零宽字符/BOM {n} 个")
    n = len(ODD_SPACE_RE.findall(t))
    if n:
        t = ODD_SPACE_RE.sub(" ", t)
        changes.append(f"不换行空格/全角空格替换为普通空格 {n} 个")
    n = sum(t.count(c) for c in "\u201c\u201d\u2018\u2019")
    if n:
        t = t.translate(QUOTE_MAP)
        changes.append(f"中文引号替换为英文引号 {n} 个")
    n = len(MD_ESCAPE_RE.findall(t))
    if n:
        t = MD_ESCAPE_RE.sub(r"\1", t)
        changes.append(f"去除 Markdown 转义（如 \\# \\_）{n} 处")

    lines = t.split("\n")
    tab_lines = 0
    for i, line in enumerate(lines):
        m = re.match(r"^[ \t]*", line)
        lead = m.group(0)
        if "\t" in lead:
            lines[i] = lead.replace("\t", "  ") + line[len(lead):]
            tab_lines += 1
    if tab_lines:
        changes.append(f"行首 Tab 替换为 2 个空格 {tab_lines} 行")

    trail = sum(1 for l in lines if l != l.rstrip())
    lines = [l.rstrip() for l in lines]
    if trail:
        changes.append(f"去除行尾空格 {trail} 行")

    if fix_key_equals:
        fixed = []
        in_block = None  # 块标量（| 或 >）内部不处理
        for i, line in enumerate(lines):
            indent = len(line) - len(line.lstrip(" "))
            if in_block is not None:
                if line.strip() == "" or indent > in_block:
                    continue
                in_block = None
            if re.search(r":\s*[|>][-+0-9]*\s*(#.*)?$", line):
                in_block = indent
                continue
            if line.lstrip().startswith("#") or ":" in line.split("=", 1)[0]:
                continue
            m = KEY_EQ_RE.match(line)
            if m:
                lines[i] = f"{m.group(1)}{m.group(2)}: {m.group(3)}"
                fixed.append(i + 1)
        if fixed:
            changes.append("key=value 改为 key: value，行 " + ", ".join(map(str, fixed[:20])))

    # 聊天工具复制常出现「每行之间夹一个空行」：空行占比过高时，单个空行删除、连续空行保留一个
    nonblank = sum(1 for l in lines if l)
    blank = len(lines) - nonblank
    if nonblank >= 4 and blank >= nonblank * 0.6:
        out, i, removed = [], 0, 0
        while i < len(lines):
            if lines[i] == "":
                j = i
                while j < len(lines) and lines[j] == "":
                    j += 1
                if j - i >= 2 and out:
                    out.append("")
                removed += (j - i) - (1 if j - i >= 2 and out else 0)
                i = j
            else:
                out.append(lines[i]); i += 1
        lines = out
        changes.append(f"折叠粘贴产生的隔行空行 {removed} 行")

    t = "\n".join(lines).strip("\n")
    # 整体多余缩进：只按非注释行计算最小缩进（顶格的注释行不影响判断）
    tl = t.split("\n")
    removed = min((len(l) - len(l.lstrip(" ")) for l in tl
                   if l.strip() and not l.lstrip().startswith("#")), default=0)
    if removed:
        tl = [l[removed:] if l[:removed].strip() == "" else l.lstrip(" ") for l in tl]
        changes.append(f"去除整体多余缩进 {removed} 个空格")
        t = "\n".join(tl)
    return t + "\n" if t else "", changes


def restore_sections(text):
    """缩进全丢的层级配置：空值的键（如 run:）视为区块，其后的键缩进 2 格归入该区块。
    全大写键（环境变量风格）或已有缩进的内容不处理。返回 (文本, 是否恢复)"""
    lines = text.rstrip("\n").split("\n")
    keyre = re.compile(r"^([A-Za-z_][\w.\-]*)\s*:(\s*)(.*)$")
    keys = [keyre.match(l) for l in lines if keyre.match(l)]
    if not keys or any(l.startswith(" ") and l.strip() for l in lines):
        return text, False
    if all(re.match(r"^[A-Z0-9_.\-]+$", m.group(1)) for m in keys):
        return text, False
    if not any(m.group(3).strip() == "" for m in keys):
        return text, False
    out, in_sec, pending = [], False, []
    for l in lines:
        m = keyre.match(l)
        if not l.strip() or l.startswith("#"):
            pending.append(l); continue
        if m and m.group(3).strip() == "":
            out += pending; pending = []
            out.append(l); in_sec = True
        else:
            pre = "  " if in_sec else ""
            out += [(pre + c) if c else c for c in pending]; pending = []
            out.append(pre + l)
    out += pending
    return "\n".join(out) + "\n", True


TPL_RE = re.compile(r"^(\s*(?:-\s+)?(?:[^\s#:][^:]*:\s+|-\s+))(\{\{.*\}\}|\$\{\{.*\}\})\s*(#.*)?$")


def quote_templates(text):
    """把未加引号的 {{ xxx }} 模板占位符加上双引号。
    不加引号时 YAML 会把 {{ }} 当作「以映射为键的映射」，导致 found unhashable key。
    返回 (新文本, 行号列表)"""
    lines = text.split("\n")
    hit = []
    for i, l in enumerate(lines):
        m = TPL_RE.match(l)
        if m:
            v = m.group(2).replace("\\", "\\\\").replace('"', '\\"')
            lines[i] = f'{m.group(1)}"{v}"' + (("  " + m.group(3)) if m.group(3) else "")
            hit.append(i + 1)
    return "\n".join(lines), hit


def friendly_yaml_error(e):
    err = yaml_error(e)
    if "unhashable" in str(e):
        err["message"] = ("第 %s 行有未加引号的 {{ }} / { } 写法，被 YAML 当成了映射键。"
                          "如果是模板占位符，请给整个值加双引号，例如 value: \"{{ PASSWORD }}\"" % err.get("line", "?"))
    return err


# ---- v1.8.0：发布平台占位符（$Service$、{{.xxxPort}}、${VAR}）按变量处理 ----
PH_RE = re.compile(r"\$\{\{.*?\}\}|\{\{.*?\}\}|\$[A-Za-z_][\w.\-]*\$|\$\{[A-Za-z_][\w.\-]*\}")
PH_TOKEN_RE = re.compile(r"tplph(\d+)x")


def mask_placeholders(text):
    """把占位符替换为合法的临时值 tplphNx（小写字母数字，可通过名称/端口名等格式检查），
    返回 (替换后文本, 还原函数, 占位符列表)。同一行内替换，行号不变。"""
    found = []
    index = {}

    def rep(m):
        ph = m.group(0)
        if ph not in index:
            index[ph] = len(found)
            found.append(ph)
        return f"tplph{index[ph]}x"

    masked = PH_RE.sub(rep, text)

    def restore(t):
        if not found or not isinstance(t, str):
            return t
        return PH_TOKEN_RE.sub(lambda m: found[int(m.group(1))] if int(m.group(1)) < len(found) else m.group(0), t)

    return masked, restore, found


def has_ph(v):
    return isinstance(v, str) and "tplph" in v


def looks_like_k8s(text):
    return bool(re.search(r"^apiVersion\s*:", text, re.M) and re.search(r"^kind\s*:", text, re.M))


@app.route("/api/clean", methods=["POST"])
def api_clean():
    body = request.get_json(silent=True) or {}
    text = body.get("yaml", "")
    if not isinstance(text, str) or not text.strip():
        return jsonify({"ok": False, "errors": [{"message": "内容为空"}]})
    out, changes = clean_text(text, bool(body.get("fixKeyEquals", True)))
    syntax = None
    try:
        list(make_yaml().load_all(out))
    except Exception as e:
        syntax = yaml_error(e)
    return jsonify({"ok": True, "output": out, "changes": changes,
                    "changed": out != text, "syntaxError": syntax, "isK8s": looks_like_k8s(out)})


# ---------------- v1.2.0：ConfigMap data 校验与修复 ----------------
# K8s 要求 data 下所有值都是字符串；数字/布尔/空值会导致
# "json: cannot unmarshal number into Go struct field ConfigMap.data of type string"
DATA_LINE_RE = re.compile(r"^(\s*)([^\s:#=][^:=]*?)\s*(:|=)\s?(.*)$")
NEED_QUOTE_RE = re.compile(r"^(?:[-+]?(\d[\d_]*)?(\.\d*)?([eE][-+]?\d+)?|0x[0-9a-fA-F]+|0o[0-7]+|true|false|yes|no|on|off|y|n|null|~)$", re.I)


def quote_value(raw):
    """把原始值文本转为双引号字符串，返回 (新文本, 问题说明或 None)"""
    v = raw.strip()
    comment = ""
    if v and v[0] not in "\"'":
        m = re.search(r"\s+#", v)
        if m:
            comment, v = "  " + v[m.start():].strip(), v[:m.start()].rstrip()
    if v.startswith('"') and v.endswith('"') and len(v) >= 2:
        return v + comment, None
    if v.startswith("'") and v.endswith("'") and len(v) >= 2:
        inner = v[1:-1].replace("''", "'")
        return json.dumps(inner, ensure_ascii=False) + comment, None
    if v == "" or v in ("~", "null", "Null", "NULL"):
        return '""' + comment, "空值/null 不是字符串，已改为 \"\""
    reason = None
    if NEED_QUOTE_RE.match(v):
        reason = f"值 {v} 会被解析为数字/布尔，已加引号"
    return json.dumps(v, ensure_ascii=False) + comment, reason


def fix_data_lines(lines, base_line=1):
    """逐行修复 data 区域。返回 (新行列表, 问题列表, 错误列表)"""
    out, issues, errors, seen = [], [], [], {}
    block_indent = None
    for idx, line in enumerate(lines):
        ln = base_line + idx
        if block_indent is not None:
            if line.strip() == "" or len(line) - len(line.lstrip(" ")) > block_indent:
                out.append(line); continue
            block_indent = None
        st = line.strip()
        if st == "":
            out.append(""); continue
        if st.startswith("#"):
            if line != "  " + st:
                issues.append({"line": ln, "message": "注释缩进与键不一致，已对齐"})
            out.append("  " + st); continue
        m = DATA_LINE_RE.match(line)
        if not m:
            errors.append({"line": ln, "message": f"无法识别的行：{st}（应为 KEY: \"值\"）"})
            out.append(line); continue
        ind, key, sep, raw = m.groups()
        key = key.strip().strip("\"'")
        if sep == "=":
            issues.append({"line": ln, "message": f"{key} 使用了 = ，已改为 :"})
        if ind != "  ":
            issues.append({"line": ln, "message": f"{key} 缩进为 {len(ind)} 个空格，已统一为 2"})
        if not CM_KEY_RE.match(key) or len(key) > 253:
            errors.append({"line": ln, "message": f"键名 {key!r} 不合法：只能用字母、数字、- _ ."})
        if key in seen:
            errors.append({"line": ln, "message": f"键 {key} 重复（第一次出现在第 {seen[key]} 行），K8s 会只保留最后一个；如果这是有层级的配置文件，可能复制时丢了缩进，请恢复缩进后再修复"})
        seen[key] = ln
        if re.match(r"^[|>][-+0-9]*\s*(#.*)?$", raw.strip()):
            out.append(f"  {key}: {raw.strip()}")
            block_indent = len(ind); continue
        val, reason = quote_value(raw)
        if reason:
            issues.append({"line": ln, "message": f"{key}：{reason}"})
        out.append(f"  {key}: {val}")
    return out, issues, errors


@app.route("/api/datafix", methods=["POST"])
def api_datafix():
    """校验并修复 ConfigMap data：支持完整 ConfigMap，也支持只给 data 内容"""
    body = request.get_json(silent=True) or {}
    text = body.get("yaml", "")
    if not isinstance(text, str) or not text.strip():
        return jsonify({"ok": False, "errors": [{"message": "内容为空"}]})
    cleaned, changes = clean_text(text, fix_key_equals=False)
    lines = cleaned.rstrip("\n").split("\n")

    # ---- 有层级的配置文件（如 run:/source: 下再挂子键）：整体作为一个文件放进 data.<键名>: | ----
    has_header = any(re.match(r"^data\s*:\s*$", l) for l in lines)
    if not has_header and not looks_like_k8s(cleaned):
        nested_src, nchanges = clean_text(text, fix_key_equals=True)
        nested_src, restored = restore_sections(nested_src)
        if restored:
            nchanges.append("检测到缩进丢失：已把 run:/source: 等空值键视为区块，其下的键缩进 2 格归入（请核对层级）")
        try:
            nested_obj = YAML(typ="safe").load(nested_src)
        except Exception:
            nested_obj = None
        if isinstance(nested_obj, dict) and any(isinstance(v, (dict, list)) for v in nested_obj.values()):
            file_key = str(body.get("fileKey") or "config.yaml").strip()
            if not CM_KEY_RE.match(file_key):
                return jsonify({"ok": False, "errors": [{"message": f"配置文件键名 {file_key!r} 不合法：只能用字母、数字、- _ ."}]})
            src_lines = nested_src.rstrip("\n").split("\n")
            ind = "|4" if src_lines and src_lines[0].startswith(" ") else "|"
            out_lines = ["data:", f"  {file_key}: {ind}"] + [("    " + l) if l else "" for l in src_lines]
            out = "\n".join(out_lines) + "\n"
            issues = [{"line": 1, "outLine": 2,
                       "message": f"检测到有层级的配置文件，已整体放入 data.{file_key}（| 块原样保留层级、注释和引号；文件内的数字/布尔无需加引号）"}]
            errors = []
            try:
                chk = YAML(typ="safe").load(out)["data"][file_key]
                if chk.rstrip("\n") != nested_src.rstrip("\n"):
                    errors.append({"message": "生成后内容与原文存在差异，请人工核对"})
            except Exception as e:
                errors.append(yaml_error(e))
            return jsonify({"ok": not errors, "mode": "file", "fileKey": file_key, "output": out,
                            "changes": nchanges, "cleaned": nested_src,
                            "inputChanged": nested_src.rstrip("\n") != text.replace("\r\n", "\n").rstrip("\n"),
                            "issues": issues, "errors": errors, "keys": 1})

    # 找 data: 段（顶格的 data: 到下一个顶格键）
    start = next((i for i, l in enumerate(lines) if re.match(r"^data\s*:\s*$", l)), None)
    if start is not None:
        end = next((i for i in range(start + 1, len(lines))
                    if lines[i] and not lines[i].startswith((" ", "#"))), len(lines))
        head, body_lines, tail = lines[:start + 1], lines[start + 1:end], lines[end:]
        # data 段尾部空行留给后面
        while body_lines and body_lines[-1] == "":
            body_lines.pop(); tail = [""] + tail
        mode = "configmap"
    else:
        head, body_lines, tail = [], lines, []
        mode = "data"
    new_body, issues, errors = fix_data_lines(body_lines, base_line=len(head) + 1)
    if start is None:
        # 只给 data 内容时整体都要缩进，逐行的缩进提示没有意义，合并为一条
        issues = [it for it in issues if "缩进" not in it["message"]]
    offset = 0  # 输出行号 = 输入（清洗后）行号 + offset
    if mode == "data":
        # 只给 data 内容（通常顶格、无 data:）：补上 data: 并把所有键缩进到 data 下
        head = ["data:"]
        offset = 1
        issues.insert(0, {"line": 1, "message": "缺少 data: ，已补上，并把所有键缩进 2 格放到 data 下"})
    for it in issues + errors:
        if it.get("line"):
            it["outLine"] = it["line"] + offset
    out = "\n".join(head + new_body + tail).rstrip("\n") + "\n"

    # 自检：结果必须可解析，且 data 下全部为字符串
    try:
        parsed = YAML(typ="safe").load(out)
        data = parsed.get("data")
        if data is None:
            data = {}
        if not isinstance(data, dict):
            errors.append({"message": "data 不是 键: 值 的映射"})
        else:
            for k, v in data.items():
                if not isinstance(v, str):
                    errors.append({"message": f"{k} 的值仍不是字符串：{v!r}"})
    except Exception as e:
        errors.append(yaml_error(e))
    return jsonify({"ok": not errors, "mode": mode, "output": out, "changes": changes,
                    "cleaned": cleaned, "inputChanged": cleaned.rstrip("\n") != text.replace("\r\n", "\n").rstrip("\n"),
                    "issues": issues, "errors": errors, "keys": len([l for l in new_body if l.strip() and not l.strip().startswith("#")])})


# ---------------- v1.5.0：Deployment 校验与修复 ----------------
WORKLOAD_KINDS = ("deployment", "statefulset", "daemonset")
OLD_API = ("extensions/v1beta1", "apps/v1beta1", "apps/v1beta2")
PULL_POLICY = {"always": "Always", "ifnotpresent": "IfNotPresent", "never": "Never"}
QTY_RE = re.compile(r"^([0-9.]+)\s*([A-Za-z]*)$")
QTY_MUL = {"": 1, "m": 1e-3, "k": 1e3, "M": 1e6, "G": 1e9, "T": 1e12, "P": 1e15, "E": 1e18,
           "Ki": 2**10, "Mi": 2**20, "Gi": 2**30, "Ti": 2**40, "Pi": 2**50, "Ei": 2**60}
BAD_UNIT = {"mb": "Mi", "m b": "Mi", "gb": "Gi", "kb": "Ki", "tb": "Ti", "mib": "Mi", "gib": "Gi", "kib": "Ki", "g": "Gi"}
PORT_NAME_RE = re.compile(r"^[a-z0-9]([-a-z0-9]*[a-z0-9])?$")


def parse_qty(v):
    m = QTY_RE.match(str(v).strip())
    if not m or m.group(2) not in QTY_MUL:
        return None
    try:
        return float(m.group(1)) * QTY_MUL[m.group(2)]
    except ValueError:
        return None


def fix_workload(doc, add):
    """对单个 Deployment/StatefulSet/DaemonSet 应用检查与修复。add(level, path, msg)"""
    kind = str(doc.get("kind"))
    if str(doc.get("apiVersion")) in OLD_API:
        add("fixed", ["apiVersion"], f"apiVersion {doc.get('apiVersion')} 已在 K8s 1.16 移除，已改为 apps/v1")
        doc["apiVersion"] = "apps/v1"
    meta = doc.get("metadata")
    if not isinstance(meta, dict) or not meta.get("name"):
        add("error", ["metadata"], "缺少 metadata.name")
        meta = meta if isinstance(meta, dict) else {}
    elif not DNS1123_RE.match(str(meta["name"])):
        add("error", ["metadata", "name"], f"名称 {meta['name']!r} 不合法：只能用小写字母、数字、- 和 .")
    spec = doc.get("spec")
    if not isinstance(spec, dict):
        add("error", [], "缺少 spec")
        return
    if "replicas" in spec:
        r = spec["replicas"]
        if isinstance(r, str) and r.strip().isdigit():
            spec["replicas"] = int(r.strip())
            add("fixed", ["spec", "replicas"], f"replicas {r!r} 是字符串，已改为数字 {int(r.strip())}")
        elif isinstance(r, int) and r < 0:
            add("error", ["spec", "replicas"], "replicas 不能为负数")
    tmpl = spec.get("template")
    if not isinstance(tmpl, dict):
        add("error", ["spec"], "缺少 spec.template（Pod 模板）")
        return
    tmeta = tmpl.get("metadata")
    if not isinstance(tmeta, dict):
        tmpl.insert(0, "metadata", CommentedMap()) if isinstance(tmpl, CommentedMap) else tmpl.setdefault("metadata", {})
        tmeta = tmpl["metadata"]
    labels = tmeta.get("labels")
    sel = spec.get("selector")
    ml = sel.get("matchLabels") if isinstance(sel, dict) else None
    if not isinstance(labels, dict) or not labels:
        if isinstance(ml, dict) and ml:
            tmeta["labels"] = CommentedMap((k, v) for k, v in ml.items())
            add("fixed", ["spec", "template", "metadata"], "template 缺少 labels，已按 selector.matchLabels 补上")
        elif meta.get("name"):
            tmeta["labels"] = CommentedMap([("app", str(meta["name"]))])
            add("fixed", ["spec", "template", "metadata"], f"template 缺少 labels，已补 app: {meta['name']}")
        labels = tmeta.get("labels")
    if isinstance(labels, dict):
        for k, v in list(labels.items()):
            if not isinstance(v, str):
                labels[k] = DoubleQuotedScalarString("" if v is None else (str(v).lower() if isinstance(v, bool) else str(v)))
                add("fixed", ["spec", "template", "metadata", "labels", k], f"label {k} 的值必须是字符串，已加引号")
    if not isinstance(sel, dict) or not isinstance(ml, dict):
        if isinstance(labels, dict) and labels:
            ns_ = CommentedMap([("matchLabels", CommentedMap((k, v) for k, v in labels.items()))])
            if isinstance(spec, CommentedMap):
                pos = list(spec.keys()).index("template") if "template" in spec else len(spec)
                spec.insert(pos, "selector", ns_)
            else:
                spec["selector"] = ns_
            add("fixed", ["spec"], "apps/v1 必须有 spec.selector，已按 template labels 补上 matchLabels")
    else:
        for k, v in list(ml.items()):
            if not isinstance(v, str):
                ml[k] = DoubleQuotedScalarString(str(v).lower() if isinstance(v, bool) else str(v))
                add("fixed", ["spec", "selector", "matchLabels", k], f"matchLabels {k} 的值必须是字符串，已加引号")
        for k, v in ml.items():
            if k not in labels:
                labels[k] = v
                add("fixed", ["spec", "template", "metadata", "labels"], f"selector 的 {k}: {v} 不在 template labels 中（会报 selector does not match），已补到 labels")
            elif str(labels[k]) != str(v):
                add("error", ["spec", "template", "metadata", "labels", k],
                    f"selector 要求 {k}: {v}，template labels 却是 {k}: {labels[k]}，请手动统一（已上线的 Deployment selector 不可修改）")
    pspec = tmpl.get("spec")
    if not isinstance(pspec, dict):
        add("error", ["spec", "template"], "缺少 spec.template.spec")
        return
    vol_names = {str(v.get("name")) for v in (pspec.get("volumes") or []) if isinstance(v, dict)}
    for group in ("initContainers", "containers"):
        cs = pspec.get(group)
        if group == "containers" and (not isinstance(cs, list) or not cs):
            add("error", ["spec", "template", "spec"], "containers 不能为空")
            continue
        if not isinstance(cs, list):
            continue
        cnames = {}
        for i, c in enumerate(cs):
            base = ["spec", "template", "spec", group, i]
            if not isinstance(c, dict):
                add("error", base, "容器定义必须是映射")
                continue
            cn = c.get("name")
            label = f"{group}[{i}]" + (f"({cn})" if cn else "")
            if not cn:
                add("error", base, f"{label} 缺少 name")
            elif cn in cnames:
                add("error", base + ["name"], f"容器名 {cn} 重复")
            else:
                cnames[cn] = i
            img = c.get("image")
            if not img:
                add("error", base, f"{label} 缺少 image")
            else:
                img = str(img).strip()
                if img != c.get("image"):
                    c["image"] = img
                    add("fixed", base + ["image"], f"{label} image 首尾有空格，已去除")
                last = img.rsplit("/", 1)[-1]
                if has_ph(img):
                    pass  # 镜像由平台替换，不检查 tag
                elif "@" not in last and ":" not in last:
                    add("warn", base + ["image"], f"{label} 镜像未指定 tag，默认会拉 latest，建议写明版本")
                elif last.endswith(":latest"):
                    add("warn", base + ["image"], f"{label} 使用 latest 标签，不利于回滚")
            pp = c.get("imagePullPolicy")
            if pp is not None and str(pp) not in PULL_POLICY.values():
                fixv = PULL_POLICY.get(str(pp).strip().lower().replace("_", "").replace("-", ""))
                if fixv:
                    c["imagePullPolicy"] = fixv
                    add("fixed", base + ["imagePullPolicy"], f"imagePullPolicy {pp} 大小写错误，已改为 {fixv}")
                else:
                    add("error", base + ["imagePullPolicy"], f"imagePullPolicy 只能是 Always / IfNotPresent / Never")
            # ports
            seen_ports = set()
            for j, pt in enumerate(c.get("ports") or []):
                pb = base + ["ports", j]
                if not isinstance(pt, dict):
                    continue
                cp = pt.get("containerPort")
                if isinstance(cp, str) and cp.strip().isdigit():
                    pt["containerPort"] = int(cp.strip()); cp = int(cp.strip())
                    add("fixed", pb + ["containerPort"], f"containerPort {cp} 是字符串，已改为数字")
                if isinstance(cp, int):
                    if not 1 <= cp <= 65535:
                        add("error", pb + ["containerPort"], f"containerPort {cp} 超出 1~65535")
                    if (cp, str(pt.get("protocol", "TCP")).upper()) in seen_ports:
                        add("warn", pb + ["containerPort"], f"containerPort {cp} 重复")
                    seen_ports.add((cp, str(pt.get("protocol", "TCP")).upper()))
                elif cp is None:
                    add("error", pb, "端口缺少 containerPort")
                pr = pt.get("protocol")
                if pr is not None and str(pr) not in ("TCP", "UDP", "SCTP") and str(pr).upper() in ("TCP", "UDP", "SCTP"):
                    pt["protocol"] = str(pr).upper()
                    add("fixed", pb + ["protocol"], f"protocol {pr} 已改为大写 {str(pr).upper()}")
                pn = pt.get("name")
                if pn is not None:
                    pn = str(pn)
                    if len(pn) > 15 or not PORT_NAME_RE.match(pn):
                        add("error", pb + ["name"], f"端口名 {pn!r} 不合法：最多 15 个字符，只能用小写字母、数字和 -")
            # env
            env = c.get("env")
            if isinstance(env, dict):
                lst = []
                for k, v in env.items():
                    item = CommentedMap([("name", str(k))])
                    item["value"] = DoubleQuotedScalarString("" if v is None else (str(v).lower() if isinstance(v, bool) else str(v)))
                    lst.append(item)
                c["env"] = env = lst
                add("fixed", base + ["env"], f"{label} env 写成了 KEY: 值 的映射，已改为 - name/value 列表")
            if isinstance(env, list):
                seen = set()
                for j, e in enumerate(env):
                    eb = base + ["env", j]
                    if not isinstance(e, dict):
                        continue
                    en = e.get("name")
                    if not en:
                        add("error", eb, "env 缺少 name")
                    elif en in seen:
                        add("warn", eb + ["name"], f"env {en} 重复，后者会覆盖前者")
                    seen.add(en)
                    if "value" in e and "valueFrom" in e:
                        add("error", eb, f"env {en} 同时有 value 和 valueFrom，只能二选一")
                    if "value" in e and not isinstance(e["value"], str):
                        v = e["value"]
                        e["value"] = DoubleQuotedScalarString("" if v is None else (str(v).lower() if isinstance(v, bool) else str(v)))
                        add("fixed", eb + ["value"], f"env {en} 的值 {json.dumps(v)} 必须是字符串，已加引号")
            # resources
            res = c.get("resources")
            if not isinstance(res, dict) or not res:
                add("warn", base, f"{label} 未设置 resources（requests/limits），建议配置")
            else:
                vals = {}
                for sec in ("requests", "limits"):
                    d = res.get(sec)
                    if not isinstance(d, dict):
                        continue
                    for rk in ("cpu", "memory"):
                        if rk not in d:
                            continue
                        rv = d[rk]
                        rs = str(rv).strip()
                        m = QTY_RE.match(rs)
                        if m and m.group(2) and m.group(2) not in QTY_MUL:
                            u = BAD_UNIT.get(m.group(2).lower())
                            if u and rk == "memory":
                                d[rk] = m.group(1) + u
                                add("fixed", base + ["resources", sec, rk], f"{rk} {rs} 单位写法错误，已改为 {m.group(1) + u}")
                                rs = m.group(1) + u
                            else:
                                add("error", base + ["resources", sec, rk], f"{rk} {rs} 单位不合法（内存用 Mi/Gi，CPU 用 m 或核数）")
                        elif rk == "memory" and m and not m.group(2):
                            add("warn", base + ["resources", sec, rk], f"memory {rs} 没有单位，按字节计算，可能是想写 {rs}Mi")
                        elif rk == "cpu" and m and m.group(2) == "" and float(m.group(1)) > 64:
                            add("warn", base + ["resources", sec, rk], f"cpu {rs} 表示 {rs} 核，可能是想写 {rs}m")
                        q = parse_qty(rs)
                        if q is not None:
                            vals[(sec, rk)] = q
                for rk in ("cpu", "memory"):
                    if ("requests", rk) in vals and ("limits", rk) in vals and vals[("requests", rk)] > vals[("limits", rk)]:
                        add("error", base + ["resources", "requests", rk], f"{label} requests.{rk} 大于 limits.{rk}")
            if group == "containers" and not any(k in c for k in ("readinessProbe", "livenessProbe")):
                add("warn", base, f"{label} 未配置健康检查（readinessProbe/livenessProbe）")
            for j, vm in enumerate(c.get("volumeMounts") or []):
                if isinstance(vm, dict) and vm.get("name") and str(vm["name"]) not in vol_names:
                    add("error", base + ["volumeMounts", j, "name"], f"volumeMounts 引用的卷 {vm['name']} 在 volumes 中不存在")
                if isinstance(vm, dict) and vm.get("mountPath") and not str(vm["mountPath"]).startswith("/"):
                    add("error", base + ["volumeMounts", j, "mountPath"], f"mountPath {vm['mountPath']} 必须是绝对路径")


SVC_TYPES = {"clusterip": "ClusterIP", "nodeport": "NodePort", "loadbalancer": "LoadBalancer", "externalname": "ExternalName"}


def fix_service(doc, add):
    """单个 Service 的检查与修复"""
    meta = doc.get("metadata")
    if not isinstance(meta, dict) or not meta.get("name"):
        add("error", ["metadata"], "Service 缺少 metadata.name")
    elif not DNS1123_RE.match(str(meta["name"])) or "." in str(meta["name"]) or len(str(meta["name"])) > 63:
        add("error", ["metadata", "name"], f"Service 名称 {meta['name']!r} 不合法：最多 63 个字符，只能用小写字母、数字和 -，不能含 .")
    if str(doc.get("apiVersion")) != "v1":
        add("fixed", ["apiVersion"], f"Service 的 apiVersion 应为 v1（原为 {doc.get('apiVersion')}），已修正")
        doc["apiVersion"] = "v1"
    spec = doc.get("spec")
    if not isinstance(spec, dict):
        add("error", [], "Service 缺少 spec")
        return
    t = spec.get("type")
    if t is not None and str(t) not in SVC_TYPES.values():
        fv = SVC_TYPES.get(str(t).strip().lower().replace("_", "").replace("-", ""))
        if fv:
            spec["type"] = fv
            add("fixed", ["spec", "type"], f"type {t} 大小写错误，已改为 {fv}")
        else:
            add("error", ["spec", "type"], "type 只能是 ClusterIP / NodePort / LoadBalancer / ExternalName")
    stype = str(spec.get("type") or "ClusterIP")
    sel = spec.get("selector")
    if isinstance(sel, dict):
        for k, v in list(sel.items()):
            if not isinstance(v, str):
                sel[k] = DoubleQuotedScalarString(str(v).lower() if isinstance(v, bool) else str(v))
                add("fixed", ["spec", "selector", k], f"selector {k} 的值必须是字符串，已加引号")
    elif stype != "ExternalName":
        add("warn", ["spec"], "Service 没有 selector，不会自动关联 Pod（除非手工维护 Endpoints）")
    ports = spec.get("ports")
    if stype != "ExternalName" and (not isinstance(ports, list) or not ports):
        add("error", ["spec"], "Service 缺少 ports")
        return
    names, seen = [], set()
    for j, pt in enumerate(ports or []):
        pb = ["spec", "ports", j]
        if not isinstance(pt, dict):
            continue
        for fk in ("port", "nodePort"):
            v = pt.get(fk)
            if isinstance(v, str) and v.strip().isdigit():
                pt[fk] = int(v.strip())
                add("fixed", pb + [fk], f"{fk} {v!r} 是字符串，已改为数字")
        tp = pt.get("targetPort")
        if isinstance(tp, str) and tp.strip().isdigit():
            pt["targetPort"] = int(tp.strip())
            add("fixed", pb + ["targetPort"], f"targetPort {tp!r} 是数字字符串，已改为数字（字符串会被当成端口名）")
        port = pt.get("port")
        if port is None:
            add("error", pb, "端口缺少 port")
        elif isinstance(port, int) and not 1 <= port <= 65535:
            add("error", pb + ["port"], f"port {port} 超出 1~65535")
        np_ = pt.get("nodePort")
        if np_ is not None:
            if stype not in ("NodePort", "LoadBalancer"):
                add("error", pb + ["nodePort"], f"type 为 {stype} 时不能设置 nodePort（需改为 NodePort）")
            elif isinstance(np_, int) and not 30000 <= np_ <= 32767:
                add("error", pb + ["nodePort"], f"nodePort {np_} 不在默认范围 30000~32767")
        pr = pt.get("protocol")
        if pr is not None and str(pr) not in ("TCP", "UDP", "SCTP") and str(pr).upper() in ("TCP", "UDP", "SCTP"):
            pt["protocol"] = str(pr).upper()
            add("fixed", pb + ["protocol"], f"protocol {pr} 已改为大写")
        key = (pt.get("port"), str(pt.get("protocol", "TCP")).upper())
        if key in seen:
            add("error", pb + ["port"], f"port {key[0]}/{key[1]} 重复")
        seen.add(key)
        names.append(pt.get("name"))
        pn = pt.get("name")
        if pn is not None and (len(str(pn)) > 15 or not PORT_NAME_RE.match(str(pn))):
            add("error", pb + ["name"], f"端口名 {pn!r} 不合法：最多 15 个字符，只能用小写字母、数字和 -")
    if len(ports or []) > 1 and any(not n for n in names):
        add("error", ["spec", "ports"], "Service 有多个端口时每个端口都必须有 name")


def pod_info(doc):
    """提取工作负载的 namespace、Pod labels、容器端口（数字集合、名称→端口）"""
    spec = doc.get("spec") or {}
    tmpl = spec.get("template") or {}
    labels = dict(((tmpl.get("metadata") or {}).get("labels")) or {})
    nums, names = set(), {}
    for c in ((tmpl.get("spec") or {}).get("containers") or []):
        for pt in (c.get("ports") or []) if isinstance(c, dict) else []:
            if isinstance(pt, dict) and isinstance(pt.get("containerPort"), int):
                nums.add(pt["containerPort"])
                if pt.get("name"):
                    names[str(pt["name"])] = pt["containerPort"]
    ns = str((doc.get("metadata") or {}).get("namespace") or "default")
    return {"name": (doc.get("metadata") or {}).get("name"), "ns": ns, "labels": labels, "nums": nums, "names": names}


def cross_check(svc, workloads, add):
    """Service 与同文件内工作负载的关联检查"""
    spec = svc.get("spec") or {}
    sel = spec.get("selector")
    if not isinstance(sel, dict) or not sel or not workloads:
        return
    sns = str((svc.get("metadata") or {}).get("namespace") or "default")
    hit = [w for w in workloads if w["ns"] == sns and all(str(w["labels"].get(k)) == str(v) for k, v in sel.items())]
    if not hit:
        desc = "; ".join(f"{w['name']}({w['ns']}): " + ", ".join(f"{k}={v}" for k, v in w["labels"].items()) for w in workloads)
        add("error", ["spec", "selector"],
            "selector " + ", ".join(f"{k}={v}" for k, v in sel.items()) +
            f" 在 namespace {sns} 中匹配不到本文件的任何工作负载 Pod（Service 将没有 Endpoints）。现有 Pod labels：{desc}")
        return
    nums = set().union(*(w["nums"] for w in hit))
    names = {}
    for w in hit:
        names.update(w["names"])
    if not nums:
        tps = [str(pt.get("targetPort", pt.get("port"))) for pt in (spec.get("ports") or []) if isinstance(pt, dict)]
        add("warn", ["spec", "ports"],
            f"{hit[0]['name']} 的容器没有声明 ports，无法核对 targetPort（未写 targetPort 时默认等于 port）。"
            f"请确认程序实际监听 {', '.join(tps)} 端口")
        return
    for j, pt in enumerate(spec.get("ports") or []):
        if not isinstance(pt, dict):
            continue
        tp = pt.get("targetPort", pt.get("port"))
        pb = ["spec", "ports", j, "targetPort" if "targetPort" in pt else "port"]
        if isinstance(tp, int) and tp not in nums:
            add("error", pb, f"targetPort {tp} 不在 {hit[0]['name']} 的 containerPort {sorted(nums)} 中，流量会转发失败")
        elif isinstance(tp, str) and tp not in names:
            add("error", pb, f"targetPort 端口名 {tp!r} 在 {hit[0]['name']} 的容器端口名 {sorted(names) or '（未命名）'} 中不存在")


@app.route("/api/deployfix", methods=["POST"])
def api_deployfix():
    body = request.get_json(silent=True) or {}
    text = body.get("yaml", "")
    if not isinstance(text, str) or not text.strip():
        return jsonify({"ok": False, "errors": [{"message": "内容为空"}]})
    cleaned, changes = clean_text(text, fix_key_equals=False)
    src, restore, phs = mask_placeholders(cleaned)
    tpl_lines = []
    indent = detect_indent(src)
    yaml_rt = make_yaml(indent)
    try:
        docs = list(yaml_rt.load_all(src))
        docs_in = list(make_yaml(indent).load_all(src))  # 未修改副本，用于原文行号
    except Exception as e:
        return jsonify({"ok": False, "errors": [friendly_yaml_error(e)], "cleaned": cleaned, "changes": changes})
    pairs = [(d, o) for d, o in zip(docs, docs_in) if d is not None]
    found = 0
    raw = []
    adders, workloads, services = {}, [], []
    for n, (doc, orig) in enumerate(pairs):
        kind = str(doc.get("kind", "")).lower() if isinstance(doc, CommentedMap) else ""
        if kind not in WORKLOAD_KINDS and kind != "service":
            continue
        found += 1
        title = f"[{doc.get('kind')}/{(doc.get('metadata') or {}).get('name', '?')}] "
        def add(level, path, msg, n=n, orig=orig, title=title):
            raw.append({"level": level, "doc": n, "path": list(path), "message": title + msg,
                        "line": locate_line(orig, path)})
        adders[n] = add
        if kind == "service":
            fix_service(doc, add)
            services.append(n)
        else:
            fix_workload(doc, add)
            workloads.append(pod_info(doc))
    if not found:
        return jsonify({"ok": False, "errors": [{"message": "没有找到 Deployment / StatefulSet / DaemonSet / Service 文档"}]})
    for n in services:
        cross_check(pairs[n][0], workloads, adders[n])
    buf = io.StringIO()
    yaml_rt.dump_all([d for d, _ in pairs], buf)
    out = buf.getvalue()
    # 输出侧行号 + 修复后再跑一次 schema 校验
    try:
        out_rt = list(make_yaml(indent).load_all(out))
        out_rt = [d for d in out_rt if d is not None]
    except Exception:
        out_rt = []
    issues, errors, warns = [], [], []

    for it in raw:
        ol = locate_line(out_rt[it["doc"]], it["path"]) if it["doc"] < len(out_rt) else None
        item = {"line": it["line"], "outLine": ol, "message": it["message"]}
        {"fixed": issues, "error": errors, "warn": warns}[it["level"]].append(item)
    schema = []
    try:
        safe = YAML(typ="safe"); safe.version = (1, 2)
        sdocs = [d for d in safe.load_all(out) if d is not None]
        for n, d in enumerate(sdocs):
            if isinstance(d, dict) and str(d.get("kind", "")).lower() in WORKLOAD_KINDS + ("service",):
                r = validate_resource(d, bool(body.get("strict", True)), out_rt[n] if n < len(out_rt) else None)
                for e in r.get("errors", []):
                    if has_ph(e.get("message")) or has_ph(e.get("path")):
                        continue  # 占位符发布时才替换，跳过其类型/格式错误
                    schema.append({"outLine": e.get("line"), "message": f"[schema] {e['path']}：{e['message']}"})
    except Exception as e:
        fe = friendly_yaml_error(e)
        schema.append({"outLine": fe.get("line"), "message": "修复结果无法做 schema 校验：" + fe["message"]})
    errors += schema
    for lst in (issues, errors, warns):
        for it in lst:
            it["message"] = restore(it["message"])
    if phs:
        warns.insert(0, {"message": f"检测到 {len(phs)} 个发布平台占位符：{'、'.join(phs[:8])}"
                                    "。已按变量处理（不加引号、原样保留），跳过其名称/类型/端口范围检查，请确保替换后的值合法"})
    out = restore(out)
    return jsonify({"ok": not errors, "output": out, "placeholders": phs, "changes": changes, "cleaned": cleaned,
                    "inputChanged": cleaned.rstrip("\n") != text.replace("\r\n", "\n").rstrip("\n"),
                    "issues": issues, "warnings": warns, "errors": errors, "workloads": found,
                    "summary": {"workloads": len(workloads), "services": len(services)}})


@app.route("/api/syntax", methods=["POST"])
def api_syntax():
    """普通 YAML 文件语法校验（不做 K8s schema 校验）：缩进、冒号、引号、重复键、Tab 等"""
    body = request.get_json(silent=True) or {}
    text = body.get("yaml", "")
    if not isinstance(text, str) or not text.strip():
        return jsonify({"ok": False, "errors": [{"message": "内容为空"}]})
    errors, warns = [], []
    for i, l in enumerate(text.replace("\r\n", "\n").split("\n")):
        lead = re.match(r"^[ \t]*", l).group(0)
        if "\t" in lead:
            errors.append({"line": i + 1, "column": 1, "message": "行首使用了 Tab 缩进，YAML 只允许空格"})
        if l != l.rstrip():
            warns.append({"line": i + 1, "message": "行尾有多余空格"})
    masked, restore, phs = mask_placeholders(text)
    try:
        docs = [d for d in make_yaml().load_all(masked) if d is not None]
    except Exception as e:
        fe = friendly_yaml_error(e)
        if "duplicate" in str(e).lower():
            fe["message"] = "存在重复的键：" + restore(str(getattr(e, "problem", "") or fe["message"]))
        else:
            fe["message"] = restore(fe["message"])
        errors.append(fe)
        docs = []
    errors.sort(key=lambda x: x.get("line") or 0)
    return jsonify({"ok": not errors, "errors": errors, "warnings": warns[:50], "documents": len(docs)})


if __name__ == "__main__":
    app.run(host="0.0.0.0", port=8100)
