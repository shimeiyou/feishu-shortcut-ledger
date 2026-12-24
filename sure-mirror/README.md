# Sure（`we-promise/sure`）本地可视化镜像

本目录将本地 Docker 中的 **Sure**（原 Maybe Finance 社区继任版）配置为飞书「生意生活·一体账本」的**单向只读可视化副表**：
- **零风险**：完全不修改飞书多维表格、不影响 iPhone 快捷指令记账，也不改动 Google Sheets 每日云端备份。
- **零双计**：自动过滤飞书中的 `自动联动` 月结余行，使 Sure 内的**桑基图（Sankey）现金流、总净值曲线、生意成本 vs 生活开支二级分类占比**准确无重复。
- **零密钥入库**：数据库密码、`SECRET_KEY_BASE`、登录密码与 `SURE_API_KEY` 自动生成并保存在 `~/.config/sure-ledger.env`（`0600` 权限）；同步映射状态保存在 `~/.local/share/sure-ledger/sync-state.json`（`0600` 权限）。

---

## 一、前置配置（飞书只读凭证）

同步器支持以下两种方式读取飞书凭证（环境变量优先于配置文件）：

1. **环境变量**：
   ```bash
   export FEISHU_APP_ID="YOUR_FEISHU_APP_ID"
   export FEISHU_APP_SECRET="YOUR_FEISHU_APP_SECRET"
   export FEISHU_APP_TOKEN="YOUR_BITABLE_APP_TOKEN"
   export FEISHU_TABLE_ID="YOUR_TABLE_ID"
   ```
2. **本地配置文件** `~/.config/feishu-bookkeeping.json`（建议权限 `chmod 600`）：
   ```json
   {
     "app_id": "YOUR_FEISHU_APP_ID",
     "app_secret": "YOUR_FEISHU_APP_SECRET",
     "unified": {
       "app_token": "YOUR_BITABLE_APP_TOKEN",
       "table_id": "YOUR_TABLE_ID"
     }
   }
   ```
   也支持扁平结构（直接把 `app_token`、`table_id` 放在顶层）。如需额外防止误指其他数据表，可设置环境变量 `FEISHU_EXPECTED_TABLE_ID`。

---

## 二、日常一键命令

将 `sure-mirror/sure-ctl.sh` 软链为 `~/.local/bin/sure-ctl` 后，可在任意目录直接运行（也可在仓库根目录运行 `./sure-mirror/sure-ctl.sh ...`）：

```bash
# 1. 启动 Sure 容器并从飞书增量拉取最新流水（最常用）
sure-ctl up

# 2. 容器已运行时，随时手动增量同步最新飞书账目（无变动时仅需约 1 秒，0 Rails 进程开销）
sure-ctl sync

# 3. 查看运行状态
sure-ctl status

# 4. 不看报表时暂停容器释放内存（数据保留在 Docker 卷中）
sure-ctl down
```

也可以离线从本地快照文件同步（适合核对或恢复场景，`--from-snapshot` 不能与 `--prune` 混用）：

```bash
python3 sure-mirror/sync_feishu_to_sure.py --from-snapshot ~/.local/share/ledger-reconcile/snapshots/YYYYMMDD-xxxxxxxx.json
```

---

## 三、本机、局域网与私网访问

Sure 容器默认**只监听宿主机回环 `127.0.0.1:3000`**（Docker 端口映射会绕过 ufw/nftables，绑定地址就是访问闸门）：

| 使用场景 | 访问方式 | 说明 |
|---|---|---|
| **本机浏览器** | `http://127.0.0.1:3000` | 默认启用，本地回环直连 |
| **局域网设备（可选）** | `http://<本机局域网IP>:3000` | 默认关闭。如需开启，在 `~/.config/sure-ledger.env` 中添加 `SURE_LAN_BIND=192.168.1.100`（替换为本机私网网卡 IP），`sure-ctl` 校验白名单后会自动叠加 `compose.lan.yml`。只接受 `10.0.0.0/8`、`172.16.0.0/12`、`192.168.0.0/16` 内的具体 IPv4，拒绝 `0.0.0.0` |
| **跨网络私有访问（可选）** | 自建 WireGuard / Tailscale 等私网反代 | 例如在宿主机使用 `tailscale serve --bg --https=8443 http://127.0.0.1:3000` 仅对私有网络开放 HTTPS，不要将无额外鉴权的端口直接暴露到公网 |

### 登录账号与密码查看
- 默认本地登录邮箱：`ledger@local.sure`
- 查看随机生成的本地登录密码（仅在本机终端查看，勿截图外传）：
  ```bash
  grep SURE_ADMIN_PASSWORD ~/.config/sure-ledger.env
  ```
  登录后可在 Sure 右上角个人设置（Settings → Account）中自行修改邮箱和密码。

