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

## 下载安装

到本仓库的 **Releases** 下载最新安装程序。当前 v1.31 的 Release 资产名为：

```text
ZhenXian_Workbench_Setup_v1.31.exe
```

本地构建时默认生成 `振弦工作台_安装程序_v1.31.exe`，两者内容相同。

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
  --distpath dist_app --workpath build_ws --specpath build_ws ^
  --hidden-import e22_proto --collect-submodules serial --collect-submodules openpyxl ^
  振弦工作台.py
```

安装器使用 `_payload.zip`（仅含 `振弦工作台.exe` 与 `_internal/`）：

```powershell
Compress-Archive -Path "dist_app\振弦工作台\振弦工作台.exe","dist_app\振弦工作台\_internal" ^
  -DestinationPath _payload.zip -CompressionLevel Optimal -Force

pyinstaller --noconfirm --clean --onefile --noconsole --runtime-tmpdir . ^
  --add-data "<仓库绝对路径>\_payload.zip;." ^
  --name "振弦工作台_安装程序_v1.31" --distpath dist_setup131 ^
  安装器.py
```

## GitHub Release 升级

在 GitHub 仓库的 Release 中上传 `振弦工作台_安装程序_*.exe`（或只含程序文件的 `.zip`）。
在工作台右上角「⬆ 升级」里填写 `owner/repo`，点「检查更新」即可下载安装。

升级脚本只替换程序文件，不覆盖 `数据库/`、`数据/`、`事件日志/`、`输出/` 和配置文件。

## 数据与隐私

- 仓库不包含任何真实采集数据、数据库、API Key 或设备配置。
- 运行时数据默认写入安装目录的 `数据/`、`数据库/`、`事件日志/`、`输出/`，这些目录已加入 `.gitignore`。
- 如需导出整库换机，请使用数据库页的「导出数据包」功能。
