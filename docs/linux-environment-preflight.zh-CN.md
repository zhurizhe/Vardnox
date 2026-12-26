# Linux 测试环境初始化与验收记录

> 历史验收记录。结论仅适用于本文所列基线及运行条件。
> 当前实现基线 `f47220c` 的 Linux 更新与常驻真实浏览器验收为 NOT_TESTED，见 [交接索引](handoff.zh-CN.md)。
日期：2026-12-26（北京时间）
项目基线：`3f982386381eab569db51cd6fade036b1eff39b0`
最终状态：**PASS**（详见第 8 节）。第 1–7 节保留此前的执行与故障处理记录。

## 1. 范围与已知条件

本轮仅初始化并验收运行环境，不部署 Vardnox，不运行真实模型任务，不修改项目代码。
用户提供的配置为 WSL2（镜像网络）、2 vCPU、4 GB RAM、1 GB Swap、SSH 公钥认证；以上均为用户提供信息，尚未远程实测。本文省略内网 IP，以免未来公开仓库泄露环境地址。

## 2. 实际执行与结果

本地执行：

- `git status --short`：执行前工作区干净。
- `git log -5 --oneline`、`git rev-parse HEAD`、`git ls-files`：确认当前版本与跟踪文件。
- 查阅 `README.md`、`pyproject.toml`、`scripts/install.sh`、`docs/handoff.zh-CN.md`、`docs/architecture.zh-CN.md`、`vardnox/editions/codex.py` 及 systemd 相关实现定位。
- 尝试 SSH（目标为用户提供的内网地址，此处脱敏）：

```sh
ssh -o BatchMode=yes -o ConnectTimeout=8 vardnox@<LAN_IP> 'hostname; id; cat /etc/os-release; uname -a; nproc; free -h; swapon --show; df -h /; ...'
```

远程命令还包括 CPU 架构及软件清单、Python/Git/Node/npm 版本、systemd 状态和无交互 sudo 检查；连接未建立，因此这些远程命令均未执行。

实际 SSH 输出（地址脱敏）：

```text
ssh: connect to host <LAN_IP> port 22: Operation not permitted
SSH exit: 255
```

问题发生在连接阶段而非认证阶段。当前执行环境限制网络访问，错误与该限制一致；没有证据表明服务器 SSH 配置有误或公钥认证失败。需要在获准访问内网的终端中重新执行 SSH，再进行服务器清点。此次未更改防火墙、SSH 设置或服务器软件，也未尝试绕过网络限制。

## 3. 从项目实际文件确认的最小依赖

| 组件 | 要求 | 依据 |
| --- | --- | --- |
| Python | >= 3.11 | `pyproject.toml`、`scripts/install.sh` |
| SQLite | Python `sqlite3` 模块链接版本 >= 3.35 | `scripts/install.sh`；不要求独立 sqlite3 CLI 或数据库服务 |
| venv / pip | 能创建带 pip 的隔离 venv | `scripts/install.sh` |
| systemd | PID 1 及用户服务管理器可用；常驻测试需要 | `README.md`、`vardnox/core/service.py` |
| Codex CLI | 实际执行需要；离线功能不依赖 | `vardnox/editions/codex.py` |
| 仓库传输工具 | 仅在未来部署方式确实需要时准备 | Git 并非 Vardnox 核心运行时依赖 |

运行时及构建第三方 Python 依赖均为空。Codex 预检要求 `codex --version` 返回 `codex-cli <version>`，`codex exec --help` 含 `--ephemeral`、`--sandbox`、`--skip-git-repo-check`、`--output-last-message`。尚未确认 Linux 架构与已有 Codex 分发方式，不能预先决定 Node/npm 等应否安装。

不预装 Docker、数据库服务、Web 服务、浏览器、其他 Harness、编译器或第三方 Python 包。仅缺失且确实必要的依赖才安装。是否启用 linger 后续按常驻验收需要决定；此轮未创建服务。

## 4. 恢复后的验收步骤（未执行）

