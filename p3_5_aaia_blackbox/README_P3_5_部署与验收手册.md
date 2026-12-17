---
title: "P3.5 部署与实弹验收手册：AAIA 决策黑匣子、合规审计器与人类溯源解释器"
type: synthesis
tags: [AAIA, CISA, 部署手册, agent_decision_log, 决策溯源, n8n, PostgreSQL]
sources:
  - p3_5_aaia_blackbox/AAIA_Decision_Blackbox_Implementation_Plan.md
last_updated: 2026-12-17
---

# P3.5 部署与实弹验收手册

本手册对应 [AAIA_Decision_Blackbox_Implementation_Plan.md](./AAIA_Decision_Blackbox_Implementation_Plan.md) 的 **Task 1 ~ Task 5**，提供精确到行、可直接执行的 NUC 部署与验收步骤。

---

## 一、同步交付物到 NUC（在 Mac 终端执行）

```zsh
# 推荐在仓库根目录一键同步全部模块（自动排除 .env / .DS_Store / 缓存）
./scripts/sync_to_nuc.sh

# 或仅同步本模块：
rsync -avz --exclude='.DS_Store' --exclude='.env' \
  "/Users/spooner/Documents/Develop/Global_Quant_Team/p3_5_aaia_blackbox/" \
  spooner@100.75.93.73:~/docker/p3_5_aaia_blackbox/
```

---

## 二、Task 1：初始化黑匣子表与 CISA 防篡改红线校验（在 NUC 执行）

```bash
set -euo pipefail
cd ~/docker/p3_5_aaia_blackbox
chmod +x 01_run_aaia_db_init.sh 02_record_cio_signoff.py 03_aaia_audit_runner.py 04_explain_decision.py
./01_run_aaia_db_init.sh
```

**验收标准**：
- `[2/3]` 输出中，`agent_decision_log`、`audit_log`、`oos_eval_log` 三张表的 `tableowner` 均**非 `quant_app`**，且 `can_select=t, can_insert=t, can_update=f, can_delete=f, can_truncate=f`；
- `[3/3]` 出现 `NOTICE: CISA 防篡改红线校验通过: quant_app UPDATE/DELETE 均触发 insufficient_privilege`。

---

## 三、Task 2：在 n8n 导入 4 条 AAIA 黑匣子升级版工作流

登录 `https://n8n.quuda.com`（或 NUC 本地 `http://127.0.0.1:5678`），按以下清单依次导入 `~/docker/p3_5_aaia_blackbox/n8n_workflows/` 中的 4 个 JSON，并**停用旧版工作流**（防重复触发）：

| 升级版工作流文件 | 需绑定的凭据 | 需替换的 Webhook |
| :--- | :--- | :--- |
| `WF-06_ic_committee_review_v2_aaia.json` | Postgres (`quant_app`)；4 席 Header Auth (`validator`/`risk`/`compliance`/`cio-advisor`) | 飞书 Webhook URL |
| `WF-09_mac_queue_dispatcher_v2_aaia.json` | Postgres (`quant_app`)；3 席 Mac Header Auth (`researcher`/`constructor`/`quantdev`) | 无 |
| `WF-04_pm_daily_report_v2_aaia.json` | Postgres (`quant_app`)；Header Auth (`pm`) | 飞书 Webhook URL |
| `WF-02_macro_blackout_events_v2_aaia.json` | Postgres (`quant_app`)；Header Auth (`macro`) | 飞书 Webhook URL |

> [!IMPORTANT]
> 切记将旧版 `WF-06`（相同 Webhook Path `wf06/ic-review`）先关闭 `Active`，再开启新版 `WF-06_投委会四方对抗评审_AAIA黑匣子版`，避免 Webhook 路径冲突；旧版 `WF-02`/`WF-04`/`WF-09` 同步关闭 `Active`。

---

## 四、Task 4：实弹触发 `WF-06` + `WF-09` 验收黑匣子落库（在 NUC 执行）

### 4.1 触发一次真实的 `WF-06` 投委会评审（沿用 P3 已有基线策略）

```bash
set -euo pipefail
PG_USER="$(docker exec n8n_postgres printenv POSTGRES_USER | tr -d '\r\n')"
SID="$(docker exec -i n8n_postgres psql -U "$PG_USER" -d quant_ops -t -A -c "SELECT strategy_id FROM strategy WHERE stage IN ('G3','G4') ORDER BY updated_at DESC LIMIT 1;")"
echo "目标测试策略: ${SID}"

curl -sS --max-time 600 -X POST "http://127.0.0.1:5678/webhook/wf06/ic-review" \
  -H "Content-Type: application/json" \
  -d "{\"strategy_id\":\"${SID}\",\"git_commit\":\"p3_5_aaia_smoke\",\"report_text\":\"P3.5 AAIA 决策黑匣子实弹验收：XAUUSD-ECN H1 唐奇安突破策略，核查四席输入快照、思维链与防篡改哈希链。\"}" \
  | python3 -c "import sys,json; d=json.load(sys.stdin); print(json.dumps({k:d.get(k) for k in ['trace_id','strategy_id','approved_for_human_cio','risk_veto','compliant']}, ensure_ascii=False, indent=2))"
```

### 4.2 塞入一条轻量 `WF-09` Mac 研究任务（约 2 分钟内自动被轮询消费）

