#!/usr/bin/env python3
"""PR 守卫：拒绝那些直接改索引产物的拉取请求。

index.json 与 packages/ 是 ingest 工作流的产物，只能由 CI 在合并 incoming/
里的包之后写入。state/ 与 schema/ 不在此列——那两个需要人工维护。2026-12-12 的 PR #2 直接把这把整个 index.json（322 行）替换成
一行 base64 文本，校验虽然报错，但因为当时没设必需检查，合并还是成功了，
main 上的索引因此坏掉，客户端拉不到任何插件。

现在有两道拦截：这个脚本让坏 PR 在检查阶段就红，main 的必需状态检查则让
红的 PR 点不了合并。开发者该提交的是 incoming/<id>_<version>.zip，其余交给 CI。

只在 pull_request 事件下生效；本地和 push 构建直接放行。
"""

import json
import os
import sys

PROTECTED_PREFIXES = ("index.json", "packages/")


def main() -> int:
    # 只审 PR；push 到 main 的是 CI 自己的提交，不该拦。
    event = os.environ.get("GITHUB_EVENT_NAME", "")
    event_path = os.environ.get("GITHUB_EVENT_PATH", "")
    if event != "pull_request" or not event_path or not os.path.exists(event_path):
        print("非 PR 事件，跳过索引产物改动检查")
        return 0

    with open(event_path, encoding="utf-8") as f:
        payload = json.load(f)

    token = os.environ.get("GITHUB_TOKEN", "")
    repo = os.environ.get("GITHUB_REPOSITORY", "")
    number = (payload.get("pull_request") or {}).get("number")
    if not token or not repo or not number:
        print("缺少 GITHUB_TOKEN / GITHUB_REPOSITORY / PR 编号，跳过检查")
        return 0

    import urllib.error
    import urllib.request

    files = []
    page = 1
    while True:
        url = (
            f"https://api.github.com/repos/{repo}/pulls/{number}/files"
            f"?per_page=100&page={page}"
        )
        req = urllib.request.Request(url, headers={
            "Authorization": f"Bearer {token}",
            "Accept": "application/vnd.github+json",
            "User-Agent": "nox-index-guard",
        })
        try:
            with urllib.request.urlopen(req, timeout=60) as resp:
                batch = json.loads(resp.read().decode("utf-8"))
        except (urllib.error.HTTPError, OSError) as e:
            print(f"读取 PR 改动文件失败：{e}")
            return 1
        if not batch:
            break
        files.extend(batch)
        if len(batch) < 100:
            break
        page += 1

    offenses = [
        f["filename"]
        for f in files
        if any(f["filename"] == p or f["filename"].startswith(p) for p in PROTECTED_PREFIXES)
    ]

    if offenses:
        print("::error::这个 PR 直接改动了索引产物，合并会让商店数据与包不一致。")
        for name in offenses:
            print(f"  - {name}")
        print()
        print("请只提交 incoming/<插件id>_<版本>.zip。")
        print("合并后 ingest 工作流会校验清单、抽包到 packages/ 并写入 index.json；")
        print("index.json 与 packages/ 由 CI 维护，不接受人工或客户端直接修改。")
        return 1

    print(f"PR 未改动受保护的索引产物（检查了 {len(files)} 个文件）")
    return 0


if __name__ == "__main__":
    sys.exit(main())
