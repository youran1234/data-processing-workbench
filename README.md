# 振弦工作台

实时监测 / 文件解析 / 多文件对比 / 数据库 / AI 分析 / 事件日志的多合一采集工具（Windows，Python + tkinter）。

适合 E22 系列传感器与采集板：支持 01~0C 全部设备类型、155 字节块与 64 字节包解析、按完整板号区分同尾号不同类型的板。

## 功能

- **实时监测**：串口采集、自动识别设备类型/完整板号、双轴曲线、CSV 与 SQLite 入库；接收设备与发送目标分开（v1.31）
- **文件解析 / 多文件对比**：解析 155 字节块与 64 字节包，导出 Excel / 交互 HTML / 分析图
- **数据库**：按完整板号区分同尾号不同类型的板，支持筛选、分页、导出、合并、数据包导入导出
- **AI 分析**：可配置任意 OpenAI 兼容接口，也可生成提示词手动复制；API Key 只保存在本机
- **事件日志**：DEBUG/INFO/WARNING/ERROR/CRITICAL 分级记录，可导出事件包
- **升级**：右上角「⬆ 升级」，支持本地安装包或 GitHub Release；只替换程序文件，数据库/数据/日志/配置原地保留
- **功能测试（v1.34）**：主页「功能测试…」一键跑安全指令自检（唤醒/版本/时钟/采集/最近三组/当前地址/对时），结果归档 `输出\功能测试_*.txt` 并写事件日志
- **主页快捷按钮可配置（v1.34）**：「⚙ 设置」里增删/排序按钮，参数留空 = 协议默认；存 `配置\主页快捷按钮.json`
- **定时采集记住上次（v1.34）**：0x31 发送成功后设置存 `配置\定时采集.json`，同传感器+板号下次自动套用
- **看板 X 轴固定显示窗口（v1.35）**：任务管理器式固定滑动窗口，右端对齐最新数据；工具条新增「最小显示 / 最大显示」（分钟），X 轴跨度 = clamp(窗口选择或自然跨度, 最小, 最大)，左侧允许留白；存 `配置\显示参数.json`（默认 5 / 180 分钟）

## 下载安装

到本仓库的 **Releases** 下载最新安装程序，例如：

```text
振弦工作台_安装程序_v1.31.exe
```

安装后默认位于 `D:\振弦工作台`。安装程序覆盖安装只替换 `振弦工作台.exe` 与 `_internal/`，不会覆盖：

```text
数据库\振弦库.db
数据\
事件日志\
输出\
配置\
ai_config.json
upgrade_config.json
```

## 从源码运行

需要 Python 3.10+（Windows）。

```powershell
pip install -r requirements.txt
python 振弦工作台.py
```

命令行分析示例：

```powershell
python 振弦应变解析.py 振弦应变数据.txt
python 多设备整合.py 文件1.txt 文件2.txt
python 生成交互图表.py 振弦应变数据.txt
```

## 打包发行

程序使用 onedir 目录版（启动快，不生成 `_MEI*` 临时目录）：

```powershell
pyinstaller --noconfirm --clean --windowed --name "振弦工作台" ^
  --distpath dist_app132 --workpath build_ws132 --specpath build_ws132 ^
  --hidden-import e22_proto --collect-submodules serial --collect-submodules openpyxl ^
  振弦工作台.py
```

安装器使用 `_payload.zip`（仅含 `振弦工作台.exe` 与 `_internal/`）：

```powershell
Compress-Archive -Path "dist_app132\振弦工作台\振弦工作台.exe","dist_app132\振弦工作台\_internal" ^
  -DestinationPath _payload.zip -CompressionLevel Optimal -Force

pyinstaller --noconfirm --clean --onefile --noconsole --runtime-tmpdir . ^
  --add-data "<仓库绝对路径>\_payload.zip;." ^
  --name "振弦工作台_安装程序_v1.32" --distpath dist_setup132 ^
  安装器.py
```

## GitHub Release 升级

在 GitHub 仓库的 Release 中上传 `振弦工作台_安装程序_*.exe`（或只含程序文件的 `.zip`）。
工作台右上角「⚙ 设置 → 程序更新」只保留「本地文件更新」和「检测更新」两个按钮，
仓库地址已内置；点「检测更新」即可下载安装。

升级脚本只替换程序文件，不覆盖 `数据库/`、`数据/`、`事件日志/`、`输出/` 和配置文件。

## 数据与隐私

- 仓库不包含任何真实采集数据、数据库、API Key 或设备配置。
- 运行时数据默认写入安装目录的 `数据/`、`数据库/`、`事件日志/`、`输出/`，这些目录已加入 `.gitignore`。
- 如需导出整库换机，请使用数据库页的「导出数据包」功能。

## 版本记录

