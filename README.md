# 数据处理工作台

面向 E22 系列传感器 / 采集板的 Windows 桌面工具（Python + tkinter）：实时监测、数据分析、分类型数据库，以及阿里云物联网平台日志定时拉取。

> 原名「振弦工作台」，v1.47 起更名为「数据处理工作台」，仓库名为 `data-processing-workbench`。

## 目录结构

```text
data-processing-workbench/
├─ src/           程序源码、协议解析、数据库、阿里云采集与公共模块
├─ tests/         按功能命名的自测与 GUI 冒烟脚本
├─ packaging/     Windows 安装程序打包脚本
├─ docs/          使用说明
├─ requirements.txt
└─ README.md
```

## 主要功能

- **① 实时监测**：串口采集、自动识别设备类型/完整板号、双轴/温度曲线、CSV 与 SQLite 入库；操作按钮位于曲线图右侧可滚动「操作面板」，底部收发栏可拖动调整高度。
- **② 分析**：统一收拢「文件解析 / 文件对比 / AI 分析」三个子页；文件解析支持 155 字节块与 64 字节包，导出 Excel / 交互 HTML / 分析图。
- **③ 数据库**：
  - 按完整主板号首字节解析板类型，不依赖旧 `board_type`；
  - 01~0C 每类传感器独立样本表（`sample_01` ~ `sample_0C`），04/09 保留 CH1~4 频率与温度，06 仅激光距离，0C 为滚转/俯仰/航向三轴角度；
  - 同一时间戳多组读数按 `seq` 全量保留；
  - 项目左侧树使用 `+`/`-` 展开/收起，展开后按板类型分组，点击板类型查看该项目下对应主板与样本；项目支持新建、重命名、切换；
  - 支持筛选、分页、导出、合并、数据包导入导出；旧 `sample` 表打开数据库时自动迁移并保留数据。
- **④ 阿里云采集（v1.47 新增）**：
  - 通过专用 Chrome 登录会话复用阿里云物联网平台登录态，**不保存账号、密码或令牌**；
  - 从日志服务按「实例 ID + 产品 ProductKey + 设备名 + 时间范围」拉取 `设备到云消息`；
  - 先拉取全部设备在回溯时间窗口内的日志列表，再逐条拉取消息详情并保存完整 **原始 Hex / Base64 JSON 存档**；
  - 指定设备清单、每台设备独立拉取周期与回溯窗口、全局并发数/限速、可开关自动启动定时采集；
  - 原始报文按 `e22_proto` 解析，按主板类型写入独立的「阿里云采集」项目数据库（`sample_XX` 表），与手动串口采集数据分开管理；
  - 支持 `MessageId` 去重、失败留档、手动立即拉取、定时调度。
- **设置**：事件日志移至「⚙ 设置 → 事件日志」；AI 接口、主页快捷按钮、命令间隔、功能测试节奏、程序更新等均可配置。
- **升级**：右上角「升级」支持本地安装包或 GitHub Release，只替换程序文件，数据库/数据/日志/配置原地保留。

## 阿里云采集使用

1. 先安装 Google Chrome；进入「④ 阿里云采集」，填写实例 ID、区域、产品 ProductKey、Chrome 路径、专用配置目录。
2. 点「登录阿里云」，在打开的专用 Chrome 窗口中登录阿里云主账号或 RAM 用户（登录态只保存在该专用配置目录中，可在软件外清除）。
3. 登录成功后点「检测登录」，再点「保存配置」。
4. 「添加设备」填写设备名（如 `04000000000341`）、产品 ProductKey、启用状态、拉取周期（秒）、回溯窗口（分钟）等。
5. 点「立即拉取选中/全部」做一次测试；或点「启动定时采集」定期拉取；勾选「打开本页时自动启动定时采集」可在切到该页时自动开始。
6. 数据落入独立的「阿里云采集」项目：原始报文在 `阿里云采集/数据/阿里云原始/<MessageId>.json`，解析后的样本在 `阿里云采集/数据库/振弦库.db` 的对应类型表。

配置保存在程序目录 `配置/阿里云采集.json`。

## 下载安装

到本仓库 **Releases** 下载最新安装程序，例如：

```text
数据处理工作台_安装程序_v1.47.exe
```

安装后默认位于 `D:\数据处理工作台`。安装/覆盖只替换 `数据处理工作台.exe` 与 `_internal/`，不会覆盖：

```text
数据库\   数据\   事件日志\   输出\   配置\
ai_config.json   upgrade_config.json   阿里云采集\
```

## 从源码运行

需要 Python 3.10+（Windows）：

```powershell
pip install -r requirements.txt
python src\数据处理工作台.py
```

命令行分析示例：

```powershell
python src\振弦应变解析.py 振弦应变数据.txt
python src\多设备整合.py 文件1.txt 文件2.txt
python src\生成交互图表.py 振弦应变数据.txt
```

