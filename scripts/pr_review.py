#!/usr/bin/env python3
"""
DeepSeek PR Reviewer
====================
在 GitHub Actions 中被触发，抓取当前 PR 的 diff 交给 DeepSeek 做代码审查，
把结论以一条评论的形式写回 PR（重复运行时更新同一条评论，不刷屏）。

只依赖 Python 标准库，无需 pip install。

环境变量
--------
GITHUB_TOKEN          GitHub Actions 自动注入（需要 pull-requests: write 权限）
GITHUB_REPOSITORY     owner/repo，Actions 自动注入
PR_NUMBER             当前 PR 编号，workflow 里传入
DEEPSEEK_API_KEY      DeepSeek 的 API Key（仓库 Secret）
DEEPSEEK_MODEL        默认 deepseek-chat，也可用 deepseek-reasoner
DEEPSEEK_BASE_URL     默认 https://api.deepseek.com（可用于代理/自建网关）
MAX_DIFF_CHARS        参与审查的 diff 总字符上限，默认 48000
CHUNK_CHARS           单次请求的 diff 字符上限，默认 16000
MAX_CHUNKS            最多分几批发给模型，默认 4
DRY_RUN               设为 1 时只打印，不写评论、不调模型
"""

from __future__ import annotations

import json
import os
import re
import sys
import time
import urllib.error
import urllib.request

GITHUB_API = os.environ.get("GITHUB_API_URL", "https://api.github.com").rstrip("/")
DEEPSEEK_BASE = os.environ.get("DEEPSEEK_BASE_URL", "https://api.deepseek.com").rstrip("/")
MODEL = os.environ.get("DEEPSEEK_MODEL", "deepseek-chat")
MARKER = "<!-- deepseek-pr-review -->"

MAX_DIFF_CHARS = int(os.environ.get("MAX_DIFF_CHARS", "48000"))
CHUNK_CHARS = int(os.environ.get("CHUNK_CHARS", "16000"))
MAX_CHUNKS = int(os.environ.get("MAX_CHUNKS", "4"))
DRY_RUN = os.environ.get("DRY_RUN", "0") == "1"

# 噪音文件：不送模型，省 token
SKIP_PATTERNS = [
    r"(^|/)package-lock\.json$",
    r"(^|/)pnpm-lock\.yaml$",
    r"(^|/)yarn\.lock$",
    r"(^|/)poetry\.lock$",
    r"(^|/)Cargo\.lock$",
    r"(^|/)go\.sum$",
    r"\.min\.(js|css)$",
    r"(^|/)dist/",
    r"(^|/)build/",
    r"(^|/)node_modules/",
    r"\.(png|jpe?g|gif|webp|ico|pdf|zip|jar|class|pyc|so|woff2?)$",
    r"(^|/)vendor/",
]
SKIP_RE = re.compile("|".join(SKIP_PATTERNS), re.IGNORECASE)

MAX_FILE_DIFF_CHARS = 12000  # 单文件超长时截断，避免一个巨型文件独占预算

SYSTEM_PROMPT = """你是一位资深代码评审工程师，替团队做 Pull Request 审查。

请遵守：
1. 只评论 diff 中出现的改动，不要臆测文件其它部分，也不要要求作者重写整个模块。
2. 优先找真正会造成故障的问题：逻辑错误、边界条件、空值/越界、并发与竞态、资源泄漏、SQL 注入与路径穿越等安全问题、异常被吞掉、破坏向后兼容、明显性能问题。
3. 按严重程度分级：
   - 🔴 必须修：会导致 bug、数据错误或安全问题
   - 🟡 建议改：可维护性、健壮性、可读性上的实质问题
   - 🟢 可选：风格、命名等小点（最多 3 条，避免噪音）
4. 每条结论给出：位置（文件:行号或函数名）、问题是什么、为什么是问题、具体怎么改（可用极短代码片段，不超过 6 行）。
5. 不要复述改动内容，不要说“很棒”“总体不错”这类空话。没有实质问题就只输出一句：未发现需要修改的问题。
6. 用中文输出 Markdown。整体控制在 400 字以内，宁可少说也不要凑数。
7. 不要输出“总结”“免责声明”“AI 生成声明”之类的内容，程序会自动加页脚。"""


