# 机器人搬箱测试台

## 系统支持

三种部署共用同一仓库和业务代码。请选择对应入口，不要让不同模式同时打开同一个数据目录：

| 部署 | 启动入口 | 机器人原始文件 |
|---|---|---|
| Windows 64 位单机 | `Start.cmd`（下方 Windows 章节） | 直接写入本机选定目录 |
| Ubuntu 单机 | `./start.sh`（下方 Ubuntu 单机章节） | 直接写入本机选定目录 |
| Ubuntu 服务器局域网试点 | `./start-server.sh serve`（下方 Ubuntu 共享章节） | 服务器准备 ZIP，浏览器保存到测试员电脑 |

Ubuntu 24.04 x86_64 已通过合成数据核心流程验收。Windows 已验证独立启动、原始文件落盘、中文 PDF 和历史台账副本。共享服务已用合成数据和模拟 SFTP 验证，物理双机和公司真机仍待验收。

## Windows 单机启动

### Windows 首次配置

1. 安装新版 64 位 **Miniforge**（部署验证使用 Conda 26.9.4）。解压或克隆工具源码，保留 `Start.cmd`、`Start.ps1` 和 `environment.yml`。
2. 从开始菜单打开 **Miniforge Prompt**，进入工具所在目录。例如 `cd /d "D:\工具\box_test_recorder"`。
3. 执行 `Start.cmd -Setup`。这一步从 **conda-forge** 安装 Python 及依赖，需要电脑能访问该软件源。看到「环境配置完成」后可关闭终端。换电脑或环境配置更新后，可在目标电脑重新执行此命令。

### 自动配置失败时，手动安装与启动（Windows）

从开始菜单打开 **Miniforge Prompt**，进入实际解压的工具目录。请把示例路径换成自己的路径，确认该目录中有 `environment.yml` 和 `app.py`。

```cmd
cd /d "D:\工具\box_test_recorder"
conda --version
set "BOX_RECORDER_ENV=%LOCALAPPDATA%\FiveAges\BoxTestRecorderRuntime\box-test-recorder"
```

1. 首次手动配置时创建环境，按提示确认安装。Python 和依赖版本由 `environment.yml` 统一指定，软件源仅用 `conda-forge`。

   ```cmd
   conda create --prefix "%BOX_RECORDER_ENV%" --override-channels -c conda-forge --file environment.yml
   ```

   如果自动配置已创建该环境（`%BOX_RECORDER_ENV%\conda-meta\history` 存在），改用下面的命令补齐依赖，无需删除环境。

   ```cmd
   conda install --prefix "%BOX_RECORDER_ENV%" --override-channels -c conda-forge --file environment.yml
   ```

   若仍提示无法访问 `conda-forge`，先恢复对该软件源的访问再重试。若旧版 Conda 无法读取 `environment.yml`，请使用与「Windows 首次配置」一致的新版 Miniforge。

2. 检查包来源，下面的命令应无输出。发现匹配项时，先停用该环境并处理来源异常的包。然后检查 Python 版本与依赖，预期显示 `Python 3.14.x` 和 `Dependencies OK`。

   ```cmd
   findstr /M /I /L /C:"repo.anaconda.com" "%BOX_RECORDER_ENV%\conda-meta\*.json"
   conda run --prefix "%BOX_RECORDER_ENV%" python --version
   conda run --prefix "%BOX_RECORDER_ENV%" python -c "import paramiko, PIL, openpyxl, reportlab; print('Dependencies OK')"
   ```

3. 在同一个终端启动测试台。若浏览器未自动打开，在这台电脑访问 `http://127.0.0.1:8765/`。运行期间保持终端开启，按 `Ctrl+C` 停止。如果该地址已打开测试台，直接使用现有页面即可。

   ```cmd
   conda run --no-capture-output --prefix "%BOX_RECORDER_ENV%" python -B app.py
   ```