1. SSH `BatchMode=yes` 成功，确认登录用户、系统发行版、架构、CPU、内存、Swap、根磁盘余量。
2. 盘点现有软件及权限，确认 PID 1 和 systemd 用户管理器工作情况。
3. 按实际发行版的软件源仅补齐缺失的必要组件；记录所选包、版本和安装命令。Codex 若缺失，先按官方支持的 Linux 架构及安装方式确认其依赖，不配置模型凭据、不发起模型请求。
4. 验证 `python3 --version`、`python3 -c 'import sqlite3; print(sqlite3.sqlite_version)'`；在临时目录创建 venv 并执行其中的 `python -m pip --version`，结束后清理临时目录。
5. 验证 `systemctl --user` 可访问用户管理器、Codex CLI 版本和所需选项；确认磁盘及资源配置。2 vCPU/4 GB 是测试机配置，并非已经实测证明的生产容量。
6. 记录所有实际命令、退出状态和输出；验收满足后停止，不执行 `scripts/install.sh`、`vardnox init`、`service install`、任何真实模型调用或项目传输。

## 5. 当前验收状态

| 验收项 | 状态 |
| --- | --- |
| SSH 免密 | BLOCKED（连接阶段失败，认证未验证） |
| Linux 系统及资源盘点 | NOT_TESTED |
| 项目部署要求确认 | PASS（本地文档与代码） |
| 必要软件初始化 | NOT_STARTED |
| Python / SQLite / venv / systemd / Codex 实测 | NOT_TESTED |
| 不部署、不修改代码 | PASS |

本次没有任何远程状态变更。待 SSH 可用后从步骤 1 继续。

## 6. 同日重新核查

- 当前 HEAD 仍为 `3f982386381eab569db51cd6fade036b1eff39b0`，执行前仅本验收记录为未跟踪文件。
- 再次使用 `ssh -o BatchMode=yes -o ConnectTimeout=8 vardnox@<LAN_IP>` 发起连接，并附带系统版本、架构、资源、软件路径和非交互 sudo 的只读清点命令。SSH 再次以退出码 `255` 结束，错误仍为 `Operation not permitted`；没有执行任何远程命令。
- 重新核对 README、部署架构和交接文档、`pyproject.toml`、安装脚本、Codex 适配器及 systemd 用户服务实现，确认第 3 节最小依赖与当前 HEAD 一致。
- 当前会话的网络访问受限，不能在本轮通过授权的执行途径访问此内网 SSH 端口。恢复条件是使用具备内网访问权限的执行环境；这并不要求修改服务器 SSH 配置。
- 未安装软件、未改变服务器配置、未部署项目、未运行模型任务；验收仍为 **BLOCKED**。

## 7. 获准访问内网后的实测

基线仍为 `3f982386381eab569db51cd6fade036b1eff39b0`。初次在受限环境直接连接返回退出码 255 和 `Operation not permitted`。取得内网访问授权后，`ssh -o BatchMode=yes -o ConnectTimeout=8 vardnox@<LAN_IP>` 成功登录并执行远程命令。

| 检查命令 | 实测结果 |
| --- | --- |
| `id` | 登录账号 `vardnox`，UID 1000 |
| `cat /etc/os-release`、`uname -mr`、`wslinfo --networking-mode` | Ubuntu 24.04.5 LTS，内核 6.18.58.1-microsoft-standard-WSL2，x86_64，mirrored |
| `nproc`、`free -h`、`df -h /` | 2 vCPU，3.8 GiB 可见内存，1.0 GiB Swap，根文件系统可用 955 GiB |
| `git --version`、`curl --version`、`command -v` | Git 2.43.0、curl 8.5.0，已有 tar、xz、rsync。初始未发现 Codex、Node、npm、pnpm、pip、pipx、uv、Docker 或 psql |
| `python3 --version`、`python3 -c 'import sqlite3; print(sqlite3.sqlite_version)'` | Python 3.12.3、SQLite 3.45.1，满足项目最低要求 |
| `ps -p 1 -o comm=`、`systemctl --user show-environment >/dev/null`、`systemd-run --user --wait --collect --pipe /usr/bin/true` | PID 1 为 systemd，用户管理器可访问，临时单元成功退出并由 systemd 回收 |
| `loginctl show-user "$USER" -p Linger` | `Linger=no`。开机无登录会话时自启的配置留待服务部署阶段 |
| `apt-cache policy python3-venv python3.12-venv`、`sudo -n true` | Ubuntu 软件源有候选包。sudo 返回 `a password is required` |
| `python3 -m venv "$d/venv"`（`d` 为临时目录） | 初测和复查均因缺少 ensurepip 退出 1，临时目录已清理。已请服务器管理员执行 `sudo apt-get install --no-install-recommends python3-venv` |