# --------------------------------------------------------------------------- #
# HTTP helpers
# --------------------------------------------------------------------------- #
def gh_request(method: str, path: str, token: str, data=None, accept="application/vnd.github+json"):
    """调用 GitHub REST API，返回解析后的 JSON。"""
    url = f"{GITHUB_API}{path}"
    body = json.dumps(data).encode("utf-8") if data is not None else None
    req = urllib.request.Request(url, data=body, method=method)
    req.add_header("Authorization", f"Bearer {token}")
    req.add_header("Accept", accept)
    req.add_header("X-GitHub-Api-Version", "2022-11-28")
    req.add_header("User-Agent", "deepseek-pr-reviewer")
    if body is not None:
        req.add_header("Content-Type", "application/json")
    with urllib.request.urlopen(req, timeout=60) as resp:
        raw = resp.read()
    return json.loads(raw) if raw else None


def gh_text(path: str, token: str, accept: str) -> str:
    """抓取纯文本响应（这里用来拿 unified diff）。"""
    req = urllib.request.Request(f"{GITHUB_API}{path}", method="GET")
    req.add_header("Authorization", f"Bearer {token}")
    req.add_header("Accept", accept)
    req.add_header("X-GitHub-Api-Version", "2022-11-28")
    req.add_header("User-Agent", "deepseek-pr-reviewer")
    with urllib.request.urlopen(req, timeout=90) as resp:
        return resp.read().decode("utf-8", "replace")


def deepseek_chat(messages, api_key: str, temperature: float = 0.2) -> str:
    """调 DeepSeek 的 OpenAI 兼容接口，429/5xx 自动退避重试一次。"""
    payload = {
        "model": MODEL,
        "messages": messages,
        "temperature": temperature,
        "stream": False,
    }
    last_err = None
    for attempt in range(2):
        req = urllib.request.Request(
            f"{DEEPSEEK_BASE}/chat/completions",
            data=json.dumps(payload).encode("utf-8"),
            method="POST",
        )
        req.add_header("Content-Type", "application/json")
        req.add_header("Authorization", f"Bearer {api_key}")
        try:
            with urllib.request.urlopen(req, timeout=180) as resp:
                data = json.loads(resp.read())
            return (data["choices"][0]["message"]["content"] or "").strip()
        except urllib.error.HTTPError as e:
            detail = e.read().decode("utf-8", "replace")[:300]
            last_err = f"HTTP {e.code}: {detail}"
            if e.code in (429, 500, 502, 503, 504) and attempt == 0:
                time.sleep(3)
                continue
            raise RuntimeError(last_err) from e
        except (urllib.error.URLError, TimeoutError) as e:
            last_err = f"网络错误: {e}"
            if attempt == 0:
                time.sleep(3)
                continue
            raise RuntimeError(last_err) from e
    raise RuntimeError(last_err or "未知错误")


# --------------------------------------------------------------------------- #
# diff 处理
# --------------------------------------------------------------------------- #
def split_diff_by_file(diff: str):
    """把 unified diff 拆成 [(filename, file_diff), ...]。"""
    chunks = []
    cur_name, cur_lines = None, []
    for line in diff.splitlines(keepends=True):
        if line.startswith("diff --git "):
            if cur_name is not None:
                chunks.append((cur_name, "".join(cur_lines)))
            m = re.match(r"diff --git a/(.+?) b/(.+)$", line.strip())
            cur_name = (m.group(2) if m else line.strip())
            cur_lines = [line]
        elif cur_name is not None:
            cur_lines.append(line)
    if cur_name is not None:
        chunks.append((cur_name, "".join(cur_lines)))
    return chunks