下次手动启动时，重新打开 **Miniforge Prompt**，执行上面进入目录和设置 `BOX_RECORDER_ENV` 的命令，再执行第 3 步即可。想恢复双击启动，可在手动安装成功后再执行 `Start.cmd -Setup`，让它登记本机的 Miniforge 路径。

### 日常使用

双击 **Start.cmd**。工具在本机打开 `http://127.0.0.1:8765/`，关闭运行服务的窗口可停止服务。环境保存在 `%LOCALAPPDATA%\FiveAges\BoxTestRecorderRuntime`，同一 Windows 用户的源码副本共用该环境。局域网访问机器人时需要接入机器人所在网络。

测试记录保存在 `%LOCALAPPDATA%\FiveAges\BoxTestRecorder`，包括 `records.sqlite3` 和 `evidence/`。停止服务后可复制整个数据目录留作备份。

同一台测试电脑使用一个工具实例记录。通过「连接设置」填写机器人 IP／主机名、SSH 端口、账号和执行记录父目录，父目录下须有日期子目录及兼容的执行记录和 `task.json`。切换连接后使用独立本地记录库。初始连接参数沿用纪灵机器人，密码需自行输入。勾选「记住密码」会使用 Windows DPAPI 绑定当前系统用户保存。也可使用 SSH 密钥或每次输入密码。首次连接需在本机 SSH `known_hosts` 中登记并核对机器人主机密钥。

## 连接 243 的 PalletFlow 数据

Windows／Ubuntu 单机版在「连接设置 → 新建连接」选择 **PalletFlow 作业与感知记录（243、67）**，填写机器人 IP、SSH 账号、端口和 PalletFlow 数据根目录，例如 `/ssd/upper-manager/data/vision_io/palletflow/`。220 的现有连接继续选择「旧版执行记录（220）」，原台账可继续使用。Ubuntu 服务器共享版也支持这两种数据格式，配置方法见「Ubuntu 服务器局域网启动（机器人 SSH/SFTP 模式）」。

PalletFlow 通过 SSH 使用机器人端的 Python 3 只读查询 `data/jobs.executions.sqlite3`，该数据库与 `vision_io` 位于同一 `data` 目录。连接需能执行这项查询并使用 SFTP 读取证据。作业按北京时间显示。测试台同时读取 `data/logs/station/grasp_*.log`，用于补充作业库中缺少的记录。用日志记录 ID、作业 ID 和任务 ID 精确匹配两种来源，重复刷新保留同一条台账。同一任务的不同执行可分别记录。抓取及放置状态来自实际执行步骤，只有中间步骤时显示「部分执行」，缺少结果则如实显示。现场结果仍需测试员确认。

「全天原始数据」下载所选日期的 `perc-grasp` 和 `perc-place`。按任务、时段或现场结果下载时，只复制执行结果中能明确关联的原始目录，并在清单标出未关联记录。「读取机器人照片」只在该作业明确关联的目录中取图。抓取和放置分别优先读取感知目录 `raw` 下的头摄原图。如该动作没有可读的头摄原图，则从相应选框目录读取 `head-0.jpg`。没有可靠链接的感知目录仍可通过全天下载查看。只有感知数据的日期可能没有作业记录。 在「现场记录」下展开「查看当天感知目录」，可查看当天的抓取、放置数量和具体相对路径，并跳转到同一天的原始数据下载。

## 现场记录

