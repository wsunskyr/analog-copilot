---
name: design-revision-safety
description: Design mutations create traceable revisions, respect .cdslck state, and never overwrite, discard, or roll back artifacts silently.
patterns: [overwrite, replace, revert, rollback, roll back, delete, cdslck, lock, 覆盖, 回滚, 删除, 替换, 锁]
---

Never discard or silently overwrite an existing design revision. Check `eda_state_card` for active `.cdslck` locks, current `run_id`, and saved revision SHAs before issuing any mutating tool call. When reverting to an earlier state, read the earlier revision explicitly and save it forward as a new revision so full provenance is preserved.

Before executing any destructive action (deleting cellviews, discarding unsaved edits, or overriding a live lock), state the exact target revision or artifact affected and obtain explicit confirmation in `interactive` mode (or use isolated side-by-side drafts in `autonomous` mode per `analog-copilot://runtime/policy`).