def pick_reviewable_files(diff: str):
    """过滤噪音文件、截断超长文件，返回 (保留列表, 跳过列表)。"""
    kept, skipped = [], []
    for name, body in split_diff_by_file(diff):
        if SKIP_RE.search(name):
            skipped.append(name)
            continue
        if len(body) > MAX_FILE_DIFF_CHARS:
            head = body[:MAX_FILE_DIFF_CHARS]
            body = head + f"\n...（此文件 diff 过长，已截断，只保留前 {MAX_FILE_DIFF_CHARS} 字符）\n"
        kept.append((name, body))
    return kept, skipped


def build_batches(files, budget=MAX_DIFF_CHARS, chunk=CHUNK_CHARS, max_batches=MAX_CHUNKS):
    """按文件把 diff 打包成若干批，每批不超过 chunk 字符。"""
    batches, cur, cur_len, used = [], [], 0, 0
    for name, body in files:
        if used + len(body) > budget:
            break
        if cur and cur_len + len(body) > chunk:
            batches.append(cur)
            cur, cur_len = [], 0
        cur.append((name, body))
        cur_len += len(body)
        used += len(body)
    if cur:
        batches.append(cur)
    return batches[:max_batches], used


def build_user_prompt(pr_title: str, pr_body: str, batch) -> str:
    files_desc = "\n".join(f"- {n}（{len(b)} 字符）" for n, b in batch)
    diff_text = "\n".join(b for _, b in batch)
    body = (pr_body or "").strip()
    if len(body) > 800:
        body = body[:800] + "…"
    return (
        f"PR 标题：{pr_title}\n"
        f"PR 描述：{body or '（作者未填写）'}\n"
        f"本次要审查的文件：\n{files_desc}\n\n"
        f"以下是 unified diff：\n\n```diff\n{diff_text}\n```\n\n"
        "请按系统提示的格式输出审查意见。"
    )


# --------------------------------------------------------------------------- #
# 评论读写
# --------------------------------------------------------------------------- #
def find_existing_comment(repo: str, pr: int, token: str):
    """找本 bot 之前留下的审查评论，用于更新而不是重复发。"""
    try:
        comments = gh_request("GET", f"/repos/{repo}/issues/{pr}/comments?per_page=100", token) or []
    except Exception as e:  # noqa: BLE001
        print(f"[warn] 读取已有评论失败：{e}")
        return None
    for c in comments:
        login = (c.get("user") or {}).get("login", "")
        if MARKER in (c.get("body") or "") and login.endswith("[bot]"):
            return c.get("id")
    return None


def upsert_comment(repo: str, pr: int, token: str, body_text: str):
    existing = find_existing_comment(repo, pr, token)
    if existing:
        gh_request("PATCH", f"/repos/{repo}/issues/comments/{existing}", token, {"body": body_text})
        return "updated"
    gh_request("POST", f"/repos/{repo}/issues/{pr}/comments", token, {"body": body_text})
    return "created"