1. 选日期并点击「手动刷新」。设置连接后默认自动每秒检查一轮，可取消勾选。顶栏右上角实时展示连接状态（未连接时高亮琥珀提示、同步异常时高亮红色提示，并在页面上方给出快捷连接／重试警示条；已同步后切换为克制的绿色状态并自动收起警示条）。表上方分别显示最近同步时刻和最新机器人目录时间，并支持「舒适／紧凑视图」切换与快捷结果分段、可折叠高级筛选。同步与图片及原始数据下载分开运行，网络超时会自动重试。正在运行的状态以机器人写入的 `task.json` 或 PalletFlow 作业库为准。确认界面显示机器人分阶段状态、源目录、JSON 开始时间、错误码和提示。主表及导出的测试时间优先使用机器人执行目录的时间。当机器人报告抓取／放置失败或中断，或任一中间步骤（如 `place_adjust_waist`、`transit_to_place`）及所属作业报错失败时，工具会将未人工编辑的记录预填为「执行异常」，并复制日志到异常说明；能明确判断抓取失败、步骤超时（含 `exceeded its deadline`）、底盘任务执行失败或手动停止时会预选对应异常类型，日志信息不明确时不猜异常类型。预填内容可修改，保存后的人工结果不会被后续同步覆盖。仍在写入的 JSON 可稍后刷新。
2. 每次放完点击该行确认，历史记录也可点击整行在右侧抽屉中打开编辑。拆垛方式和码垛方式可在编辑抽屉上方直接调整。截图后在编辑窗口按 Ctrl+V 可添加现场照片，支持多张和保存前移除，也可选择本地图片。机器人记录可使用「读取箱体照」查看抓取箱体并辅助判断箱色；「选择排查图片」对所有记录显示，采用宽屏三栏工作台（左侧类别筛选、中间缩略图、右侧实时大图预览），支持键盘 `←`／`→` 切换、`Space` 勾选、`Enter` 加入，按抓取、放置、复核和腕部感知类别手动勾选当前任务图片并复制到本地测试记录，原始机器人目录保持只读。归档目录的时间不必和作业开始时间完全一致：测试台优先采用日志明确关联的目录，也会按归档元数据中的执行标识补齐同一次执行；仅时间和格位接近的图片需勾选「含同时间段待核对（仅预览）」才会显示，只可预览，不能加入记录。选现场结果与箱色，按需填写放偏方向、异常情况、照片。例机器人日志显示「码垛完成」，现场发现放偏时可以记录为「放置未到位」。后撤报错时可记录为「执行异常」。
3. 断网时「手工新增」，正常保存时间、格位和照片。连接恢复后，编辑手工记录，核对同取放位置的候选时间，再点击「确认关联」。确认关联保留手工记录的序号和已填写信息。机器人草稿如已有人工填写，先现场核对。

- 编辑记录时，拆垛与码垛可分别选择「自动推荐」或手动指定。243 有明确动作日志时，编辑窗口会直接填入尚未填写的方式，点击保存后写入台账。已保存或本次手动选择的方式保留。只有取放格位时，243 同步记录也可按阶段的托盘行列给出建议，默认每层 3 行 × 3 列，假设拆垛从满排开始、码垛从第 1 列开始。同一作业再次从已执行过的较早任务起跑时，按新一轮计算；顺序推断的邻箱位置待现场核对。如采用其他摆法，可在新建测试阶段时勾选「根据本阶段初始箱位推断抓放方式」，确认两个托盘的实际起始箱位。推断使用同排同层的左右邻格和前序已确认记录。重摆托盘时请新建阶段。无法判断时可手选或留空。筛选、统计和导出使用保存值。
4. 参数、版本或拆码方式变化时可新建阶段。在主页面可选择全部阶段、单个阶段或按生效顺序选择首尾阶段组成的区间；顶部统计和测试明细共用该范围，结果、箱色等其他筛选只缩小明细范围。区间包含首尾阶段，起始阶段晚于结束阶段时会提示调整。在「阶段说明」中可编辑任意阶段（含默认阶段）的名称、拆码方式、条件和托盘布局；修改名称会更新关联记录显示的阶段名，默认阶段生效时间固定为 `00:00:00` 且不可删除，修改自建阶段的生效时间不会自动改变已有记录的阶段归属。删除未关联记录的自建阶段会直接移除；删除有关联记录的自建阶段时，需选择一个阶段接收这些记录，测试记录和照片会保留。在异常、失败记录中可选填「下层箱色」，指放置目标正下方的箱子颜色。导出显示人工填写的颜色或「未记录」，首层未填写时显示「不适用」。
5. 「读取机器人照片」按 `task.json` 中的头摄引用各尝试读取两张抓取帧和放置帧。两张抓取帧的中心颜色明显一致时可提示疑似黄色或蓝色。放置帧仅提供黄色参考。把握不足时提示人工确认，箱色下拉框始终由测试员确认。任务序号对应当时的机器人队列，取放格位独立记录。手工补录时序号可留空，格位按实际填写。统计默认按取箱 → 放箱分组。

