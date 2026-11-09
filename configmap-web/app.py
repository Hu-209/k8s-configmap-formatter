# -*- coding: utf-8 -*-
"""ConfigMap 格式处理工具 —— YAML 格式化 + Kubernetes v1.29 Schema 校验"""
import io
import json
import os
import re
from functools import lru_cache

import jsonschema
from flask import Flask, jsonify, request, send_from_directory
from ruamel.yaml import YAML
from ruamel.yaml.comments import CommentedMap
from ruamel.yaml.scalarstring import LiteralScalarString

BASE_DIR = os.path.dirname(os.path.abspath(__file__))
SCHEMA_DIR = os.path.join(BASE_DIR, "schemas", "v1.29-standalone-strict")
K8S_VERSION = "v1.29"
VERSION = "1.0.0"  # 工具版本号：每次迭代更新，并同步到压缩包名与镜像标签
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
            if expected in ("integer", "number", "boolean") and isinstance(current, str):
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

    yaml_rt = make_yaml(indent)
    try:
        docs = list(yaml_rt.load_all(text))
    except Exception as e:
        return jsonify({"ok": False, "errors": [yaml_error(e)]})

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
    return jsonify({"ok": True, "output": buf.getvalue(), "documents": len(docs)})


@app.route("/api/validate", methods=["POST"])
def api_validate():
    body = request.get_json(silent=True) or {}
    text = body.get("yaml", "")
    strict = bool(body.get("strict", True))

    if not isinstance(text, str) or not text.strip():
        return jsonify({"ok": False, "errors": [{"message": "内容为空"}]})

    yaml_safe = YAML(typ="safe")
    yaml_safe.version = (1, 2)  # K8s 使用 YAML 1.2：on/yes/no 不再被当作布尔值
    try:
        docs = list(yaml_safe.load_all(text))
    except Exception as e:
        return jsonify({"ok": False, "errors": [yaml_error(e)]})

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

    ok = bool(results) and all(r["status"] in ("valid", "unknown") for r in results)
    return jsonify({"ok": ok, "results": results, "k8sVersion": K8S_VERSION})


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
            parent[key] = fix.get("value")
    except Exception as e:
        return jsonify({"ok": False, "errors": [{"message": f"修复失败：{e}"}]})

    buf = io.StringIO()
    yaml_rt.dump_all([d for d in docs if d is not None], buf)
    return jsonify({"ok": True, "output": buf.getvalue()})


if __name__ == "__main__":
    app.run(host="0.0.0.0", port=8100)
