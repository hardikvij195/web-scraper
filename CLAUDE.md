# web-scraper

Python 3.13 + Playwright Google Maps lead scraper + httpx website enricher — the engine behind the
CRM's Lead Finder. Usage: `README.md`. Second device (Mac agent, device-targeted runs): `MAC-SETUP.md`.
Open work: `tasks.md` (W-numbers). CRM half: `../hvt-ai-crm-live/tasks.md`.

**Before EVERY push:** `python scripts/bump-version.py` (`VERSION`; the CRM flags agents on an older one).

## Layout

```
webscraper/
  cli.py        typer: scrape | enrich | export | run | jobs | stats | serve | agent | doctor
  server.py     FastAPI local UI :8765 + Worker
  agent.py      cloud agent: claims CRM jobs, mirrors into local jobs (jobs.cloud_id), syncs results
  lanes.py      discovery / enrichment / WhatsApp lanes (concurrent)
  maps.py       Playwright: collector tab (tiles search -> job_links + stub places) + opener tab (place panels)
  enrich.py     fetch ladder httpx -> curl_cffi (impersonate) -> browser (-> camoufox); CF wall classify/click
  proxies.py    ProxyPool (ENRICH_PROXIES, quarantine / re-admit)
  extractors.py pure parsing (the tested part)
  store.py      sqlite3: jobs, places, job_links, wa_checks; _migrate(); exports
  wa_verify.py  WhatsApp Web check per number, account rotation
  pause.py      W220: machine-wide pause on disk + what the agent is doing (floating button)
  floating.py   W220: starts the floating button, reports it in the self-check
  healthcheck.py  `python -m webscraper doctor`
  chrome_args.py  W169: the shared lean Chrome flag list (`lean_args(kind)` / `merge_args`) for every launch
vercel-app/     Lead Finder Cloud SaaS (web-scraper-leads.vercel.app), own Supabase gfgkcnjxvxlusplwmvae
scripts/        bump-version.py, regress-sites.py, install-agent.{sh,ps1} (the CRM "Install agent" button)
data/           gitignored: leads.db, browser profiles, exports
```

## Rules

- Slow by default (`SCRAPE_DELAY_SEC=6`). Discovery = exactly two Chrome tabs (collector + opener), each
  with its own profile, Playwright instance and `Store`. W217 (CRM T1814): up to `maps_slots()` Maps jobs at once
  (CRM `maps_slots__<device>`, default 2, clamp 1..4) — a 2nd+ only with headroom (RAM >= 3 GB free or < 75 % used AND
  CPU < 75 %, `server.maps_headroom`), each on its own profile pair (`browser-profile[-N]`, `browser-profile-open[-N]`).
- Collector never calls the lane's `should_stop` / `wait_if_paused` / `on_event` (bound to the lane
  thread's sqlite connection): reads `stop_ev` / `pause_ev`, pushes events to a queue. Commit the stub
  `places` row BEFORE its `job_links` row.
- **Stub -> fill:** stub `detail_status='pending'`; `upsert_place` COALESCEs every column and sets `done`.
  Outside radius -> `far` (never DELETE; `agent._flat()` sends `_delete` to the CRM). "Real place" queries
  keep `COALESCE(detail_status,'done')='done'`.
- **Lanes: the `places` table is the queue.** Each lane owns its own `Store` and writes disjoint columns
  (`disc_*` / `enr_*` / `wa_*`). Never let two lanes write one column. `max_minutes` caps discovery only.
  End every lane via `Store.lane_end(job_id, lane, reason)` with a real reason.
- **WhatsApp is per NUMBER (`wa_checks`).** Candidates: `wa_link` > Maps phone > `site_phones`, deduped on
  digits. `record_wa_check` re-derives `wa_verified` (any yes -> yes, all no -> no, else unknown),
  `whatsapp_number`, `wa_numbers`. Unknown re-offered once; settled at `checks >= 2` (CRM uses the same).
  Never assume a WhatsApp; numbers stored `+E.164`.