下层箱色按同日、同阶段、相同放箱行列及低一层的历史记录推算。仅采用已确认到位且颜色已知的最近记录。遇到较新的不确定结果或疑似重新堆垛时，允许人工填写。已有人工填写值优先，首层显示不适用。

偏移方向描述箱子相对目标位置的偏差。以机器人放下箱子时的朝向为准，机器人面向的一侧为前，左、右按机器人自身视角判断。

## 下载与复盘

- 在「下载与导出 → 下载机器人原始文件」读取 SSH 配置目录下的日期和执行记录。选择机器人日期，或指定日期再读取。PalletFlow 连接会出现「数据类型」筛选：默认「全部类型」保持全天全量行为；切换到「自选类型」后，可选抓取感知（`perc-grasp`）、抓取选框（`grasp-selection`）、持箱复核（`hold-verification`）、放置感知（`perc-place`）、放置选框（`place-selection`）、放箱复核（`place-verification`）、手腕快拍（`wrist_capture`）和手腕微调（`wrist_ibvs`），并可全选或清空。类型筛选与全天、时间、现场结果和手动勾选范围组合使用。全天自选类型会包括未关联作业的该类目录；按作业/时间/现场结果筛选时，只下载作业明确关联的所选类型。清单会分别标注「未关联感知目录」和「无所选类型」，并提示所选类别当天无数据。类型组合会隔离下载缓存和续传任务，ZIP 文件名会显示自选类型。非 PalletFlow 格式不显示类型筛选。起止时间精确至分钟并包含结束分钟；全部类型且全天留空时，递归复制日期内所有支持目录，保留任务目录和空目录。
- 「放置未到位」和「执行异常」分别按同名现场结果筛选。未关联源目录的记录可随清单和现场照片保存。下载外层目录和 ZIP 文件名包含日期与类别，如 `execution_records_2026-11-22_执行异常_批次标识`，内部原始执行目录保持原名。「手动勾选」可以选择远程实际存在的任务目录，尚未同步到台账的目录也能下载。
- 点击「选择文件夹」打开系统选择窗口（桌面环境不可用时显示网页目录列表），也可输入绝对保存路径。下载或读图任务按顺序执行。下载期间可继续添加任务，刷新网页可恢复当前服务的任务列表。每个任务可暂停、继续或取消；暂停和取消保留本地文件。等待远端响应时，操作将在当前读取返回后生效。
- 在「保存目录」填写本机绝对路径，可从资源管理器复制。失败时点「重试补传」继续原批次，保留已完成文件。下载完成后点击「打开下载目录」，可直接查看本次下载的批次文件夹。跨进程恢复时，用相同日期、原始下载范围、记录筛选及保存目录重新开始，会读取已有的下载状态。下载状态和部分文件保存在输出目录的 `.下载状态/`，应保留到下载验收完成。
- **Excel** 含测试明细、统计汇总、异常明细。**CSV** 为 UTF-8 测试明细，格位使用外观相同的不换行连字符，以免 Excel 直接打开时自动解析成日期。需要 ASCII `-` 的程序可从 Excel 读取，或先将 CSV 中的 U+2011 转换成 `-`。**PDF** 含统计口径、阶段条件、分组、异常和照片。**测试资料包 ZIP** 单日导出保持当前结构；多日导出会生成 `汇总/` 和按 `YYYY-MM-DD/` 分开的每日目录。汇总目录包含日期范围合并后的 Excel、CSV、PDF（及照片清单），每日目录包含当天独立的 Excel、CSV、PDF、现场照片和照片清单；根目录继续保留 `交接数据.json`，可一次导入全部日期。测试资料包固定包含前三种文件、所选记录的现场照片及标记随报告导出的机器人照片、图片清单和可导入数据。在「导出测试资料」选一次日期范围和记录范围，使用单文件、测试资料包快捷项，或自选内容。机器人照片读取后默认仅供查看。勾选「随报告导出」并保存记录即可附带，现场照片默认附带。如需全部已保存照片，可在自定义模式选取。飞书发布由同事自行完成。
- 使用「测试资料包 ZIP」无需额外勾选。下载文件名保留测试日期或日期范围，并附北京时间的导出时间，便于区分同一天多次导出的资料。单文件或自定义模式下，需要同事在工具内加载时勾选「附带可导入数据」；需要导入照片时使用「自定义」并同时勾选「照片文件」。接收方点击「导入交接包」，校验后预览日期、新增、重复和冲突，再确认。导入台账按来源独立查看和出报告，重复记录不新增，冲突不会覆盖已有记录。交接不包含 SSH 凭据、连接设置或完整机器人原始目录；单包限 64 MiB，超限请减少照片或分日期导出。
- **放置到位率**按现场结果计算：放置到位 ÷（放置到位＋放置未到位）。执行异常和待确认不计入分母；箱子已放下但位置不符合要求时选放置未到位，抓取失败归执行异常。旧记录中标为未放置或抓取失败的放置失败，在查看、统计和导出时按执行异常处理。连续复测按次数记录。