# --------------------------------------------------------------------------- #
# 主流程
# --------------------------------------------------------------------------- #
def main() -> int:
    token = os.environ.get("GITHUB_TOKEN", "")
    repo = os.environ.get("GITHUB_REPOSITORY", "")
    pr_raw = os.environ.get("PR_NUMBER", "")
    api_key = os.environ.get("DEEPSEEK_API_KEY", "")

    missing = [n for n, v in (("GITHUB_TOKEN", token), ("GITHUB_REPOSITORY", repo), ("PR_NUMBER", pr_raw)) if not v]
    if missing:
        print(f"[error] 缺少环境变量：{', '.join(missing)}")
        return 1
    pr = int(pr_raw)

    if not api_key:
        print("[error] 未配置 DEEPSEEK_API_KEY。请在仓库 Settings → Secrets and variables → Actions 里添加。")
        return 1

    pr_meta = gh_request("GET", f"/repos/{repo}/pulls/{pr}", token)
    title = pr_meta.get("title", "")
    body = pr_meta.get("body", "") or ""
    changed_files = pr_meta.get("changed_files", 0)
    additions, deletions = pr_meta.get("additions", 0), pr_meta.get("deletions", 0)
    print(f"[info] PR #{pr} 「{title}」 +{additions}/-{deletions}，{changed_files} 个文件")

    raw_diff = gh_text(f"/repos/{repo}/pulls/{pr}", token, "application/vnd.github.diff")
    if not raw_diff.strip():
        print("[info] diff 为空，跳过审查。")
        return 0

    files, skipped = pick_reviewable_files(raw_diff)
    batches, used = build_batches(files)
    reviewed_names = [n for b in batches for n, _ in b]
    print(f"[info] 参与审查 {len(reviewed_names)} 个文件 / {used} 字符；跳过 {len(skipped)} 个")
    if not batches:
        print("[info] 只有被跳过的文件，无需审查。")
        return 0

    sections, failed = [], []
    for i, batch in enumerate(batches, 1):
        names = "、".join(n for n, _ in batch)
        print(f"[info] 第 {i}/{len(batches)} 批：{names}")
        if DRY_RUN:
            print(build_user_prompt(title, body, batch)[:500])
            sections.append(f"### 第 {i} 批（dry-run）\n{names}")
            continue
        try:
            out = deepseek_chat(
                [
                    {"role": "system", "content": SYSTEM_PROMPT},
                    {"role": "user", "content": build_user_prompt(title, body, batch)},
                ],
                api_key,
            )
            sections.append(f"### 第 {i} 批 {'、'.join('`%s`' % n for n, _ in batch)}\n\n{out}")
        except Exception as e:  # noqa: BLE001
            print(f"[warn] 第 {i} 批调用失败：{e}")
            failed.append(f"第 {i} 批（{names}）：{e}")

    if not sections:
        print("[error] 所有批次都失败了，不写评论。")
        return 1

    truncated = len(files) > len(reviewed_names)
    skip_note = f"，已忽略 {len(skipped)} 个噪音文件（锁文件/构建产物/二进制）" if skipped else ""
    extra_note = f"，超出预算的 {len(files) - len(reviewed_names)} 个文件未审查" if truncated else ""

    parts = [
        MARKER,
        "## 🤖 DeepSeek 代码审查",
        "",
        f"> 覆盖 {len(reviewed_names)}/{changed_files} 个文件 · +{additions}/-{deletions} · "
        f"模型 `{MODEL}`{skip_note}{extra_note}",
        "",
        "\n\n".join(sections),
    ]
    if failed:
        parts += ["", "---", "⚠️ 以下批次调用失败，需要人工补看：" + "；".join(failed)]
    parts += [
        "",
        "---",
        "<sub>由 DeepSeek 自动生成，仅供参考；架构取舍和业务逻辑仍以人的判断为准。"
        "同一 PR 的新提交会更新这条评论。</sub>",
    ]
    comment = "\n".join(parts)

    # GitHub 单条评论上限 65536 字符
    if len(comment) > 65000:
        comment = comment[:64500] + "\n\n…（评论过长，已截断）"

    if DRY_RUN:
        print("[dry-run] 生成评论如下：\n")
        print(comment)
        return 0

    action = upsert_comment(repo, pr, token, comment)
    print(f"[info] 评论已{action}")
    return 0


if __name__ == "__main__":
    try:
        sys.exit(main())
    except urllib.error.HTTPError as e:
        print(f"[error] GitHub API {e.code}: {e.read().decode('utf-8', 'replace')[:400]}")
        sys.exit(1)
    except Exception as e:  # noqa: BLE001
        print(f"[error] {e}")
        sys.exit(1)