- **WhatsApp account flags (W171):** `needs_relink` ONLY on proof — a probe that rendered the QR / link-device
  screen (`account_status` -> `logged_out`). Zero-verdict sync episodes bench the account `sync_stuck` instead
  (out of rotation, re-probed every 5 min, self-check label `STUCK SYNCING`, never an owner to-do). The CRM
  parses the label: a benched label must contain neither `linked` (nor `unlinked`) nor `NEEDS RELINK`.
- **Chrome profiles are ours to kill** (T397): `Relauncher(profile_dir=)` evicts the holder,
  `close_blank_pages`, `mark_profile_clean` + `RESTORE_BUBBLE_ARGS`. Crash recovery = `browser_recovery`.
  W120: Maps contexts are recycled every N places/tiles (`Relauncher.recycle`) because a long-lived
  tab grows past 1 GB. W180: `Page.goto: Page crashed` (renderer death, MAC under RAM pressure) is NOT
  `is_closed()` — `maps.PageCrashes` closes the dead tab, opens a new one in the same context and retries
  the same place/tile once; the context is recycled after `MAPS_CRASH_RELAUNCH_AFTER` crashes and the lane
  fails only after `MAPS_CRASH_MAX` crashes in a row. A crashed place is never `skipped` on its first crash.
  W181b: the per-device diet switches (`<FLAG>__<DEVICE>`) resolve the device via `HVT_AGENT_DEVICE` (exported
  by `agent.py`) > `data/device_name` > the lazy `webscraper.agent` import (import failure = one WARNING, never
  silent); every Chrome launch logs the decision with its inputs (`[device= per-device= generic=]`).
  W183: `browser_recovery.reap_strays()` (agent start + after every job) and `scripts/agent-autostart.vbs`
  kill Playwright node drivers / Chromes on this checkout's `data/` profiles that no live `python -m webscraper`
  owns — matched on this root's path only, never the user's own Chrome.
- New field -> `Place`, `PLACE_COLS`, `SCHEMA`, `_migrate()`, `EXPORT_COLS`. Parsing in `extractors.py`
  with a test; Playwright only in `maps.py`.
- Every scraper change is measured with `python scripts/regress-sites.py` against `docs/test-sites.md`.
  `enrich_error` vocab: `tls` / `reset` / `refused` / `cf_deny` (static IP deny, not escalated) /
  `cf_non_interactive` / `cf_managed` / `cf_interactive` / `cf_embedded` / `blocked` / `http_403@<proxy>`.

## Facts

- Headless Chromium gets Google's lite panel: no review count, no price range. Headed = full layout.
- Stable hooks: `div[role="feed"] a[href*="/maps/place/"]`, `button[data-item-id="address"|"oloc"|^"phone:tel:"]`,
  `a[data-item-id="authority"]`, URL `!3d<lat>!4d<lng>`, `!19s<place_id>`.
- One crawl per website domain, per-host cap 2. Radius centre = median of first ~30 results' coords;
  one search caps ~120, so: circle <= 16 km = one whole-circle tile, > 16 km = radius/8 grid; a keyword
  whose feed comes back full is re-searched on four half-size child tiles (W50 / W119).
- Windows console is cp1252 — keep `→` out of typer help strings.

## Env (all optional)

