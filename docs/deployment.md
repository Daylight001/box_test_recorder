# 部署与运维指南

本文档补充 Windows 手动环境排错、Ubuntu 单机中文字体与数据备份、本地历史回放，以及 Ubuntu 局域网多人共享服务的完整部署步骤。

---

## Windows 手动安装与排错

当 `Start.cmd -Setup` 自动配置失败时，可按以下步骤手动排查与启动。

从开始菜单打开 **Miniforge Prompt**，进入项目根目录（确认存在 `environment.yml` 和 `app.py`）：

```cmd
cd /d "D:\path\to\box_test_recorder"
conda --version
set "BOX_RECORDER_ENV=%LOCALAPPDATA%\FiveAges\BoxTestRecorderRuntime\box-test-recorder"
```

1. **创建或补齐环境**（仅使用 `conda-forge` 软件源）：

   ```cmd
   REM 首次创建
   conda create --prefix "%BOX_RECORDER_ENV%" --override-channels -c conda-forge --file environment.yml

   REM 若环境已存在（conda-meta\history 存在），改为补齐依赖
   conda install --prefix "%BOX_RECORDER_ENV%" --override-channels -c conda-forge --file environment.yml
   ```

2. **核验依赖来源与版本**（第一条命令应无输出；后续应显示 `Python 3.14.x` 与 `Dependencies OK`）：

   ```cmd
   findstr /M /I /L /C:"repo.anaconda.com" "%BOX_RECORDER_ENV%\conda-meta\*.json"
   conda run --prefix "%BOX_RECORDER_ENV%" python --version
   conda run --prefix "%BOX_RECORDER_ENV%" python -c "import paramiko, PIL, openpyxl, reportlab; print('Dependencies OK')"
   ```

3. **手动启动服务**：

   ```cmd
   conda run --no-capture-output --prefix "%BOX_RECORDER_ENV%" python -B app.py
   ```

   访问 `http://127.0.0.1:8765/`，按 `Ctrl+C` 停止。手动安装成功后，可再执行一次 `Start.cmd -Setup` 登记 Miniforge 路径以恢复双击启动。

### Windows 本地数据与凭据位置

- **运行环境**：`%LOCALAPPDATA%\FiveAges\BoxTestRecorderRuntime`（同一 Windows 用户的多份源码共用）。
- **测试台账与附件**：`%LOCALAPPDATA%\FiveAges\BoxTestRecorder`（包含 `records.sqlite3`、`evidence/` 及多机器人分库目录 `robots/`）。停止服务后可整体备份该目录。
- **密码存储**：勾选「记住密码」时使用 Windows DPAPI 绑定当前系统用户加密保存；亦支持留空密码使用本机 SSH 密钥。

---

## Ubuntu 单机启动

### 1. 环境初始化

使用 Linux 64 位 Miniforge（仅从 `conda-forge` 安装）：

```bash
conda create -n box-test-recorder --override-channels -c conda-forge --file environment.yml
conda activate box-test-recorder
grep -rl 'repo\.anaconda\.com' "$CONDA_PREFIX/conda-meta/"   # 预期无输出且退出码为 1
python --version
python -c 'import paramiko, PIL, openpyxl, reportlab; print("Dependencies OK")'
```

### 2. PDF 中文字体配置

Ubuntu 默认使用 **fonts-wqy-zenhei** 的文泉驿正黑 TrueType 集合（仓库不随源码分发字体文件）：

```bash
sudo apt install fonts-wqy-zenhei
```

如无 root 权限，可将 `wqy-zenhei.ttc` 及对应版权文件放置于 `~/.local/share/fonts/box-test-recorder/`；如需使用其他含中文字形的 `.ttf` / `.ttc` 字体，可设置环境变量：

```bash
export BOX_RECORDER_PDF_FONT="/abs/path/to/font.ttc"
export BOX_RECORDER_PDF_FONT_INDEX=0   # .ttc 集合按需指定字面索引
```

### 3. 启动与数据目录

```bash
./start.sh               # 默认启动并打开 http://127.0.0.1:8765/
./start.sh --no-browser  # 不自动打开浏览器
```

- 默认数据目录：`$XDG_DATA_HOME/box-test-recorder`（未设置时为 `~/.local/share/box-test-recorder`；若历史目录 `~/FiveAges/BoxTestRecorder` 已存在则优先沿用）。可通过 `--data-dir` 显式指定。
- 桌面环境支持系统目录选择弹窗与 `xdg-open` 打开下载批次；无桌面环境自动降级为网页目录浏览或手动输入绝对路径。
- Ubuntu 端不持久化明文 SSH 密码，推荐使用 SSH 密钥（密码留空）或每次输入临时密码，并预先在 `known_hosts` 中核对机器人主机公钥。

---

## 历史回放与合成演练

### 本地历史目录回放

使用独立端口和独立数据目录启动回放，避免演练记录污染现场台账（回放根目录下需包含 `YYYY-MM-DD` 子目录）：

```powershell
# Windows
.\Start.ps1 -Port 18765 -ReplayRoot '<本地 execution_records 父目录>' -DataDir '<独立回放数据目录>'
```

```bash
# Ubuntu
./start.sh --no-browser --port 18765 --replay-root '<本地 execution_records 父目录>' --data-dir '<独立回放数据目录>'
```

回放模式支持与真机连接一致的扫描、记录、下载与四格式导出流程。

### 远端／云端合成演练

在测试服务器上运行（仅需 Python 3.9+ 标准库）：

