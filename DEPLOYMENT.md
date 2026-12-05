# 部署指南

本文包含 Windows 本机启动、Linux systemd 常驻进程和 Docker Compose 三种方式。应用默认使用 8000 端口，配置和运行数据写入项目的 `storage/` 目录。

## 部署前准备

- Python 3.10 或更新版本；Docker 部署不需要在主机安装 Python。
- 首次启动后，在页面右上角的“API / 中转站配置”中设置兼容 OpenAI API 的 Base URL、API Key 和模型。
- 主机需要能访问配置的模型服务和文章抓取来源。
- `storage/` 含 API 配置和缓存数据。请限制其文件权限，并定期备份。

## Windows

1. 安装 Python 3.10+，安装时启用 `Add Python to PATH`。
2. 在 PowerShell 进入项目目录并安装依赖：

```powershell
cd D:\AiProject\article-rewriter
py -3 -m venv venv
.\venv\Scripts\python.exe -m pip install --upgrade pip
.\venv\Scripts\python.exe -m pip install -r requirements.txt
```

3. 双击 `start.bat`，或在 PowerShell 中运行：

```powershell
.\venv\Scripts\python.exe -m uvicorn backend.app.main:app --host 127.0.0.1 --port 8000
```

浏览器访问 <http://127.0.0.1:8000>。停止服务时，在运行窗口按 `Ctrl+C`。

更新代码后重新执行 `pip install -r requirements.txt`，再重启服务。备份时复制整个 `storage` 文件夹。

## Linux 进程启动

以下以 Ubuntu/Debian 和 `/opt/article-rewriter` 为例。将项目文件放到该目录；如从 Git 获取，请将示例仓库地址替换为实际地址。

```bash
sudo apt update
sudo apt install -y python3 python3-venv python3-pip
sudo useradd --system --user-group --create-home --home-dir /opt/article-rewriter --shell /usr/sbin/nologin article-rewriter
sudo mkdir -p /opt/article-rewriter
sudo chown -R article-rewriter:article-rewriter /opt/article-rewriter
```

将项目文件复制到 `/opt/article-rewriter` 后，创建虚拟环境并安装依赖：

```bash
cd /opt/article-rewriter
sudo -u article-rewriter python3 -m venv .venv
sudo -u article-rewriter .venv/bin/pip install --upgrade pip
sudo -u article-rewriter .venv/bin/pip install -r requirements.txt
sudo -u article-rewriter mkdir -p storage/images
```

先以前台进程验证启动：

```bash
sudo -u article-rewriter .venv/bin/uvicorn backend.app.main:app --host 127.0.0.1 --port 8000
```

在服务器本机访问 `http://127.0.0.1:8000` 验证；确认无误后按 `Ctrl+C`，再配置 systemd。默认监听回环地址，远程访问请通过受控的反向代理或 VPN。

创建 `/etc/systemd/system/article-rewriter.service`：

```ini
[Unit]
Description=Article Rewriter Web App
After=network-online.target
Wants=network-online.target

[Service]
Type=simple
User=article-rewriter
Group=article-rewriter
WorkingDirectory=/opt/article-rewriter
Environment=PYTHONUNBUFFERED=1
Environment=PYTHONDONTWRITEBYTECODE=1
ExecStart=/opt/article-rewriter/.venv/bin/uvicorn backend.app.main:app --host 127.0.0.1 --port 8000
Restart=on-failure
RestartSec=5
NoNewPrivileges=true
PrivateTmp=true
ProtectSystem=full
ReadWritePaths=/opt/article-rewriter/storage

[Install]
WantedBy=multi-user.target
```

加载并启动：

```bash
sudo systemctl daemon-reload
sudo systemctl enable --now article-rewriter
sudo systemctl status article-rewriter
```

查看实时日志、重启或停止：

```bash
sudo journalctl -u article-rewriter -f
sudo systemctl restart article-rewriter
sudo systemctl stop article-rewriter
```

服务绑定 `127.0.0.1`，适合与同机反向代理配合。仅在受控内网直接访问时，可把 `ExecStart` 中的地址改为 `0.0.0.0`，并配置防火墙限制来源。

## Linux Docker Compose

安装 Docker Engine 和 Docker Compose Plugin 后，在项目根目录执行：

```bash
mkdir -p storage/images
sudo chown -R 10001:10001 storage
docker compose build
docker compose up -d
docker compose ps
docker compose logs -f
```

默认只将服务发布到宿主机 `127.0.0.1:8000`。浏览器在服务器本机访问 `http://127.0.0.1:8000`；需要从外部使用时，建议通过同机反向代理提供 HTTPS，并配置身份验证或 VPN 访问。不要直接把无登录保护的应用端口暴露到公网。

常用操作：

```bash
# 停止并移除容器，保留 storage 数据
docker compose down

# 更新代码后重新构建并启动
docker compose up -d --build

# 查看容器健康状态
docker compose ps
```

Compose 将主机 `storage/` 挂载到容器 `/app/storage`，重建镜像不会清除 API 配置、热点数据、推送日志和图片缓存。更改监听地址或端口可在启动前设置环境变量或写入 `.env`（已被 `.gitignore` 忽略），例如：

```bash
# 仅改端口
APP_PORT=8080 docker compose up -d

# 需要监听全部网卡（注意配合防火墙或反向代理做好访问控制）
APP_HOST=0.0.0.0 APP_PORT=8000 docker compose up -d
```

## 数据备份与恢复

至少备份整个 `storage/` 目录，其中包括 `config.json`（含 API Key）、`hotspot_config.json`、`hotspots.json`、`push_logs.json` 和 `images/`。备份文件应妥善限制访问权限。

Linux 停止服务后可打包：

```bash
sudo systemctl stop article-rewriter
sudo tar -czf article-rewriter-storage-$(date +%F).tar.gz -C /opt/article-rewriter storage
sudo systemctl start article-rewriter
```

Docker 部署也备份宿主机项目目录下的 `storage/`。恢复时停止应用，将备份内容还原到该目录，再启动服务。

## 安全说明

当前应用没有内置用户登录和权限管理，API 配置文件以明文保存在 `storage/config.json`。建议仅供本机或受控内网使用；公网部署时应通过 HTTPS 反向代理加访问控制，并限制 `storage/` 目录权限。
