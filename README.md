# FedWatch 采集器

这个小项目用来回看市场在某个时刻怎样为利率会议定价。它从 CME FedWatch 及关联工具读取会议概率、期货报价和波动率，再从纽约联储读取实际隔夜融资利率。目标是每小时留一份快照，方便按当时能看到的信息做研究。

## 采集内容

| 来源 | 能拿到什么 |
| --- | --- |
| FedWatch Current | 所选会议的目标利率区间、各区间当前及一天／一周／一个月前的概率、降息／维持／加息概率，以及合约报价、前期成交量和持仓量 |
| FedWatch Conditional、Aggregated | 页面所列全部会议在两种口径下的利率区间概率，以及联邦基金期货（ZQ）报价 |
| CME SOFR Watch、€STR Watch | 美联储／欧洲央行会议的利率调整假设、页面利差、期货预测价与当前价。代码也支持读取定盘利率和期限结构曲线 |
| CME CVOL | 各产品的波动率指数、对应期货价格及两者的变动，覆盖黄金、美债等品种 |
| 美联储点阵图（CME 展示） | 各预测年份及长期的利率水平、每档官员人数。支持保存原图。市场隐含利率红点只有图片时，精确数值留空 |
| 纽约联储每日 SOFR | 最近五个公布日的实际隔夜融资利率、成交额、四个分位利率和修订标记 |

## 数据与进度

数据写入 `data/FedWatch.sqlite3`。每次读取一个数据集都有独立的 `run_id`。`captured_at_utc` 记录实际看到数据的时间，来源时间记录网页标注的更新时间。连续两次轮询即使读到同一版数据，也分别保留。

八项数据集各自处理读取超时。首次超时后等 5 秒重试，再次超时后等 15 秒做最后一次尝试。CME 数据集复用浏览器会话，重新打开 FedWatch 并进入目标页面。每日 SOFR 直接向纽约联储重新请求。每项的三次尝试共用一个 `run_id`，成功后只写入一次。重试过程记入 `logs/fedwatch_open.log`，最终超时会记录失败并继续后续数据集，CME 页面还会保存诊断现场。登录、解析和写入错误不触发这套重试。

| 位置 | 内容 |
| --- | --- |
| `data/FedWatch_Current.csv` | 从主库导出的历次 Current 快照 |
| `data/raw/` | CME 的 AllMeetings 原始 CSV。按下载日期（UTC）命名，同一天再次下载时追加编号 |
| `logs/` | 采集日志 `fedwatch_open.log`、失败现场 `diagnostics/` 和本机归档 `archive/` |
| `tests/` | 供离线测试回放的固定样本，随代码提交 |
| `test-results/` | 每次实站验收的日志、截图与浏览器网络记录 |

采集器会自动创建所需目录。部署时可用环境变量 `FEDWATCH_DATA_DIR` 和 `FEDWATCH_LOG_DIR` 指定持久化目录，建议使用绝对路径。

2026-12-03 本机使用可见 Chrome 完成八项实站采集、验收库回读及两份 CSV 校验。无头 Chrome 访问 CME 首页仍待验证，每小时自动轮询尚未启用。

## Docker 云端运行

采集器已在 Ubuntu 22.04 LTS（x86_64）上通过 Docker Compose 验证。容器通过 Xvfb 虚拟显示器运行有界面的 Google Chrome。每次启动采集一轮，退出后数据库和日志保存在宿主机。

在已克隆的仓库根目录执行以下命令，构建镜像并采集全部 8 个数据集。

```bash
mkdir -p "$HOME/fedwatch-cloud/data" "$HOME/fedwatch-cloud/logs"
sudo docker compose build --build-arg RUN_UID="$(id -u)" collector &&
sudo env FEDWATCH_STATE_DIR="$HOME/fedwatch-cloud" \
  docker compose run --rm -T collector --dataset all
```

首次部署可以把 `--dataset all` 改为 `--dataset current`，先验证一次会议概率。按上例运行，数据库位于 `~/fedwatch-cloud/data/FedWatch.sqlite3`，采集日志位于 `~/fedwatch-cloud/logs/fedwatch_open.log`。

2026-12-04 完成首次云端全量验证，8 个数据集均在 `poll_runs` 中记录为 `success`。使用 SQLite 在线备份生成数据库快照，连同采集日志通过 SCP 下载到 Windows 后，`PRAGMA quick_check` 返回 `ok`，本地读回了全部 8 个数据集的成功记录。

在已完成登录云测的 Ubuntu 仓库中运行 `bash deploy/install-hourly.sh`，即可启用每小时采集。安装器构建采集镜像，注册开机启动的 systemd 定时器，并显示下次触发时间和服务日志命令。首次启用约 15 秒后自动采集一轮，此后每个整点运行 `--login --dataset all`。登录会话、数据和日志沿用仓库上一级的 `auth/`、`data/` 和 `logs/`。安装器使用已有会话。需要为自动重新登录提供账户凭据时，服务也可从服务器上的 `/etc/fedwatch/collector.env` 读取 `FEDWATCH_CME_USERNAME` 和 `FEDWATCH_CME_PASSWORD`。快照下载仍由人工触发。

## 查看静态页面

双击 `dashboard/index.html` 即可离线查看。这个文件内含样式、图表、数据和点阵图。

