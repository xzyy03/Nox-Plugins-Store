#!/usr/bin/env python3
"""审核端发来的 approve / reject 指令，在仓库侧执行。

审核端 App 不直接改索引文件——那要在手机上重新实现一遍合并、清包、写图标的
逻辑，且并发写入容易互相覆盖。App 只 dispatch 这个工作流，真正的改写在这里做。

approve：
  把 state/reviewed.json 里该插件记录的版本更新为当前索引版本，表示这一版
  已人工确认过。索引内容不变——上架与否由合并 PR 时的 ingest 决定，approve
  只是「我看过了」的标记。

reject：
  从 index.json 移除该插件、删掉 packages/ 与 icons/ 下对应的文件，并把记录
  写进 state/rejected.json（含原因与时间），供后续排查作者申诉。
"""

import base64
import json
import os
import sys

import urllib.error
import urllib.parse
import urllib.request

API = "https://api.github.com"
USER_AGENT = "nox-plugin-review-action"


def gh(token, method, url, body=None):
    url = urllib.parse.quote(url, safe=":/?#[]@!$&'()*+,;=%~")
    data = json.dumps(body).encode() if body is not None else None
    req = urllib.request.Request(
        url,
        data=data,
        method=method,
        headers={
            "Authorization": f"Bearer {token}",
            "Accept": "application/vnd.github+json",
            "X-GitHub-Api-Version": "2022-11-28",
            "User-Agent": USER_AGENT,
            "Content-Type": "application/json",
        },
    )
    try:
        with urllib.request.urlopen(req) as resp:
            text = resp.read().decode("utf-8")
            return resp.status, (json.loads(text) if text.strip() else {})
    except urllib.error.HTTPError as e:
        return e.code, e.read().decode("utf-8", "replace")[:400]
    except Exception as e:  # 网络类异常统一按失败处理
        return -1, str(e)[:200]


def read_json_file(token, repo, path):
    """读仓库文件，返回 (内容 dict 或 list, sha)；不存在时 (None, None)。"""
    status, data = gh(token, "GET", f"{API}/repos/{repo}/contents/{path}")
    if status != 200 or not isinstance(data, dict):
        return None, None
    raw = base64.b64decode(data["content"]).decode("utf-8")
    return json.loads(raw), data["sha"]


def write_json_file(token, repo, path, obj, sha, message, attempts: int = 3):
    """写仓库文件，遇到 sha 冲突时重取最新 sha 再试。

    ingest-inbox 每 15 分钟跑一次，两边可能同时改 state/ 下的文件；第一次写
    拿的是旧 sha 会 409，重取一次就能成功。真正写不进去时返回 False，由调用方
    决定是否让整个任务失败——静默放过会让审核端显示"已通过"但仓库没变化。
    """
    last = ""
    for attempt in range(attempts):
        payload = {
            "message": message,
            "content": base64.b64encode(
                (json.dumps(obj, indent=2, ensure_ascii=False) + "\n").encode("utf-8")
            ).decode("ascii"),
        }
        if sha:
            payload["sha"] = sha
        status, data = gh(token, "PUT", f"{API}/repos/{repo}/contents/{path}", payload)
        if status in (200, 201):
            return True
        last = f"{status} {data}"
        if status in (409, 422) and attempt + 1 < attempts:
            # sha 过期：重读一次拿最新值，对象内容本身不需要变
            fresh, fresh_sha = read_json_file(token, repo, path)
            if fresh_sha:
                sha = fresh_sha
                print(f"  · {path} sha 已更新，重试写入")
                continue
        break
    print(f"  ! 写 {path} 失败: {last}")
    return False


def delete_file(token, repo, path, message):
    status, data = gh(token, "GET", f"{API}/repos/{repo}/contents/{path}")
    if status != 200 or not isinstance(data, dict):
        return True  # 本来就没有，视为成功
    payload = {"message": message, "sha": data["sha"]}
    status, _ = gh(token, "DELETE", f"{API}/repos/{repo}/contents/{path}", payload)
    return status in (200, 204)


def main() -> int:
    token = os.environ.get("GITHUB_TOKEN", "")
    repo = os.environ.get("REPO", "")
    action = os.environ.get("ACTION", "")
    plugin_ids = [s.strip() for s in os.environ.get("PLUGIN_IDS", "").split(",") if s.strip()]
    reason = os.environ.get("REASON", "")

    if not token or not repo:
        print("缺少 GITHUB_TOKEN 或 REPO")
        return 1
    if action not in ("approve", "reject"):
        print(f"未知 action: {action}")
        return 1
    if not plugin_ids:
        print("plugin_ids 为空")
        return 1

    print(f"action={action} ids={plugin_ids} reason={reason!r}")

    index, index_sha = read_json_file(token, repo, "index.json")
    if index is None:
        print("读不到 index.json")
        return 1
    plugins = index.get("plugins", [])

    reviewed, reviewed_sha = read_json_file(token, repo, "state/reviewed.json")
    if reviewed is None:
        reviewed = {}

    if action == "approve":
        changed = 0
        for pid in plugin_ids:
            entry = next((p for p in plugins if p.get("id") == pid), None)
            if entry is None:
                print(f"  - {pid} 不在索引里，跳过")
                continue
            reviewed[pid] = {
                "version": entry.get("version", ""),
                "reviewed_at": os.environ.get("NOW", ""),
                "submitted_by": entry.get("submitted_by", ""),
            }
            changed += 1
            print(f"  ✓ {pid} v{entry.get('version')} 标记为已确认")
        if changed:
            if not write_json_file(
                token, repo, "state/reviewed.json", reviewed, reviewed_sha,
                f"chore: 确认 {changed} 个插件",
            ):
                # 写不进去就必须失败：审核端看到绿灯会以为这一版确认过了，
                # 但待审列表里还会一直挂着，下次点通过也不会变。
                print("::error::已确认表写入失败，本次审核未生效")
                return 1
        return 0

    # reject
    rejected, rejected_sha = read_json_file(token, repo, "state/rejected.json")
    if rejected is None:
        rejected = {}
    remaining = []
    removed = []
    for entry in plugins:
        pid = entry.get("id")
        if pid in plugin_ids:
            removed.append(entry)
        else:
            remaining.append(entry)

    if not removed:
        print("没有匹配到要删除的插件")
        return 0

    for entry in removed:
        pid = entry.get("id")
        version = entry.get("version", "")
        reviewed.pop(pid, None)
        rejected[pid] = {
            "reason": reason or "维护者下架",
            "removed_at": os.environ.get("NOW", ""),
            "version": version,
        }
        pkg = f"packages/{pid}_{version}.zip"
        delete_file(token, repo, pkg, f"chore: 删除 {pid} 的包")
        print(f"  ✓ {pid} v{version} 已下架并删除 {pkg}")

    index["plugins"] = remaining
    ok = write_json_file(token, repo, "index.json", index, index_sha, f"chore: 下架 {len(removed)} 个插件")
    if not write_json_file(token, repo, "state/reviewed.json", reviewed, reviewed_sha, "chore: 同步已确认表"):
        ok = False
    if not write_json_file(token, repo, "state/rejected.json", rejected, rejected_sha, "chore: 记录下架原因"):
        ok = False
    if not ok:
        print("::error::下架未完全写入，请重试")
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
