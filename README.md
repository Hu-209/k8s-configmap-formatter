# ConfigMap 格式处理工具

把 K8s ConfigMap YAML 的 **格式化 + 校验 + 修复** 做成一个网页工具，粘贴即用。

起因很具体：ConfigMap 的 `data` 下所有值必须是字符串，YAML 里没加引号的纯数字会被解析成 number，
经 Zadig 转 JSON 后反序列化到 Go 的 `string` 字段直接报 400：

```
更新服务配置失败 json: cannot unmarshal number into Go struct field ConfigMap.data of type string
```

这个工具就是在提交前把这类问题挡住。

## 功能

| 功能 | 说明 |
|---|---|
| YAML 格式化 | 默认保持原文缩进（自动推断宽度），也可手选 2~8 空格 |
| 粘贴即校验 | 语法检查（错误带行号）+ 对照 K8s v1.29 schema 校验，结果实时显示 |
| 内嵌配置格式化 | ConfigMap `data` 里嵌入的 YAML/JSON 片段单独格式化，保留注释与原缩进 |
| 错误定位 | 每条校验错误带「定位」按钮，跳到输入框对应行并选中 |
| 可决策修复 | 能安全自动修复的错误（类型写错、多余未知字段）逐条「修复」，也可一键修复全部 |
| 服务健康检查 | `GET /api/healthz` 返回 `{"ok": true, "k8sVersion": "v1.29", "schemaFiles": 1000}` |

## 快速开始

### 方式一：本地运行

```bash
cd configmap-web

# 1. 下载 K8s v1.29 全部 schema（约 1000 个文件，一次即可，自动拉清单）
python download_schemas.py        # 下载到 schemas/v1.29-standalone-strict

# 2. 装依赖并启动
pip install -r requirements.txt
python app.py                     # 或 gunicorn -b 0.0.0.0:8100 app:app
```

浏览器打开 `http://127.0.0.1:8100`。

### 方式二：Docker 部署

```bash
cd configmap-web
docker compose up -d --build
```

浏览器打开 `http://<服务器IP>:8100`。

> **注意**：`schemas/` 目录（47MB）不在仓库里，构建镜像前必须先执行 `python download_schemas.py` 补全，
> 否则 `COPY schemas ./schemas` 会失败、K8s 校验功能不可用。

## 目录结构

```
.
├── configmap-web/           # Web 工具本体
│   ├── app.py               # Flask 后端：格式化 / 校验 / 修复 / 定位
│   ├── static/              # 前端（原生 JS，无构建步骤）
│   ├── download_schemas.py  # K8s schema 下载脚本（免参数自动拉清单）
│   ├── Dockerfile
│   ├── docker-compose.yml
│   ├── requirements.txt
│   ├── 部署文档.md
│   └── schemas/             # 【不进仓库】K8s v1.29 schema，脚本自动下载
├── configmap-version/       # 历史打包产物（不进仓库）
└── 操作记录.md               # 部署过程与迭代记录
```

## 排查同类问题

快速找出 ConfigMap 里未加引号的纯数字值（会触发上述 400）：

```bash
grep -nE ':\s*[0-9]+(\s*(#.*)?)$' configmap.yaml
```

规则：`data` 下所有 value 必须是字符串，纯数字、布尔值（`true/false/yes/no`）都要加引号；
含特殊字符（`*`、`%`、`$`）的密码/密钥建议统一加双引号。

---

> 仓库内 IP 均已替换为示例地址（192.168.10.x），请按实际环境配置。