- **快照与日志**是默认首页。按采集日期、数据集和时刻选择快照。Current 默认将本次区间概率与当日上一次成功采集的同一会议对比，也可选 CME 参考日或查看截至本次的日内采集走势。其他数据集提供会议概率矩阵、期货报价、定盘及期限曲线、CVOL、官员预测点阵和 SOFR 利率与成交额图。点选「当日采集状态」中的任意一格即可查看该次采集的行情或失败原因。静态版的采集事件来自快照数据库。
- **日度历史**按 AllMeetings 下载版本、会议和观测日回看。走势图为所选观测日的每个非零概率区间各画一条线，右侧列出同一组区间。热力图覆盖整个回看时段内出现过非零概率的区间。明细保留来源的零值，空值显示为 `—`。
- **读图指南**是第三个页面，九个问题可以分别展开。直接打开 `dashboard/guide.html` 即可查阅，也可以用 `index.html#guide` 打开归档中内置的同一份指南。词条正文维护在 `dashboard/guide.html`。

## 嵌入网站与更新

把 `dashboard/index.html` 单独放到云服务器的静态目录，例如 `/fedwatch/index.html`。主站可以链接到这个地址，也可以嵌入页面。嵌入模式会收起重复的品牌栏。独立域名使用完整 URL，子目录使用对应路径。

```html
<iframe src="/fedwatch/index.html?embed=1" title="FedWatch 利率观察"
        loading="lazy" style="display:block;width:100%;height:850px;border:0"></iframe>
```

更新数据时，在仓库根目录重新生成这个文件，再替换服务器上同一 URL 的文件。生成器默认读取 `data/raw/` 下最新两份 AllMeetings CSV，以及 `data/cloud/` 中最新一份数据库快照。如果只有本机库，则读取 `data/FedWatch.sqlite3`。每份 CSV 保留完整观测历史。快照默认覆盖库内最新记录及之前两个北京时间日历日，可用 `--days` 调整。

```sh
python -m dashboard.export_static
```

服务器也可以指定采集器的数据目录及网页输出位置，例如 `python3 -m dashboard.export_static --data-dir ~/fedwatch-cloud/data --output ~/fedwatch-public/fedwatch/index.html`。

## 下载云端快照与查看原始日志

在 Windows 项目目录运行以下命令，按提示输入 SSH 目标。程序下载一致的 SQLite 备份和配套日志，在 `data/cloud/` 下保留新快照，并重新生成静态页面。打开的 HTML 刷新后即可看到新数据。

```powershell
.\.venv\Scripts\python.exe dashboard\pull_cloud.py
```

需要查看完整日志时，双击 `dashboard/open.cmd` 打开本机查看器，选择数据库和运行编号。本机库对应 `logs/fedwatch_open.log`，云端快照对应同目录的 `fedwatch_open.log`。「文件末尾」每 5 秒重读本地文件。

## 本地运行与验收

本机使用 Python 3.11 和 Google Chrome。新建虚拟环境后，用该环境的 Python 执行 `python -m pip install -r requirements.txt` 安装依赖。

在 Windows 项目根目录运行 `.\.venv\Scripts\python.exe -B -m unittest discover -v` 执行离线测试。运行 `.\.venv\Scripts\python.exe fedwatch_open.py --dataset all` 采集一次全部数据集。

全量验收可在项目根目录执行 `.\.venv\Scripts\python.exe -B verify_fedwatch.py`。它在临时目录回放样本、实抓全部八项并回读 SQLite，另验 AllMeetings CSV。若要对照可见 Chrome 的结果，在命令末尾加 `--headed`。日志保存在 `test-results/`。

### 用自己的 CME 账户采集

在本机项目根目录的 PowerShell 运行以下命令。首次按提示输入 CME 邮箱或用户 ID 和密码，以后用同一条命令采集八项数据。

```powershell
.\collect-cme.ps1
```

采集器会打开专用 Chrome，先检查已有会话。需要登录时，它会自动提交一次官网表单。如果 CME 要求短信或 Duo 确认，在这个窗口完成验证即可。首次回到官网后，采集器先暂存会话，保留登录页最多 15 秒等待后续登录跳转，再在新标签页打开 FedWatch。如果新页仍未确认登录，采集器会优先用完成登录的原标签页再打开一次 FedWatch。确认页面有退出登录的入口后，采集器保存会话并读取数据。后续采集会复用登录状态。如果验证时中断，下次运行会尝试恢复暂存的会话。登录失败会记入采集日志，纽约联储的每日 SOFR 仍独立执行。

行情公告和 Cookie 提示同时出现时，采集器先点公告右上角的 ×，确认公告消失，再处理 Cookie。等待登录跳转时也会检查迟到的公告。如果点击登录后仍停留在游客页，或打开表单前遇到网关错误（包括 Chrome 显示的 502），采集器会尝试一次 CME 官方登录入口。

只测会议概率可运行 `.\collect-cme.ps1 -Dataset current`。需要更新保存的密码时，加 `-UpdateCredential`。Windows 使用当前用户的 DPAPI 加密保存密码。凭据文件和浏览器会话位于 `%LOCALAPPDATA%\FedWatch\auth`，请将这个目录留在本机。

Python 入口的账户模式是 `--login --dataset all`。无人值守时可通过进程环境提供 `FEDWATCH_CME_USERNAME` 和 `FEDWATCH_CME_PASSWORD`。容器可用 `FEDWATCH_AUTH_DIR` 指向单独挂载的私有会话目录。需要人工确认时，无人值守采集会记录本轮 CME 数据集失败。


[采集入口](fedwatch_open.py) · [完整字段与表定义](fedwatch_db.py) · [实站样本](tests/fedwatch_live_tables_20261202.json)
