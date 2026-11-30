# 3.0.0 — rewrite

## Bugs fixed (from v2)
- Anti-nuke attribution crashed on discord.py 2.7: code read `entry.target_id`, which `AuditLogEntry` does not have → no attacker was ever identified.
- Rollback restored only the channel that tripped the limit; the rest of the wave stayed deleted. Overwrites/categories were lost.
- Rolled-back roles could be re-created with Administrator.
- Concurrent events could ban/punish the same actor repeatedly; case numbers could collide.
- Lock/unlock reset permissions to a guess instead of the previous state.
- Config edits could race and overwrite each other.
- Error handler missed `CommandInvokeError`-wrapped failures.
- `/role add|remove` checked only the bot's rank, so a moderator with Manage Roles could grant/strip roles above their own. Now rank-checked against the invoker (as ban/kick/timeout already were).

## Changed
- `/lockdown`+`/release` → `/lock`+`/unlock`; `/antinuke logs`/`joinlogs` → `/logs set|clear|view`.
- Command sync is hash-gated (no sync on every start).
- Not rebuilt: partner manager (`pm_*` tables are left untouched in the DB).
