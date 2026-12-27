# 机器人搬箱测试台（Box Test Recorder）

一款面向机器人拆垛／码垛与搬箱现场测试的轻量级 Web 工作台。工具以只读方式实时同步机器人执行日志与感知影像，帮助测试人员高效完成现场结果核验、异常归类、分阶段统计、原始感知数据按需拉取，以及 Excel / CSV / PDF / 可导入交接包的一键交付。

## 核心特性

- **向导式机器人连接与自动探测**
  - 只需填写机器人 IP、SSH 账号与密码（留空可自动读取本机 `~/.ssh/config` 私钥免密登录），点击 **「测试并自动识别」** 即可自动探测机器人上的数据格式（PalletFlow 新版作业库／旧版 `execution_records`）与数据根目录。
  - 端口、扫描方式与自定义目录收进「高级设置」折叠区；内置快捷模板，降低新手首次配置门槛。
  - 顶栏提供 4 态高亮连接状态胶囊（未连接琥珀警示、异常红色警示、连接中蓝色、已同步绿色），未连接或断连时顶部自动弹出防误判警示条。
- **实时同步与异常自动捕获**
  - 后台只读轮询机器人作业库、分阶段执行记录与站点日志，与图片加载、原始数据下载彼此隔离，网络波动自动重试。
  - 自动捕获抓取／放置失败或中断、中间步骤失败（如调腰 `place_adjust_waist`、转运 `transit_to_place` 等）、步骤超时（含 `exceeded its deadline`）、底盘任务执行失败及手动停止，为未编辑记录预填「执行异常」草稿与报错日志；人工保存结果永不被后续同步覆盖。
- **高效现场记录与排查图片工作台**
  - 工业浅灰仪表台界面，支持舒适／紧凑视图、快捷结果分段、测试阶段区间筛选与可折叠高级筛选。
  - 点击任意行在右侧抽屉快速编辑，支持 `Ctrl+V` 剪贴板贴图、读取机器人箱体照与辅助箱色提示；内置宽屏三栏 **「选择排查图片」工作台**（类别筛选 + 缩略图 + 实时大图预览），支持键盘 `←`／`→`、`Space`、`Enter` 高速勾选，并严格隔离仅时间接近的待核对图片（仅预览、不可误加）。
  - 支持断网手工新增记录，恢复连接后按取放格位与时间一键关联机器人日志。
- **测试阶段管理与抓放推断**
  - 按算法参数、代码版本或测试条件划分阶段，支持编辑任意阶段（含默认阶段，生效时间锁定 `00:00:00` 不可删除）与单阶段／区间统计。
  - 支持按机器人动作日志自动填入拆码方式；进阶的「托盘布局与抓放推断」默认折叠，内置一键标准摆盘填充与拆垛空盘防呆提醒。
- **原始数据按类下载与多格式交付**
  - 支持按全天、时间段、现场结果、手动勾选及 PalletFlow 8 类感知目录组合下载，具备任务队列、暂停／继续／取消与跨进程断点续传。
  - 一键导出 **Excel**、**CSV**、**PDF** 与 **单日／多日测试资料包 ZIP**；支持 **「导入交接包」** 预览冲突并独立查看复盘。
- **无机器人合成演练 & 多端部署**
  - 内置零外部依赖的合成数据生成器 `simulate_robot.py`，无需真机即可 1 分钟完整体验核心流程。
  - 同一套代码支持 **Windows 单机**、**Ubuntu 单机** 与 **Ubuntu 局域网 HTTPS 多人共享服务** 三种部署形态。

## 部署模式概览

| 部署模式 | 启动入口 | 原始数据保存方式 | 适用场景 |
|---|---|---|---|
| Windows 64 位单机 | `Start.cmd` | 直接写入本机选定目录 | 现场测试笔记本日常单机使用 |
| Ubuntu 单机 | `./start.sh` | 直接写入本机选定目录 | Linux 工作站或开发机单机使用 |
| Ubuntu 局域网共享服务 | `./start-server.sh serve` | 服务端打包 ZIP，浏览器下载 | 多名测试员协同记录同一台账 |

> 请勿让不同部署模式或两个进程同时打开同一个数据目录。完整部署与运维指南见 [docs/deployment.md](docs/deployment.md)。

## 快速开始

### 1. Windows 单机（推荐现场使用）

1. 安装 64 位 **Miniforge**，克隆或解压本仓库。
2. 从开始菜单打开 **Miniforge Prompt**，进入项目目录并初始化独立环境（仅从 `conda-forge` 安装）：

   ```cmd
   cd /d "D:\path\to\box_test_recorder"
   Start.cmd -Setup
   ```

3. 看到「环境配置完成」后，日常直接双击 **`Start.cmd`** 即可启动并自动打开 `http://127.0.0.1:8765/`。

