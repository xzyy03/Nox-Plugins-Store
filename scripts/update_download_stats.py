#!/usr/bin/env python3
"""把插件包的累计下载量写回 index.json 的 downloads 字段。

数据来源：GitHub 仓库 traffic API 的 popular/paths，它给出最近 14 天每个路径的
访问/下载次数。GitHub 只保留 14 天滚动窗口，所以这里做「增量累加」：

    downloads_new = downloads_old + 本周期内新增的下载数

为此在仓库里维护一份 `stats/downloads_state.json`，记录上一次统计时每个包的
计数。本周期值减去上次记录的周期值，就是要累加的量；若某路径从窗口里消失
（14 天没人访问），按 0 处理，历史累计不丢。

用法：
    python scripts/update_download_stats.py --repo xzyy03/Nox-Plugins-Store

环境变量 GITHUB_TOKEN 需要 contents:write 权限。
"""

import argparse
import base64
import json
import os
import sys
import urllib.error
import urllib.parse
import urllib.request

API = "https://api.github.com"
USER_AGENT = "Nox-Plugins-Store-Stats"
STATE_PATH = "stats/downloads_state.json"

PACKAGES_PREFIX = "/xzyy03/Nox-Plugins-Store/blob/main/packages/"
ALT_PREFIXES = (
    "/xzyy03/Nox-Plugins-Store/raw/main/packages/",
    "/xzyy03/Nox-Plugins-Store/main/packages/",
    "raw.githubusercontent.com/xzyy03/Nox-Plugins-Store/main/packages/",
)


def gh(token, method, url, body=None):
    url = urllib.parse.quote(url, safe=":/?#[]@!$&'()*+,;=%~")
    data = json.dumps(body).encode() if body is not None else None
    req = urllib.request.Request(
        url,
        data=data,
        method=method,
        headers={
            "Authorization": "Bearer " + token,
            "Accept": "application/vnd.github+json",
            "X-GitHub-Api-Version": "2022-11-28",
            "User-Agent": USER_AGENT,
            "Content-Type": "application/json",
        },
    )
    try:
        with urllib.request.urlopen(req, timeout=60) as resp:
            raw = resp.read().decode("utf-8") or "{}"
            return resp.status, json.loads(raw)
    except urllib.error.HTTPError as exc:
        return exc.code, {"error": exc.read().decode("utf-8", "replace")[:300]}


def read_json_file(token, repo, path):
    status, resp = gh(token, "GET", "%s/repos/%s/contents/%s" % (API, repo, path))
    if status != 200:
        return None, None
    content = base64.b64decode(resp["content"]).decode("utf-8")
    return json.loads(content), resp["sha"]


def write_json_file(token, repo, path, obj, sha, message):
    body = {
        "message": message,
        "content": base64.b64encode(
            (json.dumps(obj, ensure_ascii=False, indent=2) + "\n").encode()
        ).decode(),
    }
    if sha:
        body["sha"] = sha
    status, resp = gh(token, "PUT", "%s/repos/%s/contents/%s" % (API, repo, path), body)
    return status, resp


def package_key(path):
    """从 traffic 的 path 里取出包文件名，取不到返回 None。"""
    for prefix in (PACKAGES_PREFIX,) + ALT_PREFIXES:
        if prefix in path:
            name = path.split(prefix, 1)[1]
            return name.split("?", 1)[0].split("#", 1)[0]
    return None


def collect_period_counts(token, repo):
    """当前 14 天窗口内，每个包文件的下载次数。"""
    status, rows = gh(token, "GET", "%s/repos/%s/traffic/popular/paths" % (API, repo))
    if status != 200 or not isinstance(rows, list):
        raise SystemExit("读取 traffic 失败(%s): %s" % (status, rows))
    counts = {}
    for row in rows:
        name = package_key(row.get("path", ""))
        if not name:
            continue
        # traffic 的 count 是访问次数；对 raw/blob 下载路径来说就是下载数。
        counts[name] = int(row.get("count") or 0)
    return counts


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--repo", default=os.environ.get("GITHUB_REPOSITORY", ""))
    parser.add_argument("--dry-run", action="store_true")
    args = parser.parse_args()

    token = os.environ.get("GITHUB_TOKEN", "").strip()
    if not token:
        raise SystemExit("缺少 GITHUB_TOKEN")
    repo = args.repo.strip()
    if not repo:
        raise SystemExit("缺少 --repo")

    index, index_sha = read_json_file(token, repo, "index.json")
    if index is None:
        raise SystemExit("读不到 index.json")

    state, state_sha = read_json_file(token, repo, STATE_PATH)
    if state is None:
        state = {"last_period": {}}

    last_period = state.get("last_period") or {}
    now_period = collect_period_counts(token, repo)

    plugins = index.get("plugins") or []
    updated = 0
    for plugin in plugins:
        url = plugin.get("package_url") or ""
        if not url:
            continue
        name = url.rsplit("/", 1)[-1]
        current = now_period.get(name, 0)
        previous = int(last_period.get(name, 0))
        # 窗口是滚动的：本期值可能比上期小（旧记录滚出窗口），此时不累加负数。
        delta = max(0, current - previous)
        old_total = int(plugin.get("downloads") or 0)
        new_total = old_total + delta
        if plugin.get("downloads") != new_total:
            plugin["downloads"] = new_total
            updated += 1

    state["last_period"] = now_period

    print("插件数 %d，更新 %d 条，窗口内包文件 %d 个"
          % (len(plugins), updated, len(now_period)))

    if args.dry_run:
        for plugin in plugins:
            if plugin.get("downloads"):
                print("  %s -> %s" % (plugin.get("id"), plugin.get("downloads")))
        return

    if updated:
        status, resp = write_json_file(
            token, repo, "index.json", index, index_sha,
            "chore(stats): 更新插件下载安装量",
        )
        print("index.json 更新:", status)
        if status != 200:
            print(resp)
            sys.exit(1)
    else:
        print("index.json 无变化")

    status, resp = write_json_file(
        token, repo, STATE_PATH, state, state_sha,
        "chore(stats): 记录本期下载计数",
    )
    print("%s 更新: %s" % (STATE_PATH, status))
    if status not in (200, 201):
        print(resp)
        sys.exit(1)


if __name__ == "__main__":
    main()
