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
- 点击「复制所有项目（Markdown）」后获取当前账号名下的全部仓库（含 Token 可见的私有仓库、Fork、归档仓库），自动翻页，按最近推送时间从新到旧排列，整理为 Markdown 写入剪贴板
- 下方「导出为文件」小按钮旁有互斥勾选的 `MD` / `txt`：勾选后点击按钮会弹出 Windows 另存为窗口选择保存路径，再拉取最新仓库写入文件（`.md` 为 `#` 标题 + 列表的真 Markdown，`.txt` 为下方四行纯文本）
- Token 失效时自动退回填写页；断网、限流等错误显示在按钮下方，不会清掉已保存的 Token
- 纯 Python 标准库，无第三方依赖；只调用 GitHub 的 `GET /user` 和 `GET /user/repos` 两个只读接口

## 输出格式

每个项目 4 行，项目之间空一行：

```md
项目名: demo
项目描述: 一个示例项目
项目标签: python,cli
项目star: 12 协议: MIT 最近更改: 2026-12-18
```

- 没有描述或标签写 `无`，没有协议写 `未声明`
- 最近更改为最近一次推送日期（本机时区，`YYYY-MM-DD`）

## 使用

1. 安装 Python 3.8+（需自带 tkinter，python.org 安装包默认包含）
2. 双击 `复制项目为Markdown.pyw`；没有关联 `.pyw` 时，在命令行运行 `py -3 复制项目为Markdown.pyw`（macOS / Linux 用 `python3`）
3. 首次粘贴 Token 并保存，之后点击「复制所有项目（Markdown）」即可

Token 用细粒度 Token 即可：仓库权限里的 `Metadata` 设为只读；需要读取私有仓库时再给 `Contents` 只读，并在 Repository access 中选中对应仓库。Token 只保存在本地 `token.txt`，已加入 `.gitignore`，不会进入仓库。

## 文件

| 文件 | 说明 |
| --- | --- |
| `复制项目为Markdown.pyw` | 主程序（仅标准库） |
| `screenshot.png` | 主界面截图 |

## License

[MIT](LICENSE)
