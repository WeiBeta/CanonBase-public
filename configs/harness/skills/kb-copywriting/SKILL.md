---
name: kb-copywriting
description: 基于 CanonBase MCP 的五步知识库写作与出稿防泄密硬检流程。起草任何面向客户、合作方或普通员工的文案、SOP、标书与说明时加载。
---

# CanonBase 知识库写作与机械防泄密规范

## 标准五步作业流

1. **热启动取全局导读**：先调用 `get_index_brief` 获取预算受控的总索引，禁止盲目拉取全库正文。
2. **按需取数与全文**：
   - 查具体条款或政策：`search_knowledge` → `get_section` / `assemble_document`；
   - 引用任何数字或费率：必调 `query_params`，严格核对作用域 `scope` 与对外安全表述 `fallback_wording`，**严禁凭印象背数字**；
   - 遇到 `🔒 STUB` 占位文档或已脱敏片段：**严禁脑补或推测被遮蔽细节**，如业务确需确认，提示用户向有权限角色升级核实。
3. **检查反纠偏台账**：改写关键表述前调用 `get_decisions`（如有权限），防止误把「有意为之的保守措辞」当成笔误改坏。
4. **成稿自检与机械硬门禁（强制）**：
   - 输出最终稿件前，**必须调用 `lint_outgoing_draft(text=<成稿全文>, audience="public"|"staff_ops"|"partner")`**；
   - 若返回 `passed=false`（`blocker_count > 0`），按每条违规的 `line`、`message`、`suggestion` 逐条修改并重新调用，直至 **`passed=true` 且 `blocker_count == 0`** 方可交付。
5. **只读边界与提案回写**：
   - 只读角色如发现口径缺口或过时信息，不得绕过权限改库；整理冲突点与建议，转交管理员审核落库。
