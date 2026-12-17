# 三级存储自动备份部署手册（NUC 4TB + 群晖 NAS）

> **架构原则**：NUC 系统盘跑热库 → NUC **4TB** 存 14 天日备与周归档（带 `mountpoint` 防写爆系统盘校验）→ **群晖 NAS** 通过只增不删 `rsync over SSH` 承接异机冷备与 Btrfs 快照防勒索。

---

## 第 1 步：确认 NUC 上的 4TB 硬盘已固定挂载在 `/mnt/toshiba`

在 NUC 终端验证 `/mnt/toshiba` 挂载与开机自动挂载（`/etc/fstab` 应使用 `UUID` + `nofail`）：
```bash
mountpoint -q /mnt/toshiba && echo "4TB 已挂载" || echo "未挂载!"
df -h /mnt/toshiba
```

---

## 第 2 步：在群晖 NAS 准备最小权限备份账号与目录（推荐）

1. 在群晖 DSM 创建一个专用共享文件夹（如 `/volume1/QuantArchive`），并在 **Snapshot Replication（快照复制）** 中为它开启**每日 Btrfs 不可变快照**。
2. 新建一个仅对该共享文件夹有读写权的受限用户（如 `quant_backup`），开启群晖 **控制面板 → 终端机和 SNMP → 启动 SSH**。
3. 在 NUC 生成专用 SSH 密钥并授权给群晖该用户（单向推送无需人工输密码）：
   ```bash
   sudo ssh-keygen -t ed25519 -N "" -f /root/.ssh/id_ed25519_nas
   sudo ssh-copy-id -i /root/.ssh/id_ed25519_nas.pub quant_backup@192.168.124.13
   ```
   *(注：群晖如果提示不允许 `ssh-copy-id`，手动把 `/root/.ssh/id_ed25519_nas.pub` 内容追加到群晖 `/var/services/homes/quant_backup/.ssh/authorized_keys` 且 `chmod 600` 即可。)*

---

## 第 3 步：安装定时备份服务并手动演练一次

将 `backup_archive/` 传到 NUC 后执行：
```bash
cd ~/docker/n8n/p2_n8n_workflows/backup_archive
sudo bash install_backup_timers.sh
```

1. 编辑配置填入实际的 4TB 挂载路径与群晖 IP：
   ```bash
   sudo nano /etc/quant-bridge/backup.env
   ```
2. **立即手动跑一次日备 + 周归档验证**：
   ```bash
   sudo /opt/quant-backup/daily_backup_4tb.sh
   sudo /opt/quant-backup/weekly_archive_nas.sh
   ```
3. **验收**：
   - 本地 4TB 盘的 `daily/postgres/`、`daily/gitea/`、`daily/audit/` 和 `weekly/` 下出现对应压缩文件（权限 `600`）；
   - 群晖 `/volume1/QuantArchive/weekly/` 内同步出现对应周归档包。


Backup Account: quant_backup
Password: :fXP%"