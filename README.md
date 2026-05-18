# GptWallpaperTray

Windows 托盘小工具：按 Cron 定时调用 OpenAI 生图，自动设为桌面壁纸并归档到本地文件夹。

支持 **LLM 随机维度** + **标签历史去重**，在保留你核心提示词（真实感、风格）的前提下，让每次出图场景更丰富、不易重复。

---

## 功能概览

| 能力 | 说明 |
|------|------|
| 定时生图 | 5 段 Cron 表达式（分 时 日 月 周），到点自动跑一轮 |
| OpenAI 生图 | 默认 `gpt-image-2`，尺寸推荐 `1536x1024`，自动裁切为 1920×1080 |
| 随机维度 | 可选：场景 / 主题·行为 / 着装 / 表情 / 光线，由 LLM 生成词组后附加到提示词 |
| 防重复 | 记录各维度标签出现次数，下次生成时鼓励**新标签**、回避高频项 |
| 本地代理 | 支持 SOCKS5 / HTTP / HTTPS（如 Clash mixed-port `127.0.0.1:7897`） |
| 托盘常驻 | 单击打开配置，右键：打开 / 立即生成 / 退出 |
| 一键打包 | `tray_app/build.bat` → 单文件 `GptWallpaperTray.exe` |

---

## 工作流程

```
用户提示词（原样保留）
        │
        ▼
  [可选] LLM 随机维度（gpt-4.1 等）
        │  输入：勾选维度 + 标签历史
        │  输出：JSON { scene, activity, ... }
        ▼
  拼接「本次画面要素」
        │
        ▼
  OpenAI Images API（gpt-image-2）
        │
        ▼
  中心裁切 16:9 → 1920×1080 → 设壁纸 + 保存 PNG
        │
        ▼
  更新标签历史 → 写入 config.json
```

**设计要点**：LLM **不扩写**你的主提示词，只补充随机维度，避免「拓写后真实感下降」；标签历史用于降低「总在海边 / 总在做饭」这类重复。

---

## 环境要求

- Windows 10 / 11
- Python 3.10+（源码运行或打包时需要）
- [OpenAI API Key](https://platform.openai.com/api-keys)（需有 Images API 权限）
- 若无法直连 `api.openai.com`，需本机代理（如 Clash）并填写 mixed-port

---

## 快速开始

### 方式一：直接运行 EXE（推荐）

1. 从 `tray_app/dist/GptWallpaperTray.exe` 启动（需自行打包，见下方「打包」）
2. 任务栏右下角找到托盘图标，**单击**打开配置
3. 填写 **OpenAI API Key**、**提示词**、**保存路径**，按需设置 Cron
4. 点击 **保存并收回托盘**

### 方式二：Python 源码运行

```powershell
cd tray_app
pip install -r requirements.txt
python tray_app.py
```

---

## 配置说明

配置保存在本机，**不会**随仓库提交：

```
%APPDATA%\GptWallpaperTray\config.json
```

| 配置项 | 说明 |
|--------|------|
| `cron` | 定时表达式，如 `0 9 * * *`（每天 9:00） |
| `prompt` | 核心创作意图，会原样交给生图模型 |
| `save_dir` | 壁纸 PNG 与 `_prompt.txt` 存档目录 |
| `openai_api_key` | OpenAI Key（仅本地存储） |
| `openai_chat_model` | 随机维度用，默认 `gpt-4.1` |
| `openai_model` / `size` / `quality` | 生图模型与参数 |
| `dim_enabled` | 各随机维度是否启用 |
| `tag_history` | 各维度标签及出现次数 |
| `proxy_*` | 是否启用代理及类型、主机、端口 |

### Cron 示例

| 表达式 | 含义 |
|--------|------|
| `0 9 * * *` | 每天 09:00 |
| `*/30 * * * *` | 每 30 分钟 |
| `0 8,20 * * *` | 每天 08:00 与 20:00 |
| `20 10,14,16,17 * * *` | 每天 10:20、14:20、16:20、17:20 |

### 随机维度建议

- **写实壁纸**：通常只勾选 **场景** + **主题/行为** 即可
- **着装 / 表情 / 光线**：会增加画面变化，也可能让风格更「摆拍」，按需开启
- 界面可 **查看完整历史** / **清空历史**，重新开始标签池

### 代理（Clash 等）

- 默认：`SOCKS5` → `127.0.0.1:7897`（Clash Verge 常见 mixed-port）
- 系统代理关闭时，仍可勾选「启用代理」访问 OpenAI
- 生图超时默认 300 秒，可在界面说明中查看

---

## 项目结构

```
gpt-image-bizhi/
├── README.md
├── tray_app/
│   ├── tray_app.py      # 主程序（GUI + 调度 + 生图流水线）
│   ├── requirements.txt
│   ├── build.bat        # PyInstaller 单文件打包
│   └── dist/            # 打包输出（已 gitignore）
├── set_wallpaper/
│   └── set_wallpaper.py # 独立设壁纸脚本（可被其他工具复用）
└── tasks.json           # 批量任务示例（非托盘主流程）
```

---

## 打包为 EXE

```powershell
cd tray_app
.\build.bat
```

输出：`tray_app\dist\GptWallpaperTray.exe`

打包前请关闭正在运行的旧版 EXE，否则可能因文件占用导致失败。

---

## 安全与隐私

- **API Key** 仅存于 `%APPDATA%\GptWallpaperTray\config.json`，仓库内默认值为空字符串
- `.gitignore` 已排除：`dist/`、`*.png`、`output/`、`.env` 等
- 请勿将 `config.json` 或含 `sk-` 的文件提交到 Git
- 若 Key 曾误提交，请在 OpenAI 后台轮换密钥

---

## 常见问题

**Q: 连接失败 / Request timed out？**  
检查 Clash 是否启动、端口是否为 mixed-port（常见 7897，不是 7987），界面中代理是否已启用。

**Q: 壁纸题材总重复？**  
确认已勾选随机维度；多跑几次让标签历史积累；或清空历史后重试。LLM 会优先开拓**新标签**。

**Q: 画面不够真实？**  
提示词写清「写实 / 自然光 / 电影感」等核心风格；减少勾选过多维度；不要让 LLM 扩写主提示词（本工具已改为仅附加维度词）。

**Q: 托盘图标点不开？**  
右键托盘 →「打开配置」；或结束进程后重新启动。

---

## 技术栈

- GUI：Tkinter  
- 托盘：pystray  
- 调度：APScheduler（CronTrigger）  
- 图像：Pillow（裁切 / LANCZOS 缩放）  
- API：OpenAI Python SDK + httpx（可选 SOCKS 代理）  

---

## License

本项目为个人工具项目，按需自用与修改。
