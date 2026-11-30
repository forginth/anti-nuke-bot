# AEGIS ▚ SEC-GRID v3

Discord security bot: anti-nuke, raid guard, automod, moderation, logging.

## Run
```
pip install -r requirements.txt
cp .env.example .env      # set DISCORD_TOKEN
python main.py
```
Enable **Server Members** and **Message Content** intents in the developer portal. Invite with Administrator, or at least: View Audit Log, Ban, Kick, Manage Roles/Channels/Webhooks/Guild, Moderate Members. Put the bot's role at the top, then run `/antinuke health`.
Existing `data/aegis.db` files are used as-is (new `meta` table is added; nothing is dropped).

## How the grid works
- Reads audit entries from the **gateway** (`on_audit_log_entry_create`) — no polling, no actor guessing.
- Trips when an untrusted actor reaches a vector's weighted threshold, punishes (ban → kick → timeout → strip roles fallback), then **rolls back every victim in the window**, and instantly reverts anything else that actor does while contained.
- Deleted channels/roles come back with their permission overwrites, category and position from a live structure cache. Rebuilt roles never regain admin/ban/kick/manage-* permissions; role membership is not re-granted.
- Trust: L1 immune · L2 admin · L3 roster control · L4 owner (only the owner grants L3).

## Dev
`pip install -r requirements-dev.txt && pytest -q && ruff check .`
