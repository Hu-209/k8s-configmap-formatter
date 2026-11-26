# K8s 配置校验修复工具（k8s-configmap-formatter）

把 K8s ConfigMap / Deployment / Service YAML 的 **格式化 + 校验 + 修复** 做成一个网页工具，粘贴即用。

起因很具体：ConfigMap 的 `data` 下所有值必须是字符串，YAML 里没加引号的纯数字会被解析成 number，
经 Zadig 转 JSON 后反序列化到 Go 的 `string` 字段直接报 400：

```
更新服务配置失败 json: cannot unmarshal number into Go struct field ConfigMap.data of type string
```

这个工具就是在提交前把这类问题挡住。

## 功能（v1.9.0）

左侧导航分三个模块，点哪个用哪个：

| 模块 | 说明 |
|---|---|
| ConfigMap 修复 | 粘贴开发给的 data 内容（可无 `data:`、无缩进）：扁平 `KEY: 值` 自动补 `data:`、缩进、值全部转字符串、`KEY=值` 改 `KEY: "值"`；有层级的配置文件整体放进 `data.<键名>: \|` 保留层级；附带粘贴清洗（Markdown 转义、全角空格、Tab、隔行空行） |
| Deployment + Service | 同一文件 `---` 分隔；修复旧 apiVersion、缺 selector、labels 不匹配、env 映射/非字符串、端口与副本数字符串、内存单位、大小写；Service 检查 type、nodePort 范围、多端口 name；交叉检查 selector 能否选中 Pod、targetPort 是否对应 containerPort；最后 K8s v1.29 schema 校验 |
| 其他 YAML 文件校验 | 普通 YAML 格式化 + 语法校验（Tab 缩进、冒号/引号、重复键、行尾空格） |

通用能力：
- 发布平台占位符 `$Service$`、`{{.xxxPort}}`、`${VAR}` 按变量处理，原样保留不加引号
- 输入/输出带行号与语法高亮，问题行标红/标黄，「定位」左右同步跳转
- `GET /api/healthz` 返回版本号与 schema 文件数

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
│   ├── app.py               # Flask 后端：ConfigMap data 修复 / Deployment+Service 修复 / 语法校验 / 格式化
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