---

## 四、账本与分类映射规则

| 飞书原数据 | Sure 账户 / 处理方式 | Sure 二级分类结构 |
|---|---|---|
| `账本 = 生意` 且 `收支 > 0` | `生意账本`（收入） | `项目收入` / `服务收入` / `生意其他收入` |
| `账本 = 生意` 且 `收支 < 0` | `生意账本`（支出） | `生意成本` → `采购原料 / 设备工具 / 场地房租 / 差旅交通 / 外包服务 / 生意其他`（快捷指令默认分类中的 `购物`/`设备`/`房租`/`交通`/`服务` 会自动对应） |
| `账本 = 生活` 且 `来源 = 自动联动` | **自动跳过** | 避免与 `生意账本` 重复计入总净值与桑基图 |
| 标题或日期异常的 `自动联动` 行、同名但来源非 `自动联动` 的生活行、需去空格才匹配的标识 | **整轮拒绝**（退出码 `5`，不引导、不写 Sure） | 与 Apps Script 一致，按 `common/ledger_core.py` 严格识别；错误信息只含 `record_id`，需人工核对飞书 |
| `账本 = 生活` 且 `收支 > 0` | `生活账本`（收入） | `生活收入` |
| `账本 = 生活` 且 `收支 < 0` | `生活账本`（支出） | `生活开支` → `餐饮 / 日常 / 购物 / 居住 / 交通 / 医疗 / 数码 / 生活其他` |
| `来源` 字段 | 自动打标签（Tags） | `快捷指令` / `历史迁移` / `手工补录` |

- **`生意账本` 余额** = 累计生意/项目净结余（总利润）
- **`生活账本` 余额** = 累计纯生活收支净额
- **Sure 首页总净值（Net Worth）** = `生意账本 + 生活账本` = 扣除生活花销后真正留存的总净结余

---

## 五、每小时自动定时同步（Linux `systemd --user`）

仓库提供了用户级定时任务模板 [sure-mirror/systemd/](./systemd/)：

- **触发时间**：每小时整点（`OnCalendar=hourly`）自动执行 `%h/.local/bin/sure-ctl sync --prune`，只读增量同步飞书流水。若 web 容器明确已停止（没有 web 容器，或全部为 `exited`，例如执行过 `sure-ctl down`），立即输出 `{"ok":true,"skipped":"sure_stopped"}` 并以 `0` 退出，不拉起容器、不空等；若 web 容器状态异常（`created`、`restarting`、`dead`、`paused`、`removing`、`unhealthy` 或无法识别），立即输出 `{"ok":false,"error":"sure_unhealthy","container":"web","state":…,"health":…}` 并以 `1` 退出（timer 显示 failed），同样不同步；健康检查仍为 `starting` 时照常等待 `/up` 最多 120 秒；容器意外退出由 compose 的 `restart: unless-stopped` 负责拉起。手动恢复用 `sure-ctl up`。
- **低开销快路径**：`sync_feishu_to_sure.py` 缓存了飞书 token 与 Sure 元数据，无新流水时 0 次 Rails 进程启动、约 1 秒完成退出。
- **开机自动补跑（`Persistent=true`）**：如果关机/休眠期间错过了整点同步，下次开机后会自动补跑一次。
- **删除同步（`--prune`）与保护**：飞书删掉的流水会在下一轮从 Sure 删除。为防止飞书读取异常时误删：
  - 读完核对条数等于飞书返回的 `total`、`record_id` 不重复且非空，任一不满足整轮中止；`--from-snapshot` 不能与 `--prune`/`--force-prune` 混用（退出码 `64`）；
  - 若飞书读到 `0` 条可镜像记录而 Sure 已有条目，拒绝清空镜像（即使传了 `--force-prune` 也不放行），以退出码 `3` 结束；
  - 每轮最多删除 `min(5, max(1, 已同步条数的 2%))` 条，超过则一条不删，以退出码 `3` 结束（timer 显示 failed）。确认飞书数据无误后手动放行：`sure-ctl sync --prune --force-prune`；
  - Sure 删除失败时保留映射、下轮重试，以退出码 `4` 结束；`3`/`4` 优先于余额对账不一致的退出码 `1`（残留条目本就会使余额不一致），但 stderr 仍会提示余额不平；stdout 中 `ok` 与退出码始终一致。
  - 飞书中有无法映射的流水（`账本`/`时间`/`收支` 不合法，`skipped_invalid > 0`）时以退出码 `2` 结束，stderr 只列出 `record_id`（不含金额、备注）；收支为 0 的行单独计入 `skipped_zero_amount`，不算异常。多种情况同时出现时的先后见下方「退出码一览」。
