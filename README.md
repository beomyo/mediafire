# MediaFire 工具箱

面向 Windows 的 Python 桌面工具，用于采集下载链接、批量下载 MediaFire 文件，以及整理下载后的图片和视频。

## 功能

- **配置设置**：在界面管理分类、代理、下载并发和本地目录。
- **采集 URL**：按分类采集链接，将结果保存为 JSON。
- **下载**：查看待下载链接，按来源分组选择条目，或批量处理。支持下载历史和失效链接记录。
- **文件整理**：使用 WinRAR 解压归档，使用 CaesiumCLT 压缩图片，并将图片和视频整理到各自的目录。

## 安装

在 Windows 上使用带 Tkinter 的 Python 3.10 或更新版本。在 PowerShell 中运行：

```powershell
git clone https://github.com/beomyo/mediafire.git
cd mediafire
python -m pip install requests beautifulsoup4 selenium
```

从各工具的发布渠道获取第三方工具，并按下表放入项目目录。Chrome for Testing 和 ChromeDriver 的版本应匹配，Chrome 解压后保留完整目录。

| 工具 | 项目内的可执行文件路径 |
| --- | --- |
| Chrome for Testing | `lib/tools/chrome-win64/chrome.exe` |
| ChromeDriver | `lib/tools/chromedriver-win64/chromedriver.exe` |
| WinRAR | `lib/tools/WinRAR/WinRAR.exe` |
| CaesiumCLT | `lib/tools/caesiumclt/caesiumclt.exe` |

## 使用

```powershell
python app.py
```

1. 在 **配置设置** 中填写本机的临时目录、图片目录和视频目录。按需调整分类与代理设置。
2. 打开 **采集 URL** 生成 JSON。默认输出位置为 `output/`。
3. 打开 **下载**，查看待下载条目或选择链接下载。

界面将设置保存到项目根目录的 `config.json`。下载历史和失效链接默认记录在 `lib/state/`。
