# Miniflux RSS 同步工具

将 Miniflux 中加星的文章自动转换为 Markdown，并通过 rclone 同步到 OneDrive/Obsidian；也可以为 Miniflux 未读文章生成中文 AI 导读并回写到原文章正文顶部。

## 工作流程

本项目包含两类后台任务：

```
收藏同步：Miniflux 加星文章 → Python 脚本 (HTML→MD + AI 初筛) → 临时目录 → rclone → OneDrive/Obsidian
AI 导读：Miniflux 未读文章 → Python 脚本生成中文导读 → 回写到 Miniflux 文章正文顶部
```

## 快速开始

### 1. 前置要求

- VPS / Linux 服务器
- Python 3.8+
- rclone（可选，用于云端同步）

### 2. 安装 rclone（如需云端同步）

```bash
# 安装 rclone
curl https://rclone.org/install.sh | sudo bash

# 配置 OneDrive（按提示操作）
rclone config
# 选择 "onedrive"，完成 OAuth 授权

# 验证配置
rclone lsd onedrive:/
```

### 3. 一键部署

```bash
curl -sL https://raw.githubusercontent.com/Mrxyx/miniflux-to-obsidian/main/install.sh | sudo bash
```

### 4. 配置

编辑配置文件：

```bash
sudo nano /opt/rss-sync/config.yaml
```

必须修改的配置项：

```yaml
miniflux:
  host: "https://your-miniflux-server.com"
  api_key: "your_api_key_here"  # Miniflux → 设置 → API Keys

rclone:
  enabled: true
  remote: "onedrive:/path/to/your/obsidian/inbox"  # 你的 Obsidian 目录
```

### 5. 测试运行

```bash
# 手动运行一次收藏同步
sudo systemctl start rss-sync.service

# 手动运行一次 AI 导读
sudo systemctl start rss-digest.service

# 查看日志
sudo journalctl -u rss-sync.service -u rss-digest.service -n 100 -f
```

## 常用命令

```bash
# 更新到最新版本（一条命令）
sudo rss-sync-update

# 查看整体后台任务状态
systemctl status rss-sync.target
systemctl list-timers rss-sync.timer rss-digest.timer

# 启动/停止全部定时任务
sudo systemctl start rss-sync.target
sudo systemctl stop rss-sync.target

# 立即停止全部定时任务，并停止当前正在运行的 Python 任务
sudo rss-sync-stop
# 等价于：sudo systemctl stop rss-sync.target rss-sync.timer rss-digest.timer rss-sync.service rss-digest.service

# 只停止收藏同步
sudo systemctl stop rss-sync.timer rss-sync.service

# 只停止 AI 导读
sudo systemctl stop rss-digest.timer rss-digest.service

# 查看日志
journalctl -u rss-sync.service -n 100 --no-pager
journalctl -u rss-digest.service -n 100 --no-pager
tail -f /var/log/rss_sync.log
tail -f /var/log/rss_digest.log

# 卸载
curl -sL https://raw.githubusercontent.com/Mrxyx/miniflux-to-obsidian/main/install.sh | sudo bash -s -- uninstall
```

## 目录结构

```
/opt/rss-sync/
├── sync_miniflux.py      # 收藏文章同步脚本
├── digest_miniflux.py    # 未读文章 AI 导读脚本
├── lib/                  # 功能模块
│   ├── ai.py             # Claude AI 分析
│   ├── cloud.py          # rclone 云端同步
│   ├── config.py         # 配置加载
│   ├── markdown.py       # Markdown 生成
│   └── miniflux.py       # Miniflux API
├── config.yaml           # 配置文件
├── config.example.yaml   # 配置示例
├── requirements.txt      # Python 依赖
├── logrotate.d/rss-sync  # 日志轮转配置
└── venv/                 # Python 虚拟环境
```

## 配置说明

| 配置项 | 说明 | 默认值 |
|--------|------|--------|
| `miniflux.host` | Miniflux 服务器地址 | - |
| `miniflux.api_key` | API Key | - |
| `claude.enabled` | 是否启用 AI 分析 | false |
| `claude.base_url` | API 地址（留空用官方） | - |
| `claude.api_key` | Claude API Key | - |
| `claude.model` | 模型名称 | claude-opus-4-5 |
| `claude.timeout` | 单次 AI API 请求超时时间（秒） | 60 |
| `sync.temp_path` | 临时保存目录 | `/root/rss_sync/temp_inbox` |
| `sync.limit` | 每次获取最大文章数 | 50 |
| `sync.unstar_after_sync` | 同步后取消收藏 | true |
| `rclone.enabled` | 是否启用云端同步 | true |
| `rclone.remote` | rclone 目标路径 | - |
| `logging.file` | 日志文件路径 | `/var/log/rss_sync.log` |
| `logging.level` | 日志级别 | INFO |

## 后台任务说明

- `rss-sync.service`：处理加星文章，生成 Markdown 文件并同步到 Obsidian。
- `rss-digest.service`：处理未读文章，生成 AI 导读并回写到 Miniflux 文章正文顶部。导读内容带有 `data-ai-digest` 标记，脚本会跳过已处理或已标记跳过的文章，避免重复生成。
- `rss-sync.target`：统一管理两组 timer。`systemctl stop rss-sync.target` 会停止后续定时触发；如需立刻停止当前正在运行的 Python 任务，请使用 `sudo rss-sync-stop`。

## 日志保留策略

项目会同时写入 systemd journal 和配置文件中的日志文件：

- `journalctl` 展示的是 systemd journal，保留时间由系统的 `journald` 配置决定，不由本项目直接控制。
- `/var/log/rss_sync.log` 和 `/var/log/rss_digest.log` 由项目写入，安装脚本会安装 logrotate 配置：每天或超过 5MB 时轮转，保留 3 份，自动压缩旧日志。

如需手动清理 systemd journal，可按需执行：

```bash
sudo journalctl --vacuum-time=7d
# 或限制 journal 总体空间
sudo journalctl --vacuum-size=200M
```


## 生成的 Markdown 格式

```markdown
---
source: Miniflux
imported: 2026-01-13
tags: [inbox]
original_url: "https://example.com/article"
author: "作者名"
feed: "RSS 源名称"
published: 2026-01-13
---

# 文章标题

> 来源: [RSS 源名称](https://example.com/article)

> [!ai]- AI 初筛（点击展开）
> **摘要**：文章摘要内容
> **主题**：AI/LLM, 编程/开发
> **收藏原因**：猜测用户收藏原因

## 原始内容

文章正文内容...

## 阅读状态
- [ ] 未读
- [ ] 已快速扫读
- [ ] 已精读

## 备注

```

## 故障排查

### rclone 同步失败

```bash
# 检查 rclone 配置
rclone listremotes
rclone lsd onedrive:/

# 手动测试同步
rclone move /root/rss_sync/temp_inbox onedrive:/your/obsidian/inbox --include "*.md" -v
```

### 权限问题

```bash
# 检查目录权限
ls -la /root/rss_sync/
ls -la /root/.config/rclone/
```

## License

MIT