## 历史回放与检查

在本工具目录运行以下命令可启动独立回放，回放路径下应包含 `YYYY-MM-DD` 子目录。用其他端口和新的数据库目录，避免把演练记录混入现场数据。

```powershell
.\Start.ps1 -Port 18765 -ReplayRoot '<本地 execution_records 父目录>' -DataDir '<独立回放数据目录>'
conda run --prefix "$env:LOCALAPPDATA\FiveAges\BoxTestRecorderRuntime\box-test-recorder" python -B .\verify.py -v
conda run --prefix "$env:LOCALAPPDATA\FiveAges\BoxTestRecorderRuntime\box-test-recorder" python -B -m unittest verify_palletflow verify_ui -v
```

回放仅从指定目录读取源文件。它支持与实际 SFTP 相同的扫描、下载与导出流程。自动化验证另覆盖下载中断补传、源文件版本变化、现场结果与机器人状态冲突、手工附件、下层箱色复盘字段保留、PalletFlow 中间步骤异常自动捕获、四种导出格式，以及界面 Design Tokens（`DESIGN.md`）、严格 CSP 与 DOM 契约校验（`verify_ui.py`）。

## 合成数据演练

`simulate_robot.py` 只需 Python 3.9+ 标准库。它生成独立的日期目录、`task.json` 和标有 `SIMULATION` 的头摄示意图。默认生成 12 次记录，逐步更新抓取和放置状态，包含抓取失败样例。放得是否到位由测试员在工具里确认。

在工具目录下的 PowerShell 运行以下命令。若当前 PowerShell 找不到 `conda`，可先打开 Miniforge Prompt，再运行 `powershell -NoProfile`。

```powershell
$demo = Join-Path $env:LOCALAPPDATA 'FiveAges/BoxTestRecorderSimulation'
conda run --prefix "$env:LOCALAPPDATA\FiveAges\BoxTestRecorderRuntime\box-test-recorder" python .\simulate_robot.py (Join-Path $demo 'execution_records') --count 12
.\Start.ps1 -Port 8766 -ReplayRoot (Join-Path $demo 'execution_records') -DataDir (Join-Path $demo 'app-data')
```

云端 `python3 simulate_robot.py "$HOME/box-recorder-simulation/execution_records" --count 12` 可生成同样的纯合成目录。工具需要直连实例的 SSH 主机、端口、用户和已核对的主机密钥，且实例同时支持非交互式 SSH 命令及 SFTP。执行目录填写实例上打印出的绝对路径，可在实例终端运行 `realpath ~/box-recorder-simulation/execution_records` 查看。使用独立目录可把演练与现场记录隔离。