```bash
python3 simulate_robot.py "$HOME/box-recorder-simulation/execution_records" --count 12
realpath ~/box-recorder-simulation/execution_records
```

随后在测试台「连接设置」填入该主机的 SSH 信息与上面打印的绝对路径（需支持非交互式 SSH 与 SFTP 并提前核对 `known_hosts`），即可模拟真实 SSH 联调。

---

## Ubuntu 局域网共享部署

共享服务允许局域网内多名测试员通过 HTTPS 登录并协同编辑同一台账，原始数据在服务端打包为 ZIP 后由浏览器下载。

### 1. 安装共享服务依赖

在已完成上述 Ubuntu 单机环境与字体配置后，额外安装固定版本依赖：

```bash
conda activate box-test-recorder
conda install --override-channels -c conda-forge 'starlette=1.9.0' 'uvicorn=0.55.0'
grep -rl 'repo\.anaconda\.com' "$CONDA_PREFIX/conda-meta/"
python -B verify_shared.py -v
```

### 2. 模式一：合成／回放数据共享模式

以专用非 root 系统用户运行 **单进程**，`--data-dir` 必须位于本地磁盘且权限为 `0700`（禁止直接挂载单机台账或网络共享目录；若需迁移旧库，请停源服务后复制独立副本并首次启动传入 `--adopt-existing-copy`）：

```bash
umask 077
LAB=$(mktemp -d "$HOME/box-recorder-lan.XXXXXX")
DAY=$(TZ=Asia/Shanghai date +%F)
python -B simulate_robot.py "$LAB/execution_records" --day "$DAY" --count 12 --step-seconds 0

# 创建登录账号（密码不少于 12 位，文件仅保存 scrypt 哈希）
./start-server.sh set-password --accounts "$LAB/accounts.json" pilot-a
./start-server.sh set-password --accounts "$LAB/accounts.json" pilot-b

HOST='<服务器私网 IPv4>'
ORIGIN="https://$HOST:18443"
printf '%s\n' "$HOST" '<获准测试电脑私网 IPv4>' > "$LAB/allowed-clients.txt"

./start-server.sh serve --host "$HOST" --port 18443 --origin "$ORIGIN" \
  --client-file "$LAB/allowed-clients.txt" --data-dir "$LAB/lan-data" \
  --replay-root "$LAB/execution_records" --day "$DAY" --accounts "$LAB/accounts.json" \
  --tls-cert '/path/to/site.crt' --tls-key '/path/to/site.key'
```

### 3. 模式二：机器人 SSH/SFTP 真机共享模式

与 `--replay-root` **互斥**，使用独立的数据目录与账号文件。多账号部署可通过可重复的 `--robot-operator <登录账号>` 指定允许切换机器人连接的操作员；其余用户可正常核验记录、查看照片与下载数据包。部署前可运行 `python -B verify_shared_robot.py -v` 进行回环模拟验证。

```bash
umask 077
CONF="$HOME/box-recorder-robot"
mkdir -p "$CONF"
./start-server.sh set-password --accounts "$CONF/accounts.json" operator

# 机器人目标白名单与已核对的主机公钥（空名单时可启动但禁止连接）
touch "$CONF/robot-targets.txt" "$CONF/robot-known-hosts"

HOST='<服务器私网 IPv4>'
CLIENT='<获准访问客户端 IPv4>'
./start-server.sh serve --host "$HOST" --port 18444 --origin "https://$HOST:18444" \
  --allow-client "$CLIENT" --data-dir "$CONF/data" --accounts "$CONF/accounts.json" \
  --robot-targets "$CONF/robot-targets.txt" --robot-known-hosts "$CONF/robot-known-hosts" \
  --tls-cert '/path/to/site.crt' --tls-key '/path/to/site.key'
```

#### 真机共享安全与连接要点

1. **目标白名单与主机公钥**：`robot-targets.txt` 每行填写一个已批准的私网 `IPv4:端口`（如 `192.168.10.25:22`）；`robot-known-hosts` 登记经独立渠道核对的 OpenSSH 主机公钥（默认端口写 `IP`，非默认端口写 `[IP]:端口`）。工具绝不自动信任首次出现的主机密钥。
2. **认证方式**：可传入 `--robot-key-file '<服务用户专用私钥>'`（权限 `0600`）；若在网页经 HTTPS 手动输入密码，密码仅驻留进程内存、不落盘且不回显，重启后需重新输入。
3. **机器人侧权限**：旧版执行记录格式可使用只读 SFTP 账号；PalletFlow 格式需要机器人侧允许执行固定只读 Python 3 作业库查询并开放 SFTP 证据读取。
4. **HTTPS 与反向代理**：默认仅对显式放行的私网地址开放访问（`--client-file` 改动实时生效，也可用 `--allow-client` 或 `--allow-subnet 192.168.50.0/24` 放行同网段，网段放行不免登录）。推荐使用同机 HTTPS 反向代理（参考 [`deploy/Caddyfile.example`](../deploy/Caddyfile.example)），后端仅监听 `127.0.0.1` 并配合 `--trusted-proxy 127.0.0.1`。请勿向公网端口转发。
5. **并发、任务配额与备份**：
   - 同一记录的过期并发修订返回 `409` 并保留页面草稿供核对；
   - 原始 ZIP 下载任务按提交账号隔离，默认单任务上限 `1 GiB`、合计保留 `25` 个任务、到期 `7` 天；
   - 停服后请整体备份 `--data-dir`（包含台账、照片、已导入台账与 `raw-jobs/`）；账号文件与私钥按运维安全规范单独保管，勿放入源码仓库或普通交接包。