运行测试（按功能命名，不再按版本号命名）：

```powershell
python tests\test_功能测试引擎.py
python tests\test_命令间隔与帧解析.py
python tests\test_类型配置.py
python tests\test_导出与日志.py
python tests\test_导入旧日志.py
python tests\test_项目管理.py
python tests\test_UTC配置.py
python tests\test_UTC窗口桥接.py
python tests\test_同时间戳多读数.py
python tests\test_分类型数据库.py
python tests\test_历史应答回填.py
python tests\test_阿里云采集.py
python tests\smoke_主界面.py
python tests\smoke_项目树.py
python tests\smoke_导出对话框.py
python tests\smoke_日志导入.py
python tests\smoke_阿里云采集.py
```

## 打包发行

程序使用 onedir 目录版（启动快，不生成 `_MEI*` 临时目录）：

```powershell
pyinstaller --noconfirm --clean --windowed --name "数据处理工作台" ^
  --distpath dist_app147 --workpath build_ws147 --specpath build_ws147 ^
  --paths src --hidden-import e22_proto --collect-submodules serial --collect-submodules openpyxl ^
  src\数据处理工作台.py
```

安装器使用 `_payload.zip`（仅含 `数据处理工作台.exe` 与 `_internal/`）：

```powershell
Compress-Archive -Path "dist_app147\数据处理工作台\数据处理工作台.exe","dist_app147\数据处理工作台\_internal" ^
  -DestinationPath _payload.zip -CompressionLevel Optimal -Force

pyinstaller --noconfirm --clean --onefile --noconsole --runtime-tmpdir . ^
  --add-data "<仓库绝对路径>\_payload.zip;." ^
  --name "数据处理工作台_安装程序_v1.47" --distpath dist_setup147 ^
  packaging\安装器.py
```

## GitHub Release 升级

在 GitHub 仓库 Release 上传 `数据处理工作台_安装程序_*.exe`（或只含程序文件的 `.zip`）。软件右上角「⚙ 设置 → 程序更新」只保留「本地文件更新」和「检测更新」，仓库地址已内置并指向 `youran1234/data-processing-workbench`。升级脚本只替换 `数据处理工作台.exe` 与 `_internal/`，不覆盖数据/配置目录。

## 数据与隐私

- 仓库不包含真实采集数据、数据库、API Key、Cookie 或设备配置。
- 运行时数据默认在程序/仓库根目录的 `数据/`、`数据库/`、`项目/`、`配置/`、`事件日志/`、`输出/`，均已加入 `.gitignore`。
- 阿里云登录态只保存在专用 Chrome 用户目录；软件不保存密码或令牌。

## 更新记录

- **v1.47（2026-12-25）**：更名为「数据处理工作台」，目录重组为 `src/`、`tests/`、`packaging/`、`docs/`，测试脚本按功能命名；新增「④ 阿里云采集」模块（专用 Chrome 登录会话、设备清单/周期/回溯、并发限速、定时拉取、原始 JSON 留档、分类型入库与去重）；安装器、自升级、快捷方式和说明文档同步改名；`test_阿里云采集.py` 与 `smoke_阿里云采集.py` 覆盖核心流程。
- **v1.46（2026-12-25）**：历史应答自动回填——修复旧版本因同一时间戳去重导致数据库缺失记录的问题；`connect()` 在迁移后从 `reply` 中补齐缺失样本，`meta.reply_backfill_v1` 保证只回填一次；对应 `test_历史应答回填.py`。
- **v1.45（2026-12-24）**：主标签精简为「实时监测 / 分析 / 数据库」；文件解析/对比/AI 合并进分析；事件日志移入设置；操作面板移到曲线右侧、收发栏可拖拽；移除 UTC 配置页。
- **v1.44（2026-12-24）**：按完整主板号解析板类型，01~0C 独立样本表；项目重命名、项目树 `+`/`-` 按类型展开与筛选；动态列与导出。
- **v1.43（2026-12-23）**：同一时间戳多读数按 `seq` 全量保留，修复只入一条的问题。
- **v1.42 / v1.41（2026-12-23）**：UTC SET 窗口桥接与 UTC 配置协议（配置页已在 v1.45 移除）。
- **v1.40（2026-12-18）**：项目管理，每项目独立目录/数据库/数据。
- **v1.39（2026-12-18）**：事件日志导入旧日志（`收发_*.log` / events JSONL / zip）。
- **v1.38（2026-12-18）**：事件日志历史回看、原始报文导出、高级导出、类型筛选。
- **v1.37 ~ v1.31**：按类型配置、功能测试、命令间隔、固定 X 轴窗口、快捷按钮、设置合并等历史版本，详见 `docs/数据处理工作台_使用说明.txt`。