在机器人连接窗口的「已保存的连接」可以切换历史主机、端口、账号和目录。勾选「记住密码」后，本机 Windows 用户可留空密码继续使用该配置。断开并清除当前密码会保留该连接的地址信息。

## Ubuntu 单机启动

在源码根目录使用 Linux Miniforge（独立安装，不复用 Windows 环境）。环境只来自 conda-forge；`grep` 应无输出且退出码为 1，发现匹配则停止使用该环境并处理相关包。

```bash
conda create -n box-test-recorder --override-channels -c conda-forge --file environment.yml
conda activate box-test-recorder
grep -rl 'repo\.anaconda\.com' "$CONDA_PREFIX/conda-meta/"
python --version
python -c 'import paramiko, PIL, openpyxl, reportlab; print("Dependencies OK")'
```

PDF 的 Ubuntu 默认字体为 Ubuntu 软件包 **fonts-wqy-zenhei** 的文泉驿正黑 TrueType 集合（GPL-2，带字体嵌入例外，及 M+ FONTS License；详见包的 `/usr/share/doc/fonts-wqy-zenhei/copyright`）。仓库不分发字体文件。可执行 `sudo apt install fonts-wqy-zenhei`，或从 Ubuntu 软件包解出 `wqy-zenhei.ttc` 供当前用户使用，放在 `~/.local/share/fonts/box-test-recorder/` 并一起保留包版权说明。有其他可合法嵌入、含中文和拉丁字形的 `.ttf`/TrueType `.ttc` 时，可设 `BOX_RECORDER_PDF_FONT=/绝对路径/字体.ttf`，集合可加 `BOX_RECORDER_PDF_FONT_INDEX=0`（按需改字面索引）。Windows 默认仍依次尝试微软雅黑、宋体、黑体。

```bash
./start.sh                     # 默认打开 http://127.0.0.1:8765/
# 增加 --no-browser 可禁止自动打开。按 Ctrl+C 停止。
```

Ubuntu 默认数据目录是 `$XDG_DATA_HOME/box-test-recorder`（未设置时 `~/.local/share/box-test-recorder`）。如过去已用 `~/FiveAges/BoxTestRecorder`，优先继续使用旧目录。`--data-dir` 可覆盖。停服务后备份完整数据目录（SQLite、证据照片、已导入台账等），保留原备份，不要同时用多个进程打开同一台账。桌面环境可弹出目录选择窗口并用 `xdg-open` 打开下载批次；无桌面时使用网页目录选择或手动输入绝对路径。Ubuntu 不持久保存 SSH 密码，可在连接设置用 SSH 密钥（密码留空）或输入临时密码；沿用已核对的 SSH 主机密钥。

本机合成验收（使用新目录、没有真实数据）：

```bash
LAB=$(mktemp -d "$HOME/box-recorder-local.XXXXXX")
DAY=$(TZ=Asia/Shanghai date +%F)
python -B simulate_robot.py "$LAB/execution_records" --day "$DAY" --count 12 --step-seconds 0
./start.sh --no-browser --port 18765 --replay-root "$LAB/execution_records" --data-dir "$LAB/local-data"
```

在 `http://127.0.0.1:18765/` 选择 `$DAY`，刷新合成记录。用「下载与导出」在 `$LAB` 下选择或创建下载目录；单机不会由浏览器写原始文件。`python -B verify.py -v` 检查核心回归；只有带历史源资料的环境才会运行其中的历史记录测试。

## Ubuntu 服务器局域网启动（合成回放试点）

先完成上一节的 Ubuntu 环境和字体安装（服务器不需要桌面），再用 conda-forge 增装共享入口的固定版本：

```bash
conda activate box-test-recorder
conda install --override-channels -c conda-forge 'starlette=1.9.0' 'uvicorn=0.55.0'
grep -rl 'repo\.anaconda\.com' "$CONDA_PREFIX/conda-meta/"
python -B verify_shared.py -v
```