重新核对 README、架构与交接文档、`pyproject.toml`、安装脚本、Codex 适配器及用户服务说明。构建与运行 Python 依赖声明为空。实际执行需要 Codex CLI，采用官方独立 Linux x86_64 发布包，避免额外安装 Node/npm。[官方安装说明](https://github.com/openai/codex/blob/main/README.md)

官方安装脚本入口 `curl -fsSL https://chatgpt.com/codex/install.sh` 在服务器上连接超时，退出 28。GitHub Releases API 首次在 12 秒内未收全，改用 `curl -fsSL --compressed --connect-timeout 10 --max-time 60 https://api.github.com/repos/openai/codex/releases/latest` 后取得发布包地址及 SHA-256。

服务器直接下载约 121 MiB 的发布包时，近 5 分钟仅收到约 521 KiB。改用本机下载，首次 85 秒超时后以 `curl -sSfL -C - --connect-timeout 15 --max-time 240 <ASSET_URL> -o /tmp/vardnox-codex-0.180.0.tar.gz` 成功续传。随后取消服务器直下载。发布包为 [rust-v0.180.0 的 Linux x86_64 musl 构件](https://github.com/openai/codex/releases/tag/rust-v0.180.0)，SHA-256 为 `5e71d014a798f154f0bf569f7b3b580b6506ddc3981fadbe8c7947c9bb8ea008`。

本机用 `shasum -a 256` 检查，随后通过 SSH 标准输入传到服务器临时目录，`sha256sum -c` 返回 `codex.tar.gz: OK`。用 `tar -xOzf codex.tar.gz codex-x86_64-unknown-linux-musl > codex` 解包，检查版本及帮助后，执行 `install -D -m 755 codex "$HOME/.local/bin/codex"`。安装后的 `codex --version` 返回 `codex-cli 0.180.0`，登录 shell 可从 PATH 找到该命令。安装前对同一二进制运行的 `codex exec --help` 确认支持 `--ephemeral`、`--sandbox`、`--skip-git-repo-check`、`--output-last-message`。未配置凭据或发起模型请求。

**验收状态：BLOCKED。** SSH、系统资源、Python、SQLite、systemd 用户管理器及 Codex CLI 预检均已通过。最后一次复查仍显示 `python3-venv` 和 `python3.12-venv` 未安装，venv/pip 为唯一未通过的环境检查。管理员安装后，在临时目录重新执行 `python3 -m venv "$d/venv"` 和 `"$d/venv/bin/python" -m pip --version` 后即可确认该项。

服务器未发现 Vardnox 命令、数据目录、安装目录或用户服务单元。本地工作区仅更新本验收记录。

## 8. 安装 python3-venv 后最终复验

**最终状态：PASS，满足当前 Vardnox 版本的 Linux 测试部署环境要求。**

用户确认已在服务器安装 `python3-venv`。通过 `ssh -o BatchMode=yes vardnox@<LAN_IP>` 复验，整组检查退出码为 0。

| 验收命令 | 实测结果 |
| --- | --- |
| `dpkg-query -W -f='${db:Status-Abbrev} ${Package} ${Version}\n' python3-venv python3.12-venv` | 均为 `ii`。版本分别为 `3.12.3-0ubuntu2.1` 与 `3.12.3-1ubuntu0.19` |
| `python3 -m venv "$d/venv"`、`"$d/venv/bin/python" -m pip --version` | 临时隔离环境创建成功，pip 24.0 从 venv 加载。退出时自动清理临时目录 |
| venv 内核对 `sys.prefix != sys.base_prefix`、Python 和 SQLite 版本，并执行内存数据库 `SELECT 1` | Python 3.12.3、SQLite 3.45.1，查询返回 1 |
| `systemd-run --user --wait --collect --pipe /usr/bin/true` | 临时用户单元成功完成，退出状态 0 |
| `~/.local/bin/codex --version`、`~/.local/bin/codex exec --help` | `codex-cli 0.180.0`，四项适配器所需选项均存在 |
| `command -v vardnox` 及安装、数据和服务路径检查 | Vardnox 命令及对应路径均不存在 |

本轮结束于环境验收。实际应用安装、常驻服务及真实模型调用属于后续部署验证。
