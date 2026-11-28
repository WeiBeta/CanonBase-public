# 不可变快照与基准备份规范（`backups/`）

本目录用于存放 CanonBase 数据库不可变快照（由 `canonbase backup create` 通过 SQLite Online Backup API 导出）。

## 管理红线

1. **只增不改（不可变性）**：历史备份一经生成不得原地覆盖或编辑；每次备份均使用独立时间戳目录。
2. **强制完整性校验**：每次快照自动附带 `manifest.sha256` 与 `snapshot.json`，可通过 `canonbase backup verify --snapshot <dir>` 在隔离临时目录复核哈希、外键与 `PRAGMA integrity_check`。
3. **Git 忽略保护**：根目录 `.gitignore` 已忽略 `backups/*`（仅保留本说明与 `.gitkeep`），严禁将真实快照提交至代码仓库。
4. **命名格式**：`<YYYYMMDD-HHMMSS>-<project_id>-<trigger>/`（例如 `20261128-113000-demo-daily/`）。