- **自动联动行需人工核对（退出码 `5`）**：读完飞书后、启动 Rails 或写入/删除 Sure 之前，若发现异常的 `自动联动` 月结余行（标题月份与 `时间` 不符、缺「（自动联动）」后缀、`月份` 公式不一致、缺 `时间`；或 `生活` 行带结余标题却不是 `自动联动` 身份；或身份字段带多余空格），整轮不同步也不删除，以退出码 `5` 结束（timer 显示 failed）。stderr 只列出 `record_id`（不含金额与备注），stdout 为 `ok:false`。GAS 对同样的行也会拒绝重算，需在飞书手动修正，修正后下一个整点自动恢复。
- **退出码一览**（同一轮命中多项时取表中靠上的一项；`tests/test_sync.py` 的 `ExitTableDocTest` 核对本表顺序与代码一致）：

  | 退出码 | 含义 | stdout |
  |---|---|---|
  | `64` | 命令行参数错误（argparse，含 `--from-snapshot` 与 `--prune`/`--force-prune` 混用），什么都没做 | 无 JSON；stderr 打印用法 |
  | `5` | 自动联动行待人工核对：整轮未启动 Rails、未写入、未删除 | JSON 摘要（与其他摘要同为缩进格式），`ok:false`，只含条数与 `record_ids`，无堆栈 |
  | `4` | Sure 删除失败，映射保留，下轮重试 | JSON 摘要，`ok:false` |
  | `3` | 待删除条数超过每轮上限，或飞书 `0` 条可镜像记录而 Sure 已有条目（均一条未删；上限可通过 `--force-prune` 放行，空表不可覆盖） | JSON 摘要，`ok:false` |
  | `1` | 余额对账不一致；或 `sure-ctl sync` 时 web 容器状态异常（`created`/`restarting`/`dead`/`paused`/`removing`/`unhealthy`/无法识别，或查询失败）；或未处理的错误（飞书读取不完整、Sure API 报错、Rails 失败等） | 余额不平：JSON 摘要 `ok:false`、`balance_ok:false`；容器异常：单行 JSON `{"ok":false,"error":"sure_unhealthy","container":"web","state":…,"health":…}`（查询失败为 `sure_state_unknown`）；未处理错误：无 JSON、stderr 有堆栈 |
  | `2` | 有无法映射的无效记录被跳过（且未发现余额不平），stderr 只列 record_id | JSON 摘要，`ok:false` |
  | `0` | 正常；或另一轮持有锁（`skipped_locked`）；或 web 容器明确已停止（`sure-ctl sync` 输出 `skipped: sure_stopped`） | `ok:true` |

  余额不平时，不论最终退出码是几（包括被 `4`/`3` 盖过时），stderr 都会打印 `Balance reconciliation mismatch`，JSON 摘要都带 `balance_ok:false`；快路径没有对账，`balance_ok` 为 `null`。
- **防重复写入**：每成功写入一笔立即保存同步状态；新建交易带 `external_id`（飞书 `record_id`）和 `source=feishu_ledger`，Sure 按此去重，网络中断后重跑不会多出一笔。
- **回归测试**：
  ```bash
  python3 -m unittest discover -s sure-mirror/tests -p 'test_*.py' -v
  for f in sure-mirror/tests/test_sure_ctl_*.sh; do bash "$f"; done
  ```
- **常用管理命令**：
  ```bash
  # 查看下次执行时间
  systemctl --user list-timers sure-ledger-sync.timer

  # 查看最近同步日志
  journalctl --user -u sure-ledger-sync.service -n 30 --no-pager

  # 临时暂停 / 恢复每小时自动同步
  systemctl --user disable --now sure-ledger-sync.timer
  systemctl --user enable --now sure-ledger-sync.timer
  ```

---

## 六、新机器部署与恢复步骤

在安装有 Docker Compose 的 Linux 主机上部署本副表（仓库内不含任何密钥，需先配置飞书环境变量或 `~/.config/feishu-bookkeeping.json`）：

```bash
# 1. 进入仓库目录并链接全局命令
cd <your-repo-dir>
chmod +x sure-mirror/sure-ctl.sh sure-mirror/sync_feishu_to_sure.py
mkdir -p ~/.local/bin ~/.config/systemd/user
ln -sf "$(pwd)/sure-mirror/sure-ctl.sh" ~/.local/bin/sure-ctl

# 2. 首次启动容器、自动生成 0600 本地密钥并从飞书全量镜像同步
sure-ctl up

# 3. 安装每小时自动同步定时器
cp sure-mirror/systemd/sure-ledger-sync.{service,timer} ~/.config/systemd/user/
systemctl --user daemon-reload
systemctl --user enable --now sure-ledger-sync.timer
```