```bash
set -euo pipefail
PG_USER="$(docker exec n8n_postgres printenv POSTGRES_USER | tr -d '\r\n')"
JOB_ID="job_aaia_smoke_$(date +%s)"
docker exec -i n8n_postgres psql -v ON_ERROR_STOP=1 -U "$PG_USER" -d quant_ops -c "
INSERT INTO research_queue (job_id, strategy_id, target_agent, stage, payload)
VALUES ('${JOB_ID}', 'aaia_smoke_strat', 'researcher', 'G0', '{\"task\":\"用两句话说明黄金波动率收缩后突破的常见假信号过滤思路\"}'::jsonb);
"
echo "已入队: ${JOB_ID}（等待 <= 2 分钟后检查 agent_decision_log）"
```

### 4.3 核查黑匣子落库与防篡改哈希链

```bash
set -euo pipefail
PG_USER="$(docker exec n8n_postgres printenv POSTGRES_USER | tr -d '\r\n')"
docker exec -i n8n_postgres psql -U "$PG_USER" -d quant_ops -c "
SELECT id, to_char(ts AT TIME ZONE 'Asia/Shanghai','YYYY-MM-DD HH24:MI:SS') AS ts_cst,
       workflow_id, actor, defense_line, model_id,
       length(input_snapshot::text) AS in_len,
       length(reasoning_text) AS cot_len,
       length(output_text) AS out_len,
       veto_flag, hitl_status,
       left(prev_hash,8) || '->' || left(record_hash,8) AS hash_link
FROM agent_decision_log
ORDER BY id DESC
LIMIT 10;
"
docker exec -i n8n_postgres psql -U "$PG_USER" -d quant_ops -c "SELECT * FROM verify_agent_decision_log_chain();"
```

**验收标准**：
- `WF-06` 一次调用落库 **4 条**记录（`validator`/`risk`/`compliance`/`cio-advisor`），共享同一个 `trace_id`，`in_len > 0`、`out_len > 0`、`hash_link` 首尾相连；
- `WF-09` 完成消费后落库 **1 条** `researcher` 记录（`model_id` 为 `Qwen4-35B-A3B-4bit` 或网关回传名）；
- `verify_agent_decision_log_chain()` 返回 **0 rows**（全链无断链）。

---

## 五、Task 3：一键运行自动化 AAIA 7 域审计器（在 NUC 执行）

```bash
set -euo pipefail
cd ~/docker/p3_5_aaia_blackbox
python3 03_aaia_audit_runner.py --days 30 --out-dir ./audit_reports
ls -lh ./audit_reports/
```

**验收标准**：
- 终端输出 `Critical=0` 且 `验签=N/N`；
- 生成 `AAIA_Audit_Report_<时间戳>.md` 与同名 `.json`。

---

## 六、Task 5：人类决策问询与全链路溯源演练（在 NUC 执行）

当人类 CIO 想问“**为什么这个策略/任务会做出这个决策？具体什么时间、由哪个角色基于什么信息判断的？**”时，直接运行：

### 6.1 按策略 ID 溯源全生命周期（G0 → OOS → WF-06 四席 → 人类 CIO）

```bash
set -euo pipefail
cd ~/docker/p3_5_aaia_blackbox
PG_USER="$(docker exec n8n_postgres printenv POSTGRES_USER | tr -d '\r\n')"
SID="$(docker exec -i n8n_postgres psql -U "$PG_USER" -d quant_ops -t -A -c "SELECT ref_id FROM agent_decision_log WHERE workflow_id='WF-06' ORDER BY id DESC LIMIT 1;")"
python3 04_explain_decision.py --strategy-id "${SID}" --out-dir ./decision_dossiers
```

### 6.2 按 Mac 研究任务 ID 溯源

```bash
set -euo pipefail
cd ~/docker/p3_5_aaia_blackbox
python3 04_explain_decision.py --workflow WF-09 --latest 3 --out-dir ./decision_dossiers
```

### 6.3 按日期/角色回溯日报或宏观禁交决策

```bash
set -euo pipefail
cd ~/docker/p3_5_aaia_blackbox
python3 04_explain_decision.py --date "$(date +%Y-%m-%d)" --out-dir ./decision_dossiers
```

### 6.4 人类 CIO 终审签字示例（如需记录人工批示）

```bash
set -euo pipefail
cd ~/docker/p3_5_aaia_blackbox
python3 02_record_cio_signoff.py \
  --strategy-id "<策略ID>" \
  --decision reject \
  --reason "认同二防风控否决意见，待补充滑点敏感性压力测试后重审"
```

> [!TIP]
> 若需将生成的 `audit_reports/*.md` 或 `decision_dossiers/*.md` 拉回本地归档（已纳入 `.gitignore`，不会污染 Git 仓库），在 Mac 终端执行：
> `rsync -avz spooner@100.75.93.73:~/docker/p3_5_aaia_blackbox/audit_reports/ "/Users/spooner/Documents/Develop/Global_Quant_Team/p3_5_aaia_blackbox/audit_reports/"`
> `rsync -avz spooner@100.75.93.73:~/docker/p3_5_aaia_blackbox/decision_dossiers/ "/Users/spooner/Documents/Develop/Global_Quant_Team/p3_5_aaia_blackbox/decision_dossiers/"`