- **v1.39（2026-12-18）**：事件日志新增「导入旧日志…」——把以前的日志文件导入为可按日期回看的历史记录。支持旧版 `输出\收发_*.log`（每行 `时间 两个空格 类型 内容`，RX/TX/reply/info/warn/err 自动映射为对应事件）、旧版 `events_*.jsonl`（兼容 `t/cat/msg/info` 别名）以及导出的事件包 `*.zip`（读取包内 `events.jsonl`）；导入文件按日期合并写入 `事件日志\导入\events_YYYYMMDD.jsonl`，去重（忽略 seq/ctx）并重排 seq、按时间排序，`ctx` 记录 `imported:true` 与来源文件名（同一文件重复导入不会产生重复记录）；事件日志页「日期」下拉同时列出原生历史 `YYYY-MM-DD（历史）` 与导入日志 `YYYY-MM-DD（导入）`，并修复了历史文件重复 seq 导致列表刷新报错的问题。`eventlog.py` 新增 `EventLogger.import_log_files`（支持多选文件、zip 包、坏行跳过并报告），`LogTab.import_logs` 提供文件选择与导入汇总；`自测v139.py` 与 `_smoke_v139.py` 通过，真实旧日志样本（35 个 `收发_*.log`，12242 条记录）验证可全部导入。
- **v1.38（2026-12-18）**：事件日志可回看以往——「事件日志」页顶部新增日期下拉（默认“今天（实时）”，选历史日期加载对应 `事件日志\events_YYYYMMDD.jsonl`，日志文件本身不落盘）；数据库页新增「导出原始报文…」（把所选范围回复/样本按 0x36 帧格式反导成 155 字节原始报文）与「高级导出…」（范围=板号/板类型/时间/数值条件，内容=原始数据长表、处理数据宽表、统计摘要、原始报文、交互图表 HTML，8 通道勾选、xlsx/csv 格式、按板类型分目录归档）；数据库页新增「板类型」大方向筛选（按 0x01~0x0C 分开归档浏览），每页条数最高可调 1000 条。`振弦数据库.py` 新增 `type_list`/`boards(type_code)`/`query/count_samples/span/stats(type_code)`/`export_raw_frames`（`自测v138.py` 14 用例 + GUI 冒烟全过）。
- **v1.37（2026-12-18）**：功能测试开放自定义节奏并按板类型记忆——「功能测试…」窗口新增可输入的「检测超时（秒/步）」与「发送间隔（ms，两条指令之间）」及「广播模式」，点「开始测试」即自动保存；设置窗口新增「功能测试」分类页（按板类型 01~0C 分别配置，同类型所有板共用一份），配置存 `配置\功能测试.json`。定时采集设置也改为按板类型记忆（`配置\定时采集.json` 由“板号+类型”单份改为按类型分表，兼容旧单份格式：旧记录 sensor 匹配才套用）。`debug_kit.py` 新增 `load_ftest_map/save_ftest_map/load_ftest_cfg/save_ftest_cfg` 并把 `load_timer_cfg/save_timer_cfg` 改为按类型键控；`自测v137.py`（5 用例）与 GUI 冒烟全部通过。
- **v1.36（2026-12-17）**：设置窗口改版——左侧「AI 接口 / 主页快捷按钮 / 命令间隔 / 程序更新」四个分类按钮，页面可滚动、窗口可缩放（920×660，最小 780×560）；新增「命令间隔」页：按指令自定义“发完等多久再发下一条”（默认 150ms，初始预设 0x18=300、0x0A/0x0F=600、0x2C=350、0x31=400），保存到 `配置\命令间隔.json`。多条指令连发（主页发送框多帧、一键功能测试、定时采集对时→0x31）都改为按该间隔逐帧发送；快捷按钮页修好“修改选中”写回并支持上移/下移。`debug_kit.py` 新增 `load_cmd_intervals` / `save_cmd_intervals` / `cmd_interval_ms` / `split_command_frames`；`自测v136.py` 验证间隔与拆帧逻辑，GUI 冒烟测试通过。
- **v1.35（2026-12-17）**：看板 X 轴改为任务管理器式固定滑动窗口——右端始终对齐最新数据，跨度 = clamp(窗口下拉选择或数据自然跨度, 最小显示, 最大显示) 分钟，左侧允许留白（留白区不弹悬停提示框）；实时监测工具条新增「最小显示 / 最大显示」两个分钟 Spinbox（1~5760，默认 5 / 180），修改即时防抖重画并持久化到 `配置\显示参数.json`（`debug_kit.py` 新增 `load_display_cfg` / `save_display_cfg`）。逻辑自检 6 个钳制用例全部通过。
- **v1.34（2026-12-17）**：一键功能测试（`功能测试.py` 引擎 + `TestDialog`，含无头 `FakeDevice` 自测 `自测功能测试.py`）；主页快捷按钮配置化（`debug_kit.py` 读写 `配置\主页快捷按钮.json`，设置弹窗内编辑）；定时采集设置持久化（`配置\定时采集.json`，按 传感器类型+完整板号 匹配套用）。
  自测结果：quick 5/5、full 7/7、超时分支正确（`python 自测功能测试.py`，需 UTF-8 控制台）。
- **v1.33（2026-12-17）**：0x36 存储区回读解析与入库（155 字节镜像拼块、40 字节记录、0x45 填充置空）。
- **v1.31~v1.32**：接收设备与发送目标分开；设置合并、动态曲线参数、广播指令。
