# 第八步（可选）：本地对账、私有快照与 Sure 可视化镜像

本仓库默认采用**单一权威源 + 多层可选备份与观测**架构，不增加手机端记账复杂度：

| 层级 | 作用 | 写入权限 | 是否必须 |
| --- | --- | --- | --- |
| **1. 飞书多维表格** | 唯一主账本（快捷指令直接写入，Apps Script 每日维护月结余行） | 读写 | 必须 |
| **2. Google Sheets 备份** | 云端单向流水副本，详见 [Sheets 备份指南](06-optional-google-sheets.md) | 仅写 Sheets | 可选 |
| **3. 本地对账预览 & `0600` JSON 快照** | `tools/ledger-reconcile.py`：只读核对月结余差异，并落盘本地私有快照 | **严格只读飞书（GET）** | 可选 |
| **4. 本地 Sure 可视化镜像** | [sure-mirror/README.md](../sure-mirror/README.md)：Docker 本地报表、净值曲线与桑基图 | **严格只读飞书（GET）** | 可选 |

所有本地工具与镜像均**只读飞书**，绝不修改飞书多维表格记录；月结余派生行仍由 [云端每日任务](05-cloud-daily-sync.md)（`apps-script/Code.gs`）唯一负责写入。

---

## 一、配置飞书只读凭证

`tools/ledger-reconcile.py` 与 `sure-mirror/` 共用同一套飞书配置方式（**环境变量优先于配置文件**）：

### 方式 A：环境变量（推荐临时执行或 CI/脚本注入）

```bash
export FEISHU_APP_ID="YOUR_FEISHU_APP_ID"
export FEISHU_APP_SECRET="YOUR_FEISHU_APP_SECRET"
export FEISHU_APP_TOKEN="YOUR_BITABLE_APP_TOKEN"
export FEISHU_TABLE_ID="YOUR_TABLE_ID"
```

### 方式 B：本地私有配置文件 `~/.config/feishu-bookkeeping.json`

适合配合本机定时任务使用，请确保文件权限为 `0600`（仅当前用户可读）：

```bash
mkdir -p ~/.config && chmod 700 ~/.config
cat > ~/.config/feishu-bookkeeping.json <<'EOF'
{
  "app_id": "YOUR_FEISHU_APP_ID",
  "app_secret": "YOUR_FEISHU_APP_SECRET",
  "unified": {
    "app_token": "YOUR_BITABLE_APP_TOKEN",
    "table_id": "YOUR_TABLE_ID"
  }
}
EOF
chmod 600 ~/.config/feishu-bookkeeping.json
```

也支持扁平结构（直接把 `app_token`、`table_id` 写在顶层）。如需额外防止误指向其他数据表，可设置环境变量 `FEISHU_EXPECTED_TABLE_ID="YOUR_TABLE_ID"`。

> 切勿将包含真实凭证的配置文件或账本快照提交到 Git 仓库。

---

## 二、本地只读对账与 `0600` JSON 快照

`tools/ledger-reconcile.py` 复用了与云端脚本一致的共享记账规则（`common/ledger_core.py`，按整数分计算、严格校验 `自动联动` 月结余行与 `月份` 公式）：

```bash
# 1. 仅只读预览：打印 Apps Script 下次运行将要创建或更新的月结余差异
python3 tools/ledger-reconcile.py

# 2. 对账前先保存一份本地 0600 私有快照（包含 records、fields、views）
python3 tools/ledger-reconcile.py --snapshot
```

关键特性：
- **先快照后校验**：启用 `--snapshot` 时会在规则校验之前把原始记录、字段定义和视图配置原子写入 `~/.local/share/ledger-reconcile/snapshots/YYYYMMDD-<sha256前16位>.json`（`0600` 权限，同日同内容自动去重）。即使账本存在异常行需要人工核对，也能先完整留底。
- **严格只读客户端**：代码层拒绝除 `GET` 表读取与内部 token 换取之外的一切 HTTP 请求，无 `--apply` 写入开关。
- **并发与审计**：通过文件锁避免并发冲突，并在 `~/.local/share/ledger-reconcile/last-run.json` 与 `audit.jsonl`（`0600`）中记录运行状态。
- 可通过 `--state-dir /path/to/dir` 指定自定义快照与状态目录。

---

## 三、本地 Sure 可视化镜像（可选）

如果希望在本地浏览器查看更丰富的现金流桑基图（Sankey）、净值趋势和二级分类统计，可以部署本地 Docker 版 **Sure**（`we-promise/sure`）：

- 完整部署、分类映射、`sure-ctl` 命令、局域网/私网访问与 `systemd --user` 每小时自动同步说明，见 [sure-mirror/README.md](../sure-mirror/README.md)。
- 同步器自动跳过飞书中的 `自动联动` 月结余行，使 `生意账本` 与 `生活账本` 在总净值中零双计。
- 也支持用 `tools/ledger-reconcile.py --snapshot` 生成的本地快照直接离线导入 Sure：
  ```bash
  python3 sure-mirror/sync_feishu_to_sure.py --from-snapshot ~/.local/share/ledger-reconcile/snapshots/YYYYMMDD-xxxxxxxx.json
  ```

---

## 四、离线回归测试

所有本地模块均只使用 Python 3.10+ 标准库与 Bash，无第三方依赖、不联网、不依赖 Docker：

```bash
python3 -m unittest discover -s common/tests -p 'test_*.py' -v
python3 -m unittest discover -s tools/tests -p 'test_*.py' -v
python3 -m unittest discover -s sure-mirror/tests -p 'test_*.py' -v
for f in sure-mirror/tests/test_sure_ctl_*.sh; do bash "$f"; done
```
