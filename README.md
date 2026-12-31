# DeepSeek PR Reviewer

用 DeepSeek 给自己的 GitHub 仓库做**自动 PR 代码审查**：有人开 PR 或推新提交，GitHub Actions 自动把 diff 交给 DeepSeek，几秒后 PR 里出现一条结构化审查评论（🔴 必须修 / 🟡 建议改 / 🟢 可选）。

- 零依赖，纯 Python 标准库，跑一次十几秒
- 同一条评论会随新提交更新，不刷屏
- 自动跳过锁文件、构建产物、二进制和超长文件，控制 token 成本

## 三步接上自己的仓库

**1. 拿 DeepSeek API Key**
到 [platform.deepseek.com](https://platform.deepseek.com/) → API keys → 创建一个，形如 `sk-...`。

**2. 把 Key 存进仓库 Secret**
仓库页 → `Settings` → `Secrets and variables` → `Actions` → `New repository secret`
Name 填 `DEEPSEEK_API_KEY`，Secret 填刚才的 key。

> Key 只在 Actions 运行时注入，不会出现在代码、日志或评论里。脚本也从不打印它。

**3. 复制两个文件到你的仓库**

```
.github/workflows/deepseek-review.yml
scripts/pr_review.py
```

推上去，然后随便开一个 PR（或往已有 PR 再推一次 commit）即可触发。第一次跑约 20–40 秒。

## 可选配置

在 `Settings → Secrets and variables → Actions → Variables` 里加，不填就用默认值：

| 变量 | 默认 | 说明 |
| --- | --- | --- |
| `DEEPSEEK_MODEL` | `deepseek-chat` | 想更深推理可换 `deepseek-reasoner`（更慢更贵） |
| `DEEPSEEK_BASE_URL` | `https://api.deepseek.com` | 走代理/自建网关时改这里 |
| `MAX_DIFF_CHARS` | `48000` | 一次 PR 最多送多少字符的 diff |
| `MAX_CHUNKS` | `4` | 最多分几批请求（每批约 16000 字符） |

## 成本估算

`deepseek-chat` 输入约 ¥2/百万 token（缓存命中更低）。一个 500 行改动的 PR 大约 2–4 万 token，**单次审查成本约 ¥0.05**。500 个 PR 也就一杯咖啡的钱。

## 行为细节

- **触发时机**：`opened` / `synchronize` / `reopened`；草稿 PR 跳过。
- **并发**：同一 PR 的新提交会取消上一次未跑完的审查（`concurrency`）。
- **fork PR**：GitHub 不给 fork PR 暴露 secrets，workflow 里已显式跳过，不会显示失败。需要覆盖 fork PR 时，改用 `pull_request_target` 并严格校验 diff（有安全风险，别照抄）。
- **跳过文件**：`package-lock.json`、`yarn.lock`、`go.sum`、`*.min.js`、`dist/`、`build/`、`node_modules/`、`vendor/`、图片等二进制。
- **评论位置**：写一条 PR 级评论（summary comment），不做逐行 inline comment —— GitHub 的 inline comment 需要精确算出行号并走 review API，出错容易报错，summary comment 更稳。

## 本地试跑

不用真开 PR，可以拿一份 diff 直接看效果：

```bash
export GITHUB_TOKEN=ghp_xxx GITHUB_REPOSITORY=owner/repo PR_NUMBER=1 \
       DEEPSEEK_API_KEY=sk-xxx DRY_RUN=1
python scripts/pr_review.py   # 只打印，不写评论
```

## 想改审查风格？

改 `scripts/pr_review.py` 里的 `SYSTEM_PROMPT`。比如：

- 只挑安全问题 → 把第 2 条改成“只报告安全漏洞，其他一律不提”
- 要英文输出 → “用英文输出 Markdown”
- 要更狠 → 去掉“宁可少说也不要凑数”，把 🔴 的门槛写具体

## 常见问题

**评论没出现？** 看 Actions 页面的运行日志：`DEEPSEEK_API_KEY` 没配会明确报错；`[warn] 第 N 批调用失败` 说明是 DeepSeek 侧限流或网络问题。

**想关掉？** 删掉 `.github/workflows/deepseek-review.yml`，或在仓库 Actions 页面 Disable 这个 workflow。

**能审私有仓库吗？** 能，Secret 和 workflow 都在你自己的私有仓库里，diff 只发给你配置的 DeepSeek 端点。介意第三方 LLM 看到代码的话，把 `DEEPSEEK_BASE_URL` 指向自建网关，或只对公开仓库用。