| Var | Default | Effect |
|---|---|---|
| `<PROVIDER>_API_KEY_2..n` | — | extra AI keys per provider, pushed from the CRM registry; local `.env` wins |
| `WA_WINDOW[__<DEVICE>]` | `visible` | WhatsApp Chrome: `visible` / `hidden` / `headless` |
| `WA_DAILY_CAP` | `0` | 0 = unlimited (user directive) |
| `WA_RELAUNCH_EVERY_NUMBERS` | `150` | W131: recycle an account's WhatsApp Chrome after N checks; 0 = never |
| `ENRICH_TLS_IMPERSONATE` / `_ROTATION` | `true` / `chrome` | curl_cffi tier + identity list |
| `ENRICH_BROWSER_FALLBACK` / `_HEADLESS` / `_REAL_CHROME` | `true` | browser tier |
| `ENRICH_PROXIES` (supersedes `ENRICH_PROXY`) | — | proxy pool; `_FIRST`, `_MAX_FAILURES` (3), `_COOLDOWN_SEC` (300) |
| `ENRICH_CF_CLICK` | `1` | click Turnstile (user directive: on) |
| `ENRICH_BROWSER_CAMOUFOX` | `0` | Camoufox last tier |
| `ENRICH_BROWSER_IDLE_SEC` | `300` | close idle fallback Chrome (W120, `browser_fetch.py`) |
| `MAP_GRID` / `MAP_CELL_FRESH_DAYS` / `MAP_EMPTY_PRUNE` / `MAP_KW_NOVELTY_WINDOW` / `_MIN_PCT` / `MAP_STOP_AFTER_EMPTY_CELLS` / `MAP_LOW_DENSITY_FOUND` / `MAP_SHARD_MIN_SEARCHES` / `_BATCH` / `_LEASE_MIN` / `MAP_SHARD_HELP` | `1` / `30` / `1` / `8` / `2` / `12` / `5` / `200` / `3` / `30` / `0` | W218 (CRM T1816): circles > 16 km snap to the global grid (`grid.py`); CRM ledger `lead_gen_map_cells` skips squares searched within N days on unique_new jobs; empty-square / keyword-novelty / early-stop pruning; job squares sharded via `lead_gen_job_cells`; `MAP_SHARD_HELP=1` lets an idle Maps tab help another machine's job. Details `imp_files/T1816_MAPS_GRID.md` |
| `MAPS_RELAUNCH_EVERY_PLACES` / `_TILES` | `40` / `20` | planned Maps context relaunch (W120); 0 = off |
| `WA_RELAUNCH__<DEVICE>` / `MAPS_RELAUNCH__<DEVICE>` / `ENRICH_IDLE__<DEVICE>` | — | T793: per-machine overrides of the three knobs above, pushed from the CRM and refreshed live |
| `MAX_INFLIGHT_JOBS` | `8` | W144: CRASH GUARD only (clamp 1..12) — never a scheduling knob. Jobs start per LANE: Maps = 1 tab, enrichment = `enrich_slots()`, WhatsApp = `wa_slots()` + a usable account (`server.may_start_job` / `job_next_lane`) |
| `MAPS_SLOTS[__<DEVICE>]` | `2` | W217 (CRM T1814): most Maps (discovery) jobs at once, clamp 1..4; CRM `maps_slots__<device>` refreshed live. A 2nd+ starts only with headroom (`MAPS_HEADROOM_FREE_MB` 3072 or `MAPS_HEADROOM_USED_PCT` 75, AND `MAPS_HEADROOM_CPU_PCT` 75; unknown = no); never above the crash guard. `1` = pre-W217 |
| `MAX_INFLIGHT__<DEVICE>` | — | per-machine override of `MAX_INFLIGHT_JOBS` (W128, CRM `lead_gen_settings` Systems setting); read live, refreshed from cloud every 300s |
| `WA_NO_SESSION_GIVE_UP_SEC` | `900` | W144 (CRM T1024): a WhatsApp lane with no linked account waits this long for a relink (W110), then ends `wa_no_session` so the job ends `incomplete` and the CRM moves its WhatsApp pass to a machine with a session; 0 = wait for ever |
| `LANE_SLOTS_ENRICHMENT` | `2` | local override of jobs whose enrichment lane may run concurrently (W122 `StageGate`); W135: CRM `enrich_slots__<device>` (clamp 1..3) is the normal knob, refreshed live. W200: honoured under the W153 one-job-per-lane rule too (default 1 there) — the W153/W155/W167 park / release / claimed checks allow that many enrichment jobs; Maps + WhatsApp stay 1 job per lane; W129/W151 RAM guards unchanged |
| `LANE_SLOTS_WHATSAPP` | `_wa_parallel()` | local override of concurrent WhatsApp lanes; W135: CRM `wa_slots__<device>` (>=1). Lanes yield a slot every 20 businesses / 25 numbers / 5 min when another job waits (round-robin); W136: an idle lane releases its slot |
| `MEMORY_START_MAX_PCT` | `85` (`75` on <= 8.5 GB RAM) | W129: Worker won't start a NEW job at/above this RAM used% (jobs already running keep going). W183: the default drops to 75 on <= 8.5 GB machines (ASUS / MI / MAC); an explicit env / cloud value still wins |
| `MEMORY_SHED_PCT` | `90` | W151/W183: RAM >= this for 2 min while jobs run -> first recycle the Maps browsers (`browser_recovery.request_recycle`), 2 min later still high -> park the NEWEST running job (`parked by the memory guard: RAM ≥90 % on <device> (W183)`, CRM re-queues it); one action per 2 min, never the last running job |
| `CHROME_JOB_MEM_MB[__<DEVICE>]` | max(1200, 30 % of RAM) | W183 (Windows only): every Chrome tree (Maps, WhatsApp, enrichment fallback) goes into a Job Object with this committed-memory cap (`job_objects.py`, ctypes); over the cap Chrome dies and the normal crash/relaunch path brings it back (log `Chrome hit its RAM cap (N MB) — relaunching`). No kill-on-close (an agent crash must not kill WhatsApp mid-sync). 0 = off; refreshed with the cloud config |
| `WA_RESYNC_LONG_WAIT_SEC` | `900` | W143: episode-3 re-sync recovery — kill the profile's Chrome + lock files, relaunch, wait ONE sync this long; episode 4 flags the account `needs_relink` |
| `WA_RECYCLE_MEM_PCT[__<DEVICE>]` | `60` | W195 (Windows): a count-due W131 recycle is deferred while the account's Chrome job object peaked below this % of its W183 cap (hard ceiling 4 x N); 0 = recycle on count only |
| `WA_RECYCLE_MEM_MB[__<DEVICE>]` | `1500` | W196 (T1388, non-Windows e.g. MAC): the W195 deferral measures the account's Chrome tree RSS (`ps`) against this cap — a count-due recycle waits while RSS < `WA_RECYCLE_MEM_PCT` of it (ceiling 4 x N); 0 = off. The live WhatsApp lane also keeps its browsers open across 25-number batches (closed on idle / pause / yield / lane end) |
| `WA_REVERIFY_UNKNOWN[__<DEVICE>]` | `1` | W199 (CRM T1393, owner: "first check the never checked whatsapp numbers always"): a re-verify checks never-checked (NULL) numbers first, 'unknown' ones after; `0` = skip 'unknown' entirely (left for a later run) |
| `WA_NUMBER_DAILY_CAP` / `_LEASE_MIN` / `_LOGOUT_REST_H` / `_BLOCKLIST` | `1500` / `20` / `36` / `9773603818` | W216 (CRM T1580, OnePlus banned 2026-11-16): enforced in the CRM RPC `wa_number_take` for every number — per-IST-day cap across machines; one machine per number (holder device keeps it while it took a block within the lease, others drop it from rotation and retry); a `logged_out` drop -> `wa_number_logout` rests the number on every machine (no W152 re-probe; self-check shows `resting after WhatsApp logout until <IST>`); blocklisted numbers are refused and `wa_login` refuses them. Refusal reason drives the log/self-check text (`wa_budget.py`) |
| `WA_LONG_PAUSE_EVERY` / `WA_LONG_PAUSE_MIN` / `WA_IDLE_ACTIVITY` | `40-80` / `2-6` / `1` | W216: per session, a random 2-6 min pause after every 40-80 checks, and every 30-60 min open 1-3 existing chats, scroll, stay 10-40 s, go back (`wa_budget.Pacer`, read-only, never sends; any error = skip). `0` = off. WhatsApp machines' `wa_delay__` = `16-30` |
| `WA_KEEP_OPEN_IDLE_MIN[__<DEVICE>]` | `10` | W200 (CRM T1440, v2.7.4): ONE pooled `WaWorker` per account for the whole agent (`wa_verify.POOL`) — re-verify slices and the live lane run on it, a job end only RELEASES it, so the next WhatsApp job reuses the synced page (PC 26 Oct: every 10–400-number job re-launched both Chromes + up to 360 s sync). Closed after this many idle minutes, at once while RAM is high for WhatsApp (W162 gate), on a CRM account command / login / status probe of that account; 0 = close at the job boundary (pre-W200). Recycle / QR / logged-out checks unchanged (run every batch) |
| `ENRICH_CONCURRENCY[__<DEVICE>]` | `5` | W200 (CRM T1440): parallel websites inside one enrichment job; CRM `enrich_concurrency__<device>` read live (clamp 1..20); the lane's batch grows to max(10, concurrency) |
| `WA_RECYCLE_BACKOFF_CHECKS` | `400` | W143: after a boot whose sync took > 60 s, hold the W131 recycle for this many checks (heavy-history account); 0 = off |
| `AGENT_LOOP_WATCHDOG_SEC` | `600` | W142: no CRM heartbeat for this long (and not just offline) -> flag jobs, kill our Chromes, `os._exit(3)`; the supervisor loop relaunches. 0 = off |
| `CHROME_LEAN_ARGS` | `1` | W169 (CRM T1047): Chrome RAM diet on every launch (`chrome_args.lean_args`: no site-per-process / IsolateOrigins / BackForwardCache, `--renderer-process-limit=2`, no sync / component update / background networking, V8 heap cap). `0` = stock args. W181: per-device form `CHROME_LEAN_ARGS__<DEVICE>` supported (wins over the generic; CRM `lead_gen_settings` key `chrome_lean_args__<device>`) |
| `CHROME_JS_HEAP_MB[__MAPS/__WA/__ENRICH][__<DEVICE>]` | `256` / `1536` (wa) | W169: `--js-flags=--max-old-space-size`; 0 = no cap. W197 (T1388): WhatsApp 512 -> 1536 (big business accounts OOM'd the renderer); `CHROME_JS_HEAP_MB__WA__<DEVICE>` wins; a crashed WhatsApp tab logs `WhatsApp tab crashed (out of memory?)` and is relaunched |
| `MAPS_BLOCK_ASSETS` | `1` | W169: Maps tabs abort image / media / font requests by resource type (CSS kept); `0` = load everything. W181: per-device form `MAPS_BLOCK_ASSETS__<DEVICE>` supported (wins over the generic) |
| `MAPS_RELAUNCH_LOWMEM_DIVISOR` | `2` | W169: on <= 8.5 GB total RAM the W120 DEFAULT cadences are divided by this (40->20 places, 20->10 tiles); an explicit `MAPS_RELAUNCH*` is never touched |
| `WA_LOWMEM_HIDDEN_PCT` | `85` | W169: a `visible` WhatsApp window opens `hidden` (off-screen + minimised real Chrome) when RAM used% is at/above this at open time; never promoted to headless; 0 = off |
| `WA_REPROBE_FORCE_MIN` | `20` | W170: the W152 relink re-probe skips while RAM >= `WA_HOLD_MEM_PCT` (88 %, the WhatsApp lane's own W162 gate — no longer the 80 % enrichment gate); a flag deferred this many minutes is probed anyway, once, so it can never stay stuck (MI 2026-10-07); 0 = never force |
| `WA_OFF[__<DEVICE>]` | `0` | W184 (CRM `wa_off__<device>`, refreshed live): truthy = this machine never launches a WhatsApp Chrome (verify / probe / re-verify / W152 re-probe / recovery), `capacity()` reports `wa_free: false` + `wa_off: true`, the self-check label drops `linked`, and a job's WhatsApp lane waits for its other lanes then ends `wa_no_session` (CRM wa failover). `wa_login` still opens (warning). Per-device wins over the generic |
| `MAPS_CRASH_MAX` | `5` | W180: Maps page crashes IN A ROW (no place/tile opened in between) after which the discovery lane fails as before (`lane failed: Page.goto: Page crashed`); below that the dead tab is replaced and the same place/tile retried once |
| `MAPS_CRASH_RELAUNCH_AFTER` | `3` | W180: page crashes since the last relaunch after which the whole Maps context is recycled (W120 path) instead of just the tab — a crashing renderer usually means the context is unhealthy |

## Lead Finder Cloud (vercel-app)

Own Supabase `gfgkcnjxvxlusplwmvae` (NOT the CRM's). Admin creates members; RLS owner-or-admin; API uses
service role. Verified lead = enriched AND (phone OR email) — only those debit credits (`debit_credits`
RPC) and fire the member's HMAC webhook. Pack prices live server-side in `api/_db.PACKS`. Razorpay / PayU
env not set yet -> payments 503. Deploy: `cd vercel-app && npx vercel deploy --prod --yes`.

## Rolling out a new agent version (T1011, 2026-10-03)

The CRM `update` command is DEFERRED (W100) until the worker is idle (`current_job is None`). With
`max_inflight__<device>` > 1 and a deep queue the worker never idles — on 2026-10-03 the awaited job on
DELL had finished and the machine still ran 2.1.8 an hour later. What works, per machine, ~2 min:
`stop` command + `lead_gen_agents.enabled = false` (the park stops the lanes; re-queue its running rows
on the same `target_agent`) → the parked loop runs the deferred update and restarts → `start` command +
`enabled = true`. After the restart the agent may report the parked jobs as `stopped` (CRM row stays
`running`, no `alive` block) — re-queue those; the CRM auto-heal picks them up anyway after 30 min.
W137 todo: drain mode (stop claiming while an update is parked) and resume parked jobs after a restart.

## Machine roles (CRM T1761, owner 2026-12-03)

Every machine (PC, MAC, ASUS, DELL, MI) = Maps + Websites only. WhatsApp is off everywhere: CRM `lead_gen_settings`
`wa_off` = 1 and `wa_off__<device>` = 1 (`WA_OFF`, W184, refreshed live within 300 s), no WhatsApp Web account is kept on any
machine (`wa_delete` per account), and the CRM forces `do_wa_verify = false` on every job and creates no WhatsApp follow-up
(details: `hvt-ai-crm-live/docs/modules.md`). Back on = both keys to 0 + `wa_login` per account.

## Floating stop / start button (Windows + Mac, CRM T1826 / T1843)

`scripts/floating-control/`: Windows = `FloatingControl.cs` + committed `FloatingControl.exe` (`build.ps1`, C# 5 only;
rebuild + commit the exe after every `.cs` change), Mac = `floating_mac.py` (PyObjC, all logic in `Control`, tested on
any OS). Same behaviour, change both. GREEN = jobs run, AMBER = stopping, RED = stopped, GREY = CRM or agent not
reachable. Click -> "Stop / Start all jobs on <device>", "Refresh now", "Hide until next login", "Exit".

- **The pause is a file (W220, `webscraper/pause.py`): `data/agent.paused`.** The click writes it first, so it works
  offline and survives a watchdog restart and a reboot; every lane reads it (`lanes.paused_lanes`). A pause made in the
  CRM (`lane_pause__<device>` with maps + websites) is mirrored into it. `synced: false` = the CRM was not reached yet;
  button and agent retry. Never delete the file by hand while the CRM still says paused (it comes back).
- **Paused = no work AND no browser.** Maps: both tabs close, a tile cut mid-scroll is redone, a place not opened yet
  stays unopened; websites: sites in hand get `STOP_GRACE_SEC` (8 s), the rest stay `pending`. Maps time limit does not run.
- **The colour is what the agent really does:** `data/agent.state.json` (every 2 s) `working` = lanes working + open
  browsers; red only at 0. Any new browser must go through `Relauncher(profile_dir=)` or it is not counted.
- While paused nothing may fail a waiting job: `_fail_unstarted` and the lane-busy release skip it (before W220 a paused
  machine that restarted failed its jobs after 5 min and restarted itself again and again).
- CRM side: edge function `lead-finder-agent` actions `self_pause` / `self_resume` / `self_state` (token's own machine
  only; no job row touched). `self_pause` = `enabled=false` + `lane_pause__<device>` = `maps,websites,whatsapp`, previous
  value in `lane_pause_saved__<device>`; `self_resume` puts it back, `whatsapp` always stays paused.
- Started by the agent (`webscraper/floating.py` `ensure()`, `FLOATING_BUTTON=0` = off): a changed button replaces the
  running one at every agent start; Windows runs a copy in `data\`. Self-check `floating_button` (CRM Setup tab) says
  whether it is on the screen and what it shows. Log `data/floating-control.log`.

## Stage slots (W122 / W135 / W136 / W144)

W144: there is NO job cap. The Worker starts a queued job when the lane it needs FIRST (`job_next_lane`:
discovery > enrichment with websites pending > WhatsApp with numbers pending) has a free slot right now
(`StageGate.free()` minus promised starts; WhatsApp also needs a usable account). `capacity()` reports
`maps_free` / `enrich_free` / `wa_free` + `lane_slots` and the CRM offers one job per idle lane.
`max_inflight_jobs()` (default 8) is only the crash guard.

`enrichment` and `whatsapp` are `StageGate`s shared by every job in the process (slots from the CRM
`enrich_slots__` / `wa_slots__`). A lane holds a slot ONLY while it has a batch in hand: idle waits (empty
queue with the feeder still running, enrichment's "WhatsApp first" wait, WhatsApp login / relink waits)
call `_slot_idle()` and the lane re-queues with `_slot_resume()` when work shows up (W136, T1015 — DELL
deadlocked 21 h on two idle holders). Never add a wait inside `work()` that keeps the slot.
W137: a WhatsApp Web session stuck on its sync splash benches the account after 3 non-answers (nothing
recorded), the lane parks 5 min at a time; W143: per-ACCOUNT ladder — episode 3 browser recovery + one long
sync wait, episode 4 `needs_relink` (self-check shows NEEDS RELINK, `wa_login` clears it). The CRM judges a
machine by WORK done (`lead_gen_frozen_machines`: counters + useful output), never by log/row activity.
W138: lanes of different jobs run together — the Worker starts a lane-only job (re-enrich / WhatsApp-only)
while another job's Maps runs (`job_needs_discovery`, `capacity().lanes_free`, Edge Function offers only
no-Maps jobs then), and websites crawl alongside Maps / WhatsApp whenever nobody else is queued for the
websites slot (W76 is a priority, not a block). Machine-wide concurrency is still bounded by the slots.

- W173 (T1046 root cause, 2026-10-07): agents never relaunch after an UNATTENDED reboot because the 'HVT Lead Finder Agent' task is AtLogOn/interactive (Chrome needs a desktop) and auto-logon is off → `scripts/enable-autologon.ps1` once per laptop (Sysinternals Autologon, LSA secret). Not a code bug.
- W175 (2026-10-07): DELL OFFLINE 16:40-16:59 = the laptop SUSPENDED (agent log: 'asleep/suspended for ~417s', DNS unreachable) despite W149 keep-awake (idle timer only; lid/battery/hibernate policies win) -> `scripts/set-agent-power.ps1` once per laptop. Not a code bug.
- W177 (2026-10-07): `healthcheck.reboot_survival` (Windows; optional) reports auto-logon (winreg), the agent task, sleep / hibernate AC+DC and the lid action from `powercfg` — read-only, so the CRM Setup tab shows whether W173/W175 were actually applied (the owner ran both scripts un-elevated on DELL/ASUS). Non-Windows = `n/a`.
- W178 (2026-10-07): `update` / `restart` commands restart UNCONDITIONALLY — `_do_update` / `_do_restart` ack via `_ack_command_done` (one retry after `ACK_RETRY_SEC`=5 s, never raises) inside `try/finally: _exit_for_restart(cloud)`. DELL 11:51Z: pull landed 2.4.9 on disk, the `command_done` POST died on a DNS blip, the exception skipped `os._exit` → 20 min on stale code + `cmd update/running` in the CRM. Deferred-while-a-job-runs logic (W100) untouched.