### 2. Ubuntu 单机

```bash
conda create -n box-test-recorder --override-channels -c conda-forge --file environment.yml
conda activate box-test-recorder
./start.sh          # 默认打开 http://127.0.0.1:8765/；加 --no-browser 可不自动弹窗
```

> Ubuntu 导出中文 PDF 需安装中文字体（推荐 `sudo apt install fonts-wqy-zenhei`），详情见 [docs/deployment.md](docs/deployment.md#ubuntu-单机启动)。

### 3. 无机器人 1 分钟合成演练

无需连接任何真机，`simulate_robot.py` 仅依赖 Python 标准库即可生成含头摄示意图与失败样例的合成执行目录：

```powershell
# Windows (PowerShell)
$demo = Join-Path $env:LOCALAPPDATA 'FiveAges/BoxTestRecorderSimulation'
conda run --prefix "$env:LOCALAPPDATA\FiveAges\BoxTestRecorderRuntime\box-test-recorder" python .\simulate_robot.py (Join-Path $demo 'execution_records') --count 12
.\Start.ps1 -Port 8766 -ReplayRoot (Join-Path $demo 'execution_records') -DataDir (Join-Path $demo 'app-data')
```

```bash
# Ubuntu
LAB=$(mktemp -d "$HOME/box-recorder-local.XXXXXX")
DAY=$(TZ=Asia/Shanghai date +%F)
python -B simulate_robot.py "$LAB/execution_records" --day "$DAY" --count 12 --step-seconds 0
./start.sh --no-browser --port 18765 --replay-root "$LAB/execution_records" --data-dir "$LAB/local-data"
```

启动后访问对应端口，选择当天日期并点击「手动刷新」即可体验完整核验、统计与导出流程。

## 日常使用流程

### 1. 连接机器人

1. 点击页面右上角连接状态胶囊（未连接时为醒目琥珀色提示）打开连接弹窗。
2. 在基础区填入 **机器人 IP／主机名**、**SSH 账号**、**SSH 密码**（若本机已配置 SSH 免密私钥可留空密码；Windows 支持勾选「记住密码」，使用本机 Windows DPAPI 绑定当前系统用户加密保存）。
3. 点击 **「测试并自动识别」**，工具会通过只读 SSH 自动扫描常见目录，识别数据格式并回填路径；若发现多个候选目录可直接点选。
4. 点击 **「保存并同步」** 开始实时拉取。首次连接新机器需在本机 SSH `known_hosts` 中核对并登记主机密钥；如需自定义端口、扫描方式或根目录，展开下方 **「高级设置」** 即可调整。

### 2. 现场核验与排查图片

- **实时同步与异常预填**：连接后默认每秒自动同步一轮（可暂停）。机器人报告执行失败、中间步骤失败、超时或底盘异常时，未人工编辑的记录会自动预填为「执行异常」并附上原始错误日志。
- **右侧抽屉核验**：点击表格任意行打开编辑抽屉，确认 **现场结果**、**箱色**、**拆／码垛方式**、**偏移方向**（以机器人放箱朝向为前方，按机器人视角区分左右）、**异常类型与说明** 及 **下层箱色**（首层不适用，其余自动推算并允许人工修正）。支持 `Ctrl+V` 直接粘贴现场截图。
- **排查图片工作台**：点击 **「选择排查图片」** 打开三栏工作台，按抓取、放置、复核与腕部感知分类筛选；用 `←`／`→` 浏览大图、`Space` 勾选、`Enter` 加入本地记录（原始机器人目录始终只读）。勾选「含同时间段待核对（仅预览）」可辅助比对，但不允许误写入台账。
- **断网补录**：离线时通过「手工新增」记录，恢复连接后在编辑抽屉核对候选时间并「确认关联」，保留原有手工序号与信息。

### 3. 测试阶段管理

- 参数、算法版本或托盘条件变化时，在「阶段说明」中新建阶段；主界面支持按 **全部阶段 / 单阶段 / 阶段区间** 联动筛选顶部 KPI 与明细表。
- 所有阶段（包括默认阶段）均支持编辑名称、默认拆码方式、参数条件与托盘布局；默认阶段生效时间固定为 `00:00:00` 且不可删除。
- 常规满盘拆、空盘码测试无需配置高级推断参数；若需按特定初始摆盘推演抓放方式，可展开 **「托盘布局与抓放推断（可选）」**，使用快捷模板一键填入并配合防呆提示避免配置失误。

### 4. 原始数据下载与报表交付

- **原始数据下载**：在「下载与导出 → 下载机器人原始文件」按全天、分钟级时段、现场结果或手动勾选拉取远程目录。PalletFlow 连接支持按需筛选 8 类感知目录（`perc-grasp`、`grasp-selection`、`hold-verification`、`perc-place`、`place-selection`、`place-verification`、`wrist_capture`、`wrist_ibvs`），支持任务排队、暂停／继续／取消与断点续传。
- **多格式导出与交接**：
  - **Excel**：测试明细 + 统计汇总 + 异常明细；
  - **CSV**：UTF-8 编码，格位使用不换行连字符（U+2011）避免被 Excel 误识别为日期；
  - **PDF**：含统计口径、阶段条件、分组统计、异常记录与现场／随报告导出的机器人照片；
  - **测试资料包 ZIP**：单日保留扁平结构，多日自动生成 `汇总/` + 按 `YYYY-MM-DD/` 拆分目录，并附 `交接数据.json`（不含 SSH 凭据与原始大目录，单包限 64 MiB）。接收方通过 **「导入交接包」** 预览新增／重复／冲突后即可独立查看与出报告。
- **统计口径**：`放置到位率 = 放置到位 ÷ (放置到位 + 放置未到位)`；「执行异常」与「待确认」不计入分母。

## 支持的机器人数据格式

| 数据格式 | 典型目录结构 | 读取机制 | 感知与排查图片能力 |
|---|---|---|---|
| **PalletFlow 作业与感知记录（新版）** | `<data>/vision_io/palletflow/` 与同级 `jobs.executions.sqlite3`、`logs/station/grasp_*.log` | 通过 SSH 执行固定只读 Python 3 查询 + SFTP 读取证据 | 支持 8 类感知目录按需下载、三栏排查图片工作台与执行 ID 精准关联 |
| **旧版执行记录（`execution_records`）** | `<root>/YYYY-MM-DD/<执行目录>/task.json` | SSH / SFTP 扫描日期目录与 `task.json` | 支持读取头摄抓取／放置参考帧与箱色辅助提示 |

## 项目结构

```text
box_test_recorder/
├── app.py                     # 单机版 HTTP 服务、核心 API 与工作流编排
├── server.py                  # Ubuntu 局域网多用户 HTTPS 共享服务入口
├── model.py                   # SQLite 台账存储、阶段管理、异常识别与抓放推断
├── connections.py             # 连接配置持久化与 Windows DPAPI 密码保护
├── robot_data.py              # SSH/SFTP 只读同步、路径自动探测与原始数据下载
├── palletflow.py              # PalletFlow 感知目录索引与排查图片关联
├── palletflow_feed.py         # PalletFlow 作业库与站点日志解析聚合
├── shared_jobs.py             # 共享模式异步打包与下载任务管理
├── shared_robot.py            # 共享模式机器人白名单、公钥核验与绑定控制
├── reports.py                 # Excel / CSV / PDF 统计报表生成
├── delivery.py                # 测试资料包（单日／多日 ZIP）导出与交接导入
├── replay_archive.py          # 本地回放数据源适配
├── simulate_robot.py          # 零依赖合成机器人数据生成器
├── static/                    # 前端静态资源（原生 HTML / CSS / JS，严格 CSP）
├── deploy/Caddyfile.example   # 共享模式同机 HTTPS 反向代理参考配置
├── docs/deployment.md         # 详细环境排错、Linux 字体与局域网共享部署指南
├── DESIGN.md                  # 界面 Design Tokens 与视觉规范
├── Start.cmd / Start.ps1      # Windows 环境配置与一键启动脚本
├── start.sh / start-server.sh # Ubuntu 单机与共享服务启动脚本
├── environment.yml            # Conda (conda-forge) 依赖定义
├── requirements.txt           # pip 依赖清单
└── verify*.py                 # 自动化回归、PalletFlow、共享服务与 UI 契约测试
```

## 自动化验证

在已配置好的运行环境中可执行全套单元测试与 UI 契约检查：

```bash
# 核心台账、阶段、导出与交接回归
python -B verify.py -v

# PalletFlow 解析、异常自动捕获与 UI 契约（Design Tokens / 严格 CSP / DOM ID）
python -B -m unittest verify_palletflow verify_ui -v

# Ubuntu 局域网共享服务（需先安装 starlette / uvicorn，见 docs/deployment.md）
python -B verify_shared.py -v
python -B verify_shared_robot.py -v
```

## 延伸文档

- [部署与运维指南（docs/deployment.md）](docs/deployment.md)：Windows 手动 Conda 排错、Linux 中文字体配置、Ubuntu 局域网 HTTPS 多人共享部署（回放模式与机器人 SSH/SFTP 模式）及历史回放命令。
- [界面设计规范（DESIGN.md）](DESIGN.md)：工业浅灰仪表台色彩 Token、排版层级与 UI 约束说明。
