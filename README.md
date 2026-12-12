# FedWatch 利率观察

## 这是什么

FedWatch 可以每小时保存一份市场快照。选定一次美联储议息会议，你就能回看市场预期的降息、加息和利率不变概率如何随时间变化。

数据来自 CME 和纽约联储。除了会议概率，还能查看利率期货、SOFR、€STR、波动率和美联储点阵图。

## 怎么用

### 直接查看历史数据

下载仓库并解压，双击 [dashboard/index.html](dashboard/index.html) 即可离线浏览，无需安装软件。在「快照与日志」里按时间查看市场定价，在「日度历史」里选择会议，对比不同日期的概率分布。

### 在 Windows 上采集新数据

安装 Python 3.11 和 Chrome，在项目根目录打开 PowerShell。首次运行以下命令，按提示登录 CME。

```powershell
py -3.11 -m venv .venv
.\.venv\Scripts\python.exe -m pip install -r requirements.txt
.\collect-cme.ps1
```

以后每次运行 `.\collect-cme.ps1` 即可采集全部 8 个数据集。双击 `dashboard\open.cmd` 查看采集结果和日志。

### 在云端按小时采集（可选）

在已安装 Docker Compose 并配置好 CME 登录的 Ubuntu 服务器上，进入项目根目录运行 `bash deploy/install-hourly.sh`。

在 Windows 项目根目录运行 `.\.venv\Scripts\python.exe dashboard\pull_cloud.py`，按提示输入 SSH 地址，即可下载云端快照并更新离线看板。
