# GitHubRepoCopier · GitHub 仓库信息复制器

平时要汇总自己 GitHub 上的仓库信息，一个个复制粘贴太麻烦，就写了这个脚本。它原本只打算放在本地自用，转念一想也算个完整的小项目，便顺手传了上来。

![Python](https://img.shields.io/badge/Python-3.8%2B-blue?logo=python&logoColor=white)
![tkinter](https://img.shields.io/badge/GUI-tkinter-informational)
![Platform](https://img.shields.io/badge/Platform-Windows%20%2F%20macOS%20%2F%20Linux-2563eb)
![Dependencies](https://img.shields.io/badge/Dependencies-none-brightgreen)
![License](https://img.shields.io/badge/License-MIT-green)

![主界面](screenshot.png)

## 功能

- 首次启动填入 GitHub Token，验证通过后保存在同目录的 `token.txt`，之后打开直接进入主界面
- 输出开头固定附带 **用户名**（`login`）和 **GitHub 个人简介**（`bio`，为空写「无」）
- 点击「复制所有项目（Markdown）」后获取当前账号名下的全部仓库（含 Token 可见的私有仓库、Fork、归档仓库），自动翻页，按最近推送时间从新到旧排列，整理为 Markdown 写入剪贴板
- **「复制是否有发布版」勾选框（默认关闭，位于目录勾选框上方）**：勾选后「复制」和「导出为文件（MD/txt）」都会逐个仓库读取 GitHub Releases（`GET /repos/{owner}/{repo}/releases`，每个仓库 1 次请求，超过 100 个发布版时补查一次以核准总数）。有发布版的仓库**另起一行**输出 `有发布版X个:名称1 -- 日期1；名称2 -- 日期2；名称3 -- 日期3`：`X` 取仓库**真实发布版总数**（与展示条数无关，例如共有 12 个就写 `有发布版12个`），程序默认只展示最新 3 个；日期取发布版的发布时间（`published_at`，缺失退回 `created_at`，本机时区 `YYYY-MM-DD`）；没有发布版的仓库不输出该行；单仓获取失败标注 `有发布版:获取失败：原因`，触发限流后剩余仓库不再请求并统一标注，不影响其余内容。勾选时主界面「格式预览」会在 `项目star` 行下方动态追加一行发布版示例（位于目录示例之前），取消勾选即消失
- **项目目录勾选框（默认关闭，排在最后）**：勾选后「复制」和「导出为文件（MD/txt）」都会附带每个项目的根目录，**固定只输出一层，层数不可指定**，目录行排在项目块的最后（发布版行之后）；空仓库或单仓目录获取失败会如实标注，不影响其余项目导出。勾选时主界面「格式预览」会在 `项目star` 行下方动态追加一行目录示例，取消勾选即消失
- 下方「导出为文件」小按钮旁有互斥勾选的 `MD` / `txt`：勾选后点击按钮会弹出 Windows 另存为窗口选择保存路径，再拉取最新仓库写入文件（`.md` 为 `#` 标题 + 列表的真 Markdown，`.txt` 为下方纯文本）
- **泄露风险检查**：点击「检查泄露风险（.git / 隐私 / Token）」可**沿用已保存的 Token** 或**临时输入新 Token**（新 Token 仅本次使用，不覆盖 `token.txt`），程序逐个检查所有仓库并打开完整进度窗口：
  - **检查内容**：文件树中的 `.git` 目录/文件残留（按前缀聚合）、敏感文件（`.env`、`.env.*`、`token.txt`、SSH 私钥、`*.pem`/`*.key`、`.npmrc`/`.netrc` 等）、文件内容里的常见 Token/密钥（GitHub `ghp_`/`github_pat_`、OpenAI `sk-`、AWS `AKIA`、阿里云 `LTAI`、Google `AIza`、Slack、Stripe、私钥块、硬编码密码/Token 赋值）以及手机号/身份证号（归为「提示」级）。已排除 `example`/`sample` 模板文件与常见占位符，减少误报。
  - **完整进度展示**：总进度条与百分比、`已完成 x / N 个仓库`、当前仓库序号与名称、仓库内当前扫描文件进度、实时滚动结果日志（安全 / 发现风险 / 失败原因）、累计高危与提示数量、实时计时，以及「取消检查」按钮（在当前请求结束后停止并汇总已完成部分）。
  - **抽检与限流保护**：只拉取 ≤512KB 的文本/代码/配置文件（跳过图片、压缩包、`node_modules` 等），每个仓库按优先级最多扫描 150 个文件（超出部分仍做文件名级检查并在报告注明数量）；遇到 GitHub 限流或 Token 失效时自动停止剩余仓库并输出已完成部分的报告。
  - **报告脱敏**：所有命中的密钥、密码和号码只显示脱敏片段（例如 `ghp_ab...xyz`，身份证遮掉含生日的中段），报告支持一键复制或保存为 `.md`。扫描范围是各仓库默认分支当前文件树，不含历史提交记录。
- Token 失效时复制/导出会自动退回填写页；断网、限流等错误显示在按钮下方，不会清掉已保存的 Token
- 纯 Python 标准库，无第三方依赖；只调用 GitHub 的只读接口：`GET /user`、`GET /user/repos`、`GET /repos/{owner}/{repo}/git/trees/...`、`GET /repos/{owner}/{repo}/git/blobs/{sha}`、`GET /repos/{owner}/{repo}/releases`

## 输出格式

txt 导出（及未勾选目录时的结构）示例：开头两行用户信息，随后每个项目 4 行（勾选发布版且该项目有发布版时追加发布版行，勾选目录时在最后追加项目目录行），项目之间空一行：

```text
用户名: octocat
个人简介: 一个 GitHub 用户

项目名: demo
项目描述: 一个示例项目
项目标签: python,cli
项目star: 12 协议: MIT 首次提交: 2026-12-18 最近更改: 2026-12-18
有发布版2个:v1.0 -- 2026-12-18；v0.9 -- 2026-11-20
项目目录（一层）: src/、README.md
```

- 没有描述或标签写 `无`，没有协议写 `未声明`
- 首次提交为仓库创建日期（本机时区，`YYYY-MM-DD`）
- 最近更改为最近一次推送日期（本机时区，`YYYY-MM-DD`）
- 「有发布版」行：`有发布版X个:名称1 -- 日期1；名称2 -- 日期2；名称3 -- 日期3`。`X` 取仓库真实发布版总数（例如共有 12 个就写 `12`，不随展示条数变化），程序默认只展示最新 3 个；名称取发布版名称（为空时退回标签名 `tag_name`），日期取发布版发布时间 `published_at`（缺失退回 `created_at`，本机时区 `YYYY-MM-DD`）；没有发布版的项目不输出该行
- 一键复制与 `.md` 导出的内容开头同样包含「用户名」「GitHub 个人简介」；勾选发布版后，有发布版的项目在项目块中另起一段输出 `有发布版X个:...`（MD 中前后空一行单独成段）；勾选目录后每个项目最末尾追加 `目录（仅一层）` 子列表

## 使用

1. 安装 Python 3.8+（需自带 tkinter，python.org 安装包默认包含）
2. 双击 `复制项目为Markdown.pyw`；没有关联 `.pyw` 时，在命令行运行 `py -3 复制项目为Markdown.pyw`（macOS / Linux 用 `python3`）
3. 首次粘贴 Token 并保存，之后点击「复制所有项目（Markdown）」即可

Token 用细粒度 Token 即可：仓库权限里的 `Metadata` 设为只读；需要读取私有仓库、输出目录、读取发布版或做内容级泄露检查时，给 `Contents` 只读权限，并在 Repository access 中选中对应仓库（权限不足的仓库在目录、发布版或泄露检查中会单独标注失败，不影响其他仓库）。GitHub 对 Token 的 REST 调用有每小时额度限制（通常 5000 次/小时），仓库极多时若触发限流，程序会自动收尾并给出已完成部分的报告。Token 只保存在本地 `token.txt`，已加入 `.gitignore`，不会进入仓库。

## 文件

| 文件 | 说明 |
| --- | --- |
| `复制项目为Markdown.pyw` | 主程序（仅标准库） |
| `screenshot.png` | 主界面截图 |

## License

[MIT](LICENSE)