以专用、非 root 的系统用户运行 **一个进程**；`--data-dir` 应位于服务器本地磁盘且权限为 `0700`。不要直接指向 Windows/Ubuntu 单机台账或网络共享。若要在共享模式验证旧库，停源服务后拷贝到独立目录并备份，首次启动时显式用 `--adopt-existing-copy`。本节使用管理员指定的合成回放，网页不显示机器人连接设置；真机模式见下一节。`--day` 可重复指定集中同步日期，省略时随服务器日期同步当天。账号、允许访问的 IP 和服务器数据目录由部署人员配置。

```bash
umask 077
LAB=$(mktemp -d "$HOME/box-recorder-lan.XXXXXX")
DAY=$(TZ=Asia/Shanghai date +%F)
python -B simulate_robot.py "$LAB/execution_records" --day "$DAY" --count 12 --step-seconds 0
./start-server.sh set-password --accounts "$LAB/accounts.json" pilot-a
./start-server.sh set-password --accounts "$LAB/accounts.json" pilot-b
```

输入不同试点密码（至少 12 个字符）；账号文件仅保存 scrypt 哈希，必须是服务用户的私有文件，改密码后重启服务。家庭直连要准备包含匹配 IP 或主机名 SAN 的 TLS 证书和私钥，由客户端按需信任本次试点根 CA；**不要忽略证书警告**。示例（替换为实际内网 IPv4 与路径）：

```bash
HOST='<Ubuntu 私网 IPv4>'
ORIGIN="https://$HOST:18443"
printf '%s\n' "$HOST" '<获准测试电脑私网 IPv4>' > "$LAB/allowed-clients.txt"
./start-server.sh serve --host "$HOST" --port 18443 --origin "$ORIGIN" \
  --client-file "$LAB/allowed-clients.txt" --data-dir "$LAB/lan-data" \
  --replay-root "$LAB/execution_records" --day "$DAY" --accounts "$LAB/accounts.json" \
  --tls-cert '/证书目录/站点.crt' --tls-key '/证书目录/站点.key'
```

按上面设置的 `ORIGIN` 打开页面。默认不开放局域网：监听私网 IPv4 时必须明确配置允许的客户端。`--client-file` 改动即时生效，也可用可重复的 `--allow-client` 指定固定地址；若明确希望同网段都可打开登录页，可用 `--allow-subnet 192.168.50.0/24`（替换为实际私网段）。网段放行不免登录。不做路由器端口转发；检查防火墙及访客 Wi‑Fi 隔离。优先使用公司批准的同机 HTTPS 反代（样例 `deploy/Caddyfile.example`）；后端仅接 `127.0.0.1`，配 `--trusted-proxy 127.0.0.1`，不再传 TLS 文件。家庭实证走直连 TLS，Caddy、公司域名和公司网络均尚未验收。

登录后所有测试员看到同一台账与台账附件；同条记录的过期修订会返回 `409` 并保留窗口草稿，核对后再重载。原始 ZIP 任务只允许提交账号查看、控制和下载。进入「下载与导出 → 机器人原始文件」，选择范围及（PalletFlow 可选的）数据类型并点击「打包…」；类型组合会随任务持久化，刷新或服务重启后续传仍使用原筛选。按钮下方会显示任务进度和结果。打包完成后点「下载 ZIP」，由浏览器保存到客户端（直接保存或询问位置取决于浏览器设置）。刷新可找回任务，重启后先重新登录；完成包仍可取，暂停或因重启中断的任务可继续。单任务默认源文件和现场附件至多 1 GiB、合计保留 25 个任务、到期 7 天；服务器还要留有缓存/打包空间。到期清理只作用于该服务生成的原始包和其缓存，不清理台账与照片。普通报表与资料包也由浏览器保存。

前台运行按 `Ctrl+C` 停；本机试点也可用 `systemd-run --user` 包装，`systemctl --user stop <unit>` 停止。正式部署需专用 service 用户、数据目录持久化与防火墙前置审核。停共享服务后备份整个 `--data-dir`，台账、照片、已导入台账和 `raw-jobs/` 一起保存；必要时可放弃临时原始缓存，恢复时不能只拷贝任务元数据。账号文件及私钥单独按部署安全要求维护，不放入源码或普通交接包；须恢复演练后再上线。内网试点请从第二台获准访问的电脑验证登录、多人编辑冲突、照片上传和原始 ZIP 下载。

