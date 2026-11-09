# -*- coding: utf-8 -*-
"""下载 yannh/kubernetes-json-schema 的 K8s schema 文件（离线校验用）。

用法：
    # 1. 最省事：不传参数，自动拉取目录清单并下载到 schemas/v1.29-standalone-strict
    python download_schemas.py

    # 2. 指定清单文件（JSON 数组，元素含 name/type）与输出目录
    python download_schemas.py <清单json> [输出目录]
"""
import json
import os
import sys
import urllib.request
from concurrent.futures import ThreadPoolExecutor

VERSION_DIR = "v1.29.0-standalone-strict"
BASE_URL = f"https://raw.githubusercontent.com/yannh/kubernetes-json-schema/master/{VERSION_DIR}/"
LISTING_API = f"https://api.github.com/repos/yannh/kubernetes-json-schema/contents/{VERSION_DIR}"
DEFAULT_OUT = os.path.join(
    os.path.dirname(os.path.abspath(__file__)), "schemas", "v1.29-standalone-strict"
)


def fetch_listing():
    """通过 GitHub contents API 取目录下全部 .json 文件名（无需手工准备清单）。"""
    req = urllib.request.Request(
        LISTING_API,
        headers={
            "User-Agent": "configmap-web",
            "Accept": "application/vnd.github+json",
        },
    )
    with urllib.request.urlopen(req, timeout=60) as resp:
        entries = json.loads(resp.read().decode("utf-8"))
    if not isinstance(entries, list):
        raise RuntimeError(f"目录列表获取失败：{entries}")
    return [e["name"] for e in entries if e.get("type") == "file" and e["name"].endswith(".json")]


def fetch(name, out_dir):
    dest = os.path.join(out_dir, name)
    if os.path.exists(dest) and os.path.getsize(dest) > 0:
        return name, True, "cached"
    url = BASE_URL + name
    try:
        req = urllib.request.Request(url, headers={"User-Agent": "configmap-web"})
        with urllib.request.urlopen(req, timeout=60) as resp:
            data = resp.read()
        # 校验是合法 JSON 再落盘
        json.loads(data.decode("utf-8"))
        with open(dest, "wb") as f:
            f.write(data)
        return name, True, f"{len(data)}B"
    except Exception as e:
        return name, False, str(e)


def main():
    args = sys.argv[1:]
    if not args:
        out_dir = DEFAULT_OUT
        print(f"未提供清单，自动获取 {VERSION_DIR} 目录列表…")
        names = fetch_listing()
    else:
        list_file = args[0]
        out_dir = args[1] if len(args) > 1 else DEFAULT_OUT
        with open(list_file, "r", encoding="utf-8") as f:
            entries = json.load(f)
        names = [e["name"] for e in entries if e.get("type") == "file" and e["name"].endswith(".json")]

    os.makedirs(out_dir, exist_ok=True)
    print(f"共 {len(names)} 个文件待下载 → {out_dir}")

    ok, fail = 0, []
    with ThreadPoolExecutor(max_workers=8) as pool:
        futures = [pool.submit(fetch, n, out_dir) for n in names]
        for i, fut in enumerate(futures, 1):
            name, success, info = fut.result()
            if success:
                ok += 1
            else:
                fail.append((name, info))
            if i % 100 == 0 or i == len(names):
                print(f"进度 {i}/{len(names)}，失败 {len(fail)}")

    print(f"完成：成功 {ok}，失败 {len(fail)}")
    for name, info in fail[:20]:
        print("  FAIL", name, info)
    sys.exit(1 if fail else 0)


if __name__ == "__main__":
    main()