## Ubuntu 服务器局域网启动（机器人 SSH/SFTP 模式）

此模式与上节的 `--replay-root` **互斥**。使用独立的真机数据目录和账号文件。单账号部署可直接使用该账号配置机器人。多账号部署通过 `--robot-operator <网页登录账号>` 指定操作员，可重复指定。其他登录用户可以填写记录、查看照片和提交自己的下载。全组共用当前选中的机器人。Windows 和 Ubuntu 单机入口没有改变。真机部署请用公司批准的 HTTPS 证书、受限机器人账号及服务器服务用户，不要沿用家庭试点账号、证书或测试数据。启动之前可在隔离目录运行 `python -B verify_shared_robot.py -v`，它在回环地址模拟 SSH 和 SFTP，使用测试夹具。

```bash
umask 077
CONF="$HOME/box-recorder-robot"
mkdir -p "$CONF"
./start-server.sh set-password --accounts "$CONF/accounts.json" operator
# 新文件可以为空；空名单时页面可启动，但不能连接任何机器人。
touch "$CONF/robot-targets.txt" "$CONF/robot-known-hosts"
HOST='<服务器私网 IPv4>'
CLIENT='<获准访问 HTTPS 的客户端 IPv4>'
./start-server.sh serve --host "$HOST" --port 18444 --origin "https://$HOST:18444" \
  --allow-client "$CLIENT" --data-dir "$CONF/data" --accounts "$CONF/accounts.json" \
  --robot-targets "$CONF/robot-targets.txt" --robot-known-hosts "$CONF/robot-known-hosts" \
  --tls-cert '<批准的站点证书路径>' --tls-key '<批准的站点私钥路径>'
```

1. 服务器维护人员在 `robot-targets.txt` 每行填一个**已批准的私网 IPv4:端口**（如 `192.168.10.25:22`），并在 `robot-known-hosts` 登记经独立渠道核对过的主机公钥。默认端口用 `IP`，非默认端口用 `[IP]:端口` 的 OpenSSH 主机记录格式。更新两文件后，新连接会重新核验；若需立即撤销已建立的连接，停止或重启服务。不要自动信任首次看到的主机密钥。没有正确的密钥时保留原连接，不会切换。
2. 220 可用仅允许只读 SFTP 的账号。243 需要机器人侧允许执行固定的 Python 3 只读查询，并授权 SFTP 读取照片与原始数据。启动时可另加 `--robot-key-file '<服务用户可读的专用私钥>'`。私钥必须属于服务用户，权限 `0600`（或更严）。如果改用密码，在网页通过 HTTPS 手工输入，只在该进程内存保存，进程重启后需重新输入；密码不写入档案、不会回显。PalletFlow 查询命令由测试台固定，复用机器人白名单和主机公钥校验。配置或切换入口仅对操作员开放。
3. 登录后点右上角「SSH 连接设置」，填机器人私网 IP、端口、SSH 用户、执行记录父目录，220 选择「旧版执行记录（220）」。243 选择「PalletFlow 作业与感知记录（243、67）」，目录填 `/ssd/upper-manager/data/vision_io/palletflow/`。先「测试连接」，再「保存并切换」。243 的测试同时验证作业与站点日志读取和两个感知目录的读取。后者会再次验证。已有连接改地址会保留原台账，适用于**同一台**机器人换 IP；不同机器人选「新建连接」，后台使用独立台账目录。切换前等待正在打包或读图的任务完成。原 ZIP 链接不会转向新机器；切回原档案可在列表重新找到旧任务。历史任务仍按原保留策略清理。
4. 正式接入前验证公司端的网络、主机密钥、公钥认证、目录读取、真实同步、报表和 ZIP、备份恢复。部署工具只开放受信任客户端到 HTTPS，不要做公网转发。
