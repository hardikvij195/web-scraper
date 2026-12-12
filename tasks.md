# TASKS — numbered work log (web-scraper)

`[x]` done · `[~]` in progress · `[ ]` todo. Newest on top.

> **State 2026-08-25: W26 done (uncommitted)** — discovery is a collector + opener pair, WhatsApp checks every number; 117 tests pass. Earlier: **W0-W10 are all done** (W11 closed 2026-08-30 — SaaS columns added). Remote is `hardikvij195/web-scraper`, HEAD
> `a544ae7`, tree clean, 0 unpushed. Cross-repo backlog index:
> `../hvt-ai-crm-live/tasks.md` — the items below are the agent half of its **T136**
> (closed); the CRM half (UI, ETA display, job phases in the DB) lives there.
>
> Two known leftovers, neither blocking: `synced_upto` is **in-memory only**, so a restarted
> agent re-sends one job's rows once (absorbed by the `(job_id, place_key)` upsert, just
> wasteful), and the CRM UI does not refresh mid-job to show leads arriving.

---

- [x] **W169** `chrome_args.py` (new) / `maps.py` / `wa_verify.py` / `browser_fetch.py` (CRM T1047, 2026-10-07, VERSION 2.4.5) — Chrome RAM diet, owner question 'optimize the chrome windows for minimum RAM in all systems'. Defaults ON, every knob env-overridable. (1) `lean_args(kind)` on EVERY launch (Maps collector + opener, WhatsApp verify / login / probe / unlink, enrichment browser): `--disable-features=site-per-process,IsolateOrigins,TranslateUI,BackForwardCache --renderer-process-limit=2 --disable-dev-shm-usage --no-first-run --no-default-browser-check --disable-sync --disable-component-update --disable-extensions --metrics-recording-only --disable-background-networking --js-flags=--max-old-space-size=256` (512 for WhatsApp — heavy-history sync holds more live JS; `CHROME_JS_HEAP_MB[__KIND]`); the enrichment Chrome skips `--disable-component-update` / `--disable-extensions` (IGNORE_DEFAULT_ARGS strips them as Cloudflare tells); `merge_args` dedupes by flag name and unions `--disable-features`; never `--single-process` / `--no-sandbox`; `CHROME_LEAN_ARGS=0` = stock. (2) Maps tabs route `**/*` and abort image / media / font by RESOURCE TYPE (old URL regex kept as fallback; CSS stays), `MAPS_BLOCK_ASSETS=0` off, logged once per context. (3) <= 8.5 GB total RAM and no explicit cadence: W120 defaults halved (40->20 places, 20->10 tiles; `MAPS_RELAUNCH_LOWMEM_DIVISOR`). (4) a `visible` WhatsApp window opens `hidden` (off-screen + minimised real Chrome, never headless) at >= 85 % RAM used at open time (`WA_LOWMEM_HIDDEN_PCT`). Live probe on this PC (scratch profile, 3 Connaught Place cafe panels): identical name / phone / address / rating / reviews / website / coords / place_id with the diet; Chrome tree RSS 2060 MB -> 1689 MB (-18 %). `regress-sites.py` covers the enrichment ladder only, not Maps. Test file added (25); 466 green.
- [x] **W181b** `chrome_args.py` / `maps.py` / `agent.py` (2026-10-07, VERSION 2.5.2) — 2 - MAC still logged `Maps assets blocked: images/media/fonts (W169)` at 12:55:54Z / 13:00:21Z after `MAPS_BLOCK_ASSETS__2 - MAC=0` and `CHROME_LEAN_ARGS__2 - MAC=0` were `set from cloud` at 12:55:18Z: `chrome_args.device_upper()` resolved the device ONLY through `from webscraper.agent import DEVICE_NAME` inside a bare `except Exception: return ""`, so any import problem on the Mac silently fell back to the generic default `1`. Now `chrome_args.device_name()` resolves `HVT_AGENT_DEVICE` (env, exported by `agent.py` right after `DEVICE_NAME` is computed and again on a CRM `rename`) > `data/device_name` under `config.ROOT` > the lazy import (failure logged once at WARNING with the exception text). `flag_lookup()` / `flag_inputs()` expose the inputs; every launch logs them: `Maps assets blocked: images/media/fonts (W169) [device=%r per-device=%r generic=%r]` / `Maps assets NOT blocked (W181 switch off) [...]` (`maps.block_assets_decision()`) and `Chrome diet on for <kind> Chrome (W169) [...]` / `Chrome diet off for this device (W181) [...]` (`chrome_args.lean_args`). `tests/test_w181b_device_upper_sources.py` (4).
- [x] **W181** `chrome_args.py` / `maps.py` / `agent.py` (2026-10-07, VERSION 2.5.1) — the two W169 diet switches resolve per device like `MAPS_RELAUNCH`: `chrome_args.flag_enabled(name)` reads `<NAME>__<DEVICE UPPER>` > `<NAME>` > `1` for `CHROME_LEAN_ARGS` and `MAPS_BLOCK_ASSETS` (both added to `_CONFIG_REFRESH_PREFIXES`, applied at the next Chrome launch). MAC's Maps renderer crashes under the diet while the Windows laptops are fine, so the CRM `lead_gen_settings` can carry `chrome_lean_args__2 - MAC = 0` / `maps_block_assets__2 - MAC = 0` for MAC only. Tests in `tests/test_w180_maps_page_crash_recovery.py` (W181 section).
- [x] **W180** `maps.py` (2026-10-07, VERSION 2.5.1) — Maps lane survives Chrome page crashes. 2 - MAC 16:49-18:11 IST: 20 × `Page.goto: Page crashed` (renderer death, RAM 69-83 %); `is_closed()` is false for it, so W103 retried on the SAME dead page, skipped the place and failed the lane after five in a row (#22571 at 341/729, #22574 at 175/546). Now `is_page_crashed()` + `PageCrashes` (one per Relauncher, collector and opener): close the dead tab, `ctx.new_page()` in the same context (`Relauncher.recover` if the context is dead too), log `Maps page crashed — reopened the tab and continuing (W180, crash N this lane)`, event `page_crashed`, retry the SAME place/tile once — never `skipped` on the first crash; the retry's crash skips with the W103 text (tile: `tile_failed` + band-end requeue). `MAPS_CRASH_RELAUNCH_AFTER` (3) crashes since the last relaunch -> `Relauncher.recycle` (W120 path); `MAPS_CRASH_MAX` (5) crashes in a row -> the lane fails with today's message. End-of-lane summary `N page crashes recovered (W180)` (job log + `page_crashes_recovered` event). `tests/test_w180_maps_page_crash_recovery.py`.
- [x] **W178** `agent.py` (2026-10-07, VERSION 2.5.0) — `update` command restarts even when the CRM ack fails. 4 - DELL 11:51:54Z: `git pull` 61b6193 → feea96b + `pip install` done, log said 'updated …, restarting', then `command_done` raised `[Errno 11001] getaddrinfo failed` (DNS blip) — the exception skipped `os._exit(0)`, the agent kept running 2.4.8 for 20 min while the repo on disk was 2.4.9 and the CRM showed `cmd update/running` until cleared by hand. Now `_do_update` / `_do_restart` ack through `_ack_command_done` (retries once after `ACK_RETRY_SEC`=5 s, logs 'ack to CRM failed (…) — restarting anyway, the next heartbeat carries the new version', never raises) inside `try/finally: _exit_for_restart(cloud)` (ship log best-effort, close browsers, exit 0 for the supervisor loop). W100 deferral untouched. `tests/test_w178_update_restart_despite_ack_failure.py`.
- [x] **W177** `healthcheck.py` (2026-10-07, VERSION 2.4.9) — new self-check `reboot_survival` (Windows, optional, read-only): auto-logon (`winreg` HKLM Winlogon `AutoAdminLogon`=1 + `DefaultUserName`), the `HVT Lead Finder Agent` task (`schtasks /query`), sleep + hibernate timeouts AC/DC and lid action (`powercfg /query SCHEME_CURRENT ...`, hex `Current AC/DC Power Setting Index`; no LIDACTION = desktop = ok). Detail `auto-logon ON · task OK · sleep AC never/DC never · lid do nothing` or `auto-logon OFF · task OK · sleep AC never/DC 600s · lid sleep — run scripts\enable-autologon.ps1 + scripts\set-agent-power.ps1 as Administrator`. Rides to the CRM with the other checks (`agent.py` posts `run_checks()` as `lead_gen_agents.checks`) so the Setup tab shows whether W173/W175 were actually applied — the owner ran both scripts un-elevated (right-click Run with PowerShell) on DELL/ASUS and the window closed on the throw. Every subprocess bounded at 5 s, never raises. `tests/test_w177_reboot_survival_check.py`.
- [x] **W171** `wa_verify.py` / `store.py` / `lanes.py` / `healthcheck.py` (2026-10-07, VERSION 2.4.7, owner: "make sure false flags do not come again") — the W143 ladder flagged `needs_relink` at episode 4 purely because WhatsApp Web never finished syncing four slices in a row (MI 15:24 while Maps ran at 84-87 % RAM; the 15:46 probe said already linked) — a load symptom, not a logout. Now episode 4 probes the profile (`_relink_probe` -> `account_status`): only a rendered QR / link-device screen (`logged_out`) flags `needs_relink`; `logged_in` / `unknown` benches the account in the new `wa_accounts.sync_stuck` (+`sync_stuck_at`) state — out of `enabled_wa_accounts` / `pick_wa_account` / `wa_account_usable` (the lane runs on as if nothing were linked, the CRM moves the WA pass), in `flagged_wa_accounts` (the W152/W170 re-probe un-benches it on a chat list, turns it into a true flag only on a QR screen), info log, no owner to-do. Any `logged_in` sighting (`Store.set_wa_status`) or yes/no verdict clears it. Self-check label `<a>: STUCK SYNCING (WhatsApp Web on this machine never finished syncing since HH:MM — session intact, auto-retry every 5 min, no action needed)` contains neither `linked` nor `NEEDS RELINK` (the CRM SQL then reads not-usable without a to-do); the NEEDS RELINK label is reworded as proof-based. Audit: every `set_wa_status('logged_out')` site already requires a rendered QR (wa_verify 526 / 541 / 718 / 756 / 1544). `tests/test_w171_relink_only_on_proof.py`.
- [x] **W170** `lanes.py` (2026-10-07, VERSION 2.4.6) — WA relink re-probe (W152) gated on the 80 % enrichment rule while the WhatsApp lane runs under the 88 % W162 gate: on MI Maps held 84-87 % RAM for hours, every 5-min re-probe skipped, the false NEEDS RELINK flag never cleared, the lane idled, the WA pass gave up after 15 min and the CRM to-do asked the owner to press Start session. Now the re-probe uses `memory_high_for_whatsapp()` (note says `RAM >= 88%`) and a flag deferred >= `WA_REPROBE_FORCE_MIN` min (20) is probed anyway, once; the clock resets whenever a probe runs. Tests in `tests/test_w170_reprobe_memory_gate.py`.
- [x] **W168** `lanes.py` / `agent.py` / `server.py` (CRM T1047, 2026-10-07, VERSION 2.4.4) — (1) MI 13:13-13:33: #22565's WhatsApp lane logged 'waiting for the whatsapp slot — held by job #342' for 20 min where #342 was ITSELF: an operator re-queue during MI's 15-min heartbeat gap made `_requeue_rerun` re-queue a local job that was still in flight, the Worker built a SECOND pipeline for it and its WhatsApp lane queued behind its own first pipeline's slot. `StageGate.acquire` now returns True at once for a current holder, and `_requeue_rerun` keeps a still-running local job (re-claims + pings the CRM) instead of re-queuing it. (2) DELL 13:2x: 'did not start within 5 min — the agent's worker thread is dead' — one unhandled exception ended `Worker.run` for good; it is now `while True: try: _tick() except: log.exception + 2 s` so the traceback reaches the CRM agent log and the scheduler survives. Test added; 441 green.
- [x] **W167** `server.py` (CRM T1047, 2026-10-07, VERSION 2.4.3) — MI 13:21 ran #22565's WhatsApp lane (1,700 numbers left) AND the pinned WhatsApp-only #22536 at the same gate, alternating whenever the first released its slot between batches (W164 only guarded the CRM offer side; a pinned job is started by the LOCAL worker). `_lane_claimed(store, lane)` (both stage lanes) now also gates the worker's own start decision and `capacity().enrich_free`; a pinned lane-only job that cannot start is released by W155 after 30 s. Test added.
- [x] **W166** `agent.py` / `server.py` (CRM T1047, 2026-10-07, VERSION 2.4.2) — DELL 12:52: re-enrich follow-up #22561 claimed as a websites job (CRM lanes still said 143 pending) but every website had already had its two tries (T441), so the only lane left was WhatsApp — DELL has no session — and W155 released it with 'busy with job #?'; the CRM re-offered it 5 min later (churn). Now: after hydrating a re-enrich, if nothing is left to crawl the agent pushes the true lane picture to the CRM at once (`cloud.progress`, enrichment pending 0 -> `lead-finder-agent` classifies it WhatsApp-next and skips sessionless machines); `release_message()` says 'no WhatsApp session on this machine' / 'no free slot' when no job holds the lane. (Commit 125e8c1 shipped only the test by mistake — this one carries the code.) 439 green.
- [x] **W165** `server.py` (CRM T1047, 2026-10-07, VERSION 2.4.1) — W155 extended to Maps: a claimed cloud job whose next lane is Google Maps while this machine's Maps tab is held by another job is released after 30 s too (ASUS claimed fresh full run #22568 in the 2.4.0 restart gap and would have waited hours behind #22564; MAC's #22567 resume likewise sat behind #6996). Holder label for Maps = the Worker's `_disc_job` (CRM id).
- [x] **W164** `server.py` (CRM T1047, 2026-10-07, VERSION 2.4.0) — root cause of WhatsApp-next jobs landing on a busy machine (#81/#213 on MAC 11:49, parked seconds later): `capacity().wa_free` flickered true whenever the in-flight WhatsApp lane held no slot (idle between batches, parked 5 min on a re-sync). Under the one-job-per-lane rule `wa_free` is now false while ANY in-flight job's WhatsApp lane is alive with numbers left (`_wa_lane_claimed`).
- [x] **W163** `wa_verify.py` / `agent.py` (CRM T1047, 2026-10-07, VERSION 2.4.0) — root cause of the lost WhatsApp sessions (DELL / ASUS / MI 2026-10-06/07): `login()` WIPED the profile when WhatsApp Web showed nothing within the boot window in both browsers (W70/W91). On an 8 GB machine at 90 % RAM that is the machine not rendering, not an unlinked phone — a linked session was destroyed and a real QR demanded. Never auto-wipe (`wa_reset` is the deliberate wipe); `LAST_LOGIN_RESULT[name]` tells the CRM what the login saw ('QR shown but not scanned' vs 'did not render — session kept, try when quieter').
- [x] **W162** `lanes.py` (CRM T1047, 2026-10-07, VERSION 2.4.0) — root cause of the WhatsApp re-sync loop (W137/W143 ladder, false `needs_relink`): a full run holds three Chromes on 8 GB (Maps collector + opener + WhatsApp Web) — ASUS 93 % / MI 86 % today, ASUS 86-91 % yesterday (T1045) — and WhatsApp Web's cache is what gets evicted, so every load is 'messages downloading'. While Maps still runs and RAM >= `WA_HOLD_MEM_PCT` (88, env) the WhatsApp lane now holds (slot released, no Chrome, one note per 5 min) and checks its numbers once Maps finishes. Also test_w136 timing margins widened (was flaky under the full suite). `tests/test_w162_root_causes.py`; 438 green.
- [x] **W161** `server.py` / `lanes.py` (CRM T1047, 2026-10-07, VERSION 2.3.9) — cosmetic: a WhatsApp re-verify (agent.py, no local row) holds a stage gate as `-cloud_id`, so park / release / 'waiting for the whatsapp slot' lines read 'held by job #-22549'. Holder labels now print the CRM id without the sign.
- [x] **W160** `lanes.py` (CRM T1047, 2026-10-07, VERSION 2.3.7) — DELL 11:36: #1071 / #6992 / #6995 (Maps done) queued 13 min for the websites slot without parking because their WhatsApp lane was 'alive' — idle, no numbers, holding no slot. `Pipeline.other_lanes_done` now counts a lane as working only while it is Maps (no gate) or HOLDS its stage slot; a lane merely queued for its gate or idle-waiting for input is not working, so the job parks and goes back to the queue (W153); `PARK_GRACE_SEC`=20 keeps a lane waiting that long first so a sibling lane about to take a FREE slot is never raced (2.3.8). W153 test extended; 435 green.
- [x] **W159** `lanes.py` (CRM T1047, 2026-10-07, VERSION 2.3.6) — live check 11:36: DELL (no WhatsApp session) held #81 / #125 / #213 'running' — websites done, only WhatsApp left — each sitting out the W144 15-min relink wait while 5 more queued behind them (8/8 on the card). Under the one-job-per-lane rule a lane-only job (`Pipeline.other_lanes_done`) ends `wa_no_session` right after the FIRST W152 re-probe still says no session, so the CRM wa-failover (T1024) moves its pass to a linked machine at once; the 15-min wait stays for a session that drops mid-job while Maps / websites still feed numbers, and for `WA_NO_SESSION_GIVE_UP_SEC=0`. `tests/test_w159_lane_only_no_session.py`; 434 green.
- [x] **W158** `eta.py` / `store.py` / `server.py` (CRM T1047, 2026-10-07, VERSION 2.3.5) — owner: "how much time does it take to complete the 100%? add logic to show eta as well, and a time". The Maps lane read '189/189 · estimating…' for 12 min while the collector still walked 33 tiles (opener had nothing left -> places ETA 0). Jobs row now carries `tiles_done` / `tiles_total` / `tiles_started_at` (fed by the collector's `tiles` / `tile` events, reset at discovery `lane_start`); `eta.tile_eta()` = remaining tiles x live s/tile (elapsed since first tile / tiles done; `DEFAULT_TILE_SEC`=21 before the first tile — measured 33 tiles in 702 s on MAC) and the discovery lane takes max(places ETA, tile ETA) with `rate_source='tiles'`; the lane payload exposes `tiles_done` / `tiles_total` (CRM shows 'Maps tile 13/33 ~7m · 11m in'). `tests/test_w158_tile_eta.py`; full suite green.
- [x] **W157** `agent.py` (CRM T1047, 2026-10-07, VERSION 2.3.4) — owner: "why is it stuck on 100% for website?" (MAC #22562: Maps 189/189 running, Websites 75/75 running, 'estimating…' for 10+ min). A `discovery_pending` re-queue (roll-update / auto-heal resume shape) re-walked all 33 Maps tiles for +0 links although the job's Maps lane had already COMPLETED, while the websites lane idled behind it. `_discovery_pending_for(claimed)` drops the flag when the CRM row's discovery lane is done/completed (`_maps_done_before`) — a `maps_cap` stop or an unknown lane still resumes as before (T746). Both re-run paths (`_requeue_rerun` + the W72 finish-pending path) use it. `tests/test_w157_resume_skips_done_maps.py`; 424 green (test_w136 `test_dell_deadlock…` is timing-flaky under the full run, green alone x3).
- [x] **W156** `server.py` (CRM T1047, 2026-10-07, VERSION 2.3.3) — the W153 park fired on MAC (#22556 vs #22562's WhatsApp lane) but reached the CRM as 'discovery: completed · enrichment: completed · whatsapp: stopped': `_run_job` wrote `pipe.summary()` over the park text in `jobs.message`, and agent.py reports `message`. A park message (`parked by …`, W151/W153) is now kept in front of the summary so `lead_gen_requeue_orphans()` matches it. `tests/test_w156_park_text_survives.py`; 423 green.
- [x] **W155** `server.py` / `lanes.py` (CRM T1047, 2026-10-07, VERSION 2.3.2) — owner: "how come mac has 3 jobs running?": MAC claimed re-enrich #22509 (CRM offered it as a websites job; its websites were done, the only lane left was WhatsApp, held by #22562) and held it unstarted for 5 min until `_fail_unstarted`. Under the one-job-per-lane rule a CLAIMED lane-only cloud job whose next gate is held is released after `LANE_BUSY_RELEASE_SEC`=30 with the W153 `PARK_MSG` ('parked by the lane rule (W155, released before it started)') so `lead_gen_requeue_orphans()` re-queues it (plain re-queue for re-enrich / WA-only, T1047 migration 20261007T1200) and a machine with that lane free takes it. Park / release messages name the holder by its CRM id (`cloud_id`), not the local sqlite id ('held by job #248' = MAC's local id for #22562). `tests/test_w155_claimed_lane_busy_release.py`; 422 green.
- [x] **W154** `agent.py` / `server.py` (CRM T1047, 2026-10-07, VERSION 2.3.1) — restart verification round 1: DELL claimed re-enrich #22547 twice and never started it; the second claim was failed 'did not start within 5 min' 30 s after it was made because `_fail_unstarted` measures from the mirror row's `created_at` (set once, at the first claim) -> `_requeue_rerun` now stamps `created_at=now_iso()`. DELL also answered 'WhatsApp usable' while its only account was last SEEN logged out (`enabled_wa_accounts` ignores `status`) -> `wa_account_usable` excludes `status='logged_out'` accounts (unknown still counts; a W152 probe / login / lane open flips it back). `tests/test_w154_wa_usable_status.py`; 421 green.
- [x] **W153** `lanes.py` (CRM T1047, owner 2026-10-07, VERSION 2.3.0) — owner: "how come there are so many whatsapp jobs running on mac? each lane 1 job should run on each system and then it should be queued back — you cannot run 2 WA jobs at the same time; same for google maps and webscraping". MAC showed 6 running (3 full runs all in WhatsApp at once + 3 waiting for a slot). Rule ON by default (`one_job_per_lane()`, env `LANE_ONE_JOB_PER_LANE=0` = old W135/W144): `enrich_slots()`/`wa_slots()` == 1, `_slice_done` never yields (no round-robin), and a job whose only remaining lane cannot take its gate is PARKED (`Lane._acquire` -> `_park_due` = `gate.could_take` false + `Pipeline.other_lanes_done`; `PARK_MSG` 'parked by the lane rule (W153): …', stop_requested) instead of sitting 'running' behind another job — the CRM `lead_gen_requeue_orphans()` (T1047 migration) re-queues it in the step-7 resume shape. A job with another lane still working (Maps feeding websites) keeps waiting as before. `tests/conftest.py` keeps the legacy suites on the old semantics; `tests/test_w153_one_job_per_lane.py`; 420 green.
- [x] **W152** `lanes.py` / `store.py` / `enrich.py` / `healthcheck.py` (CRM T1047, 2026-10-07, VERSION 2.3.0) — owner: ASUS + MI showed WhatsApp unlinked, Start session found them already linked (no QR). Cause: the W143 `needs_relink` flag was set during the T1045 RAM thrash (sync never finished because the MACHINE froze) and only `wa_login` cleared it, so #22564 / #22565 / #22566 waited 15 min each and ended `wa_no_session`. Fix: any `logged_in` sighting clears the flag (`Store.set_wa_status`); the relink wait re-probes flagged accounts (`_reprobe_flagged`, `account_status`, on entry + every `WA_RELINK_REPROBE_SEC`=300, skipped at >= 80 % RAM / open login) and resumes itself; self-check label says press Start session first. Also: enrichment lane no longer ends `error:AI research` on one transient miss in a 1-4 lead batch — cumulative `RESEARCH_ERROR_MIN_FAILED`=5 AND >= 50 % (#22535 / #22556 316/316 'failed'); `httpx.InvalidURL` (malformed redirect) -> `bad_url` instead of killing the lane (#22525). `tests/test_w152_relink_reprobe.py`, 412 green.
- [x] **W151** `server.py` (CRM T1045, 2026-10-06, VERSION 2.2.14) — ASUS (8 GB) went SILENT at 18:22 with 9 jobs: no error, no watchdog line; its log shows 86-91 % RAM for the previous 20 min ("not starting a new job — memory 91% used", browser recycles "to release memory") — the W129 guard only blocks NEW starts, nothing shed load, and a machine deep in swap cannot run its own watchdog thread. (1) `ram_inflight_cap(total_mb)`: the crash guard is now min(configured, RAM // 1.6 GB) -> 8 GB = 5, 16 GB = 10, ceiling 12 (`max_inflight_jobs`). (2) Memory shedding: RAM >= `MEMORY_SHED_PCT` (92) for 30 s parks the most recently started lane-only job (`pick_shed_victim`, never the only job, never the Maps job while a lane-only one exists) with "parked by the memory guard" — the CRM orphan cron (T1045) re-queues it unpinned; 2-min cooldown between sheds. CRM side: max_inflight 5 on ASUS / MAC / MI. Lid-close sleep is not software-controllable: keep the 8 GB laptops plugged in with lid-close = do nothing. Also: the websites lane skips its real-Chrome fallback at >= 80 % RAM (`browser_fallback_allowed`, `BROWSER_FALLBACK_MAX_MEM_PCT`) — the THIRD browser is what tipped ASUS; cap + shed read the cached reading only (`last_memory`), never the WMI probe. Scenario tests: `tests/test_w151_memory_pressure.py` (RAM cap per machine size, cache-only guard, shed after 30 s / cooldown / reset / lone job / unknown reading / no double pick, browser gate end to end through `crawl_site`); 403 tests.
- [x] **W150** `server.py` (CRM T1040, 2026-10-06, VERSION 2.2.13) — ASUS / DELL idle for 2 h while 14 jobs died "did not start within 5 min": they claimed re-enrich follow-ups whose websites were already done, so the only lane left was WhatsApp, and their WhatsApp Web sat in "messages are downloading" (no usable account) — `may_start_job` refused forever, the CRM errored the job after 5 min, auto-heal re-pinned it to the SAME machine, six times, then gave up. Now a claimed cloud job whose next lane is WhatsApp with no usable account is RELEASED after `WA_UNSTARTABLE_RELEASE_SEC` (120 s): the local row ends `failed` with the "no WhatsApp accounts" wording that CRM auto-heal step 8 re-queues UNPINNED, so a machine with a live session takes it (`unstartable_release_due`, `Worker._wa_unstartable`). Same-day owner fix: all WA sessions relinked.
- [x] **W149** `server.py` / `lanes.py` / `agent.py` (CRM T1032, 2026-10-06, VERSION 2.2.12) — owner forwarded three alerts + "improve the leads finder agent". (1) ASUS Maps lane idle 8 h with 3 discovery jobs queued: all 8 in-flight jobs were WhatsApp-only, waiting on the single WA slot, and the crash guard (`max_inflight` 8) counted them, so `capacity.maps_free` was false and `may_start_job` refused — now a discovery job gets ONE overflow slot above the guard (`maps_free` while `inflight <= guard`, `may_start_job` allows `n_inflight < guard + 1` for Maps only; memory guard unchanged). (2) DELL slept 14 min mid-job (watchdog gap 856 s) -> #19873 / #20243 stuck alerts, WA session logged out on wake: `_keep_awake()` calls `SetThreadExecutionState(ES_CONTINUOUS|ES_SYSTEM_REQUIRED)` on the main thread at agent start (Windows; `AGENT_KEEP_AWAKE=0` opts out; Mac keeps caffeinate). (3) #433 "stuck 11 min (?)": PC's local copy ended under the 00:36 park but its FINAL sync ran 11 h later (11:54) into a row MAC had taken over — the finished-job sync now checks `_cancelled_by_crm` and the progress reply (`cancelled` / `reassigned`) BEFORE re-sending saved leads, and the CRM `sync` endpoint refuses rows for a job another machine owns (`reassigned: true`). (4) Tail rule: a WhatsApp / enrichment lane with <= 50 / 40 units left keeps its slot instead of yielding (`tail_keep`, `TAIL_KEEP_UNITS`) so small jobs finish and free in-flight slots. CRM side: `lead_gen_requeue_orphans()` cron (*/5) re-queues running/claimed rows with no `agent_device` for 5+ min. Tests in `tests/test_w141_maps_overflow.py` + `test_w144_lane_caps.py`.
- [x] **W147** `maps.py` / `server.py` / `eta.py` / `store.py` (CRM T1027, 2026-10-05, VERSION 2.2.11) — a "100 leads only" job (20 keywords, Toronto 50 km) saved 200 places in 10 min and kept discovering: the cap was checked per keyword pass / per run, not per job. `max_places` > 0 is now a JOB-WIDE cap on unique places saved (`Store.count_places_capped`: stubs included, `far` and known-duplicate skips excluded). `_collect_links` stops all remaining keywords/tiles/areas the moment it is reached, passes the remaining budget down as each pass's `want`/fresh limit, and logs `Maps cap reached: N places (job limit N) — discovery done, remaining K keyword(s) skipped`; the lane still ends `completed` (not `maps_cap`). The opener stops at `count_places_detailed >= cap`; `eta` clamps the discovery total to the cap. 0 stays unlimited. Tests: `tests/test_w147_job_cap.py`.
- [x] **W146** `run-agent-loop.sh` / `agent.py` (2026-10-05, VERSION 2.2.10) — the Mac agent went silent at 15:11 and again at 17:44, both mid-job, no error, no watchdog line: the MacBook slept. The macOS loop now runs `caffeinate -i -s -w $$` for its lifetime (idle + system sleep held while the agent runs); the watchdog logs "this machine was asleep/suspended for ~Ns" on a wall-clock jump instead of counting it as loop silence.
- [x] **W142b** `agent.py` (2026-10-05 17:27-17:35, VERSION 2.2.9) — the W142 watchdog restarted MI/ASUS/DELL/MAC every ~6 min right after the fleet start: `_tick` hydrated the 14 re-queued resumes (thousands of saved places, page by page) for > 300 s, so one `attempt` with no `ok` read as hung. Now every successful CRM call from the main thread stamps `ok` (lane/command threads do not, so a dead loop with live lanes still trips), the limit is re-read every poll (cloud-refreshable `AGENT_LOOP_WATCHDOG_SEC`, default 600). The real W145 question (why the loop was silent after `start` on ASUS at 17:22) is folded into this: it was the same hydration, not a hang.
- [ ] **W145** `agent.py` — the CRM loop went silent right after a CRM `start` command on an agent that was already running (ASUS 2026-10-05 17:22:48 "start requested by the CRM: agent was already running" → no heartbeat until the W142 watchdog restarted it at 17:27:57, 315 s; the MAC 15:11 hang had the same silence after a `wa_login`). Find what blocks the loop after `_poll_command` handles start/wa_login (command thread join? `_run_deferred`? a lock held by the stopped worker?) and fix the cause; the watchdog is the safety net, not the fix.
- [x] **W144** `server.py` / `lanes.py` / `store.py` / `eta.py` (CRM T1022 + T1024, 2026-10-05, owner: "maps should work
  24x7, whatsapp should work 24x7, website should also work 24x7 — multiple jobs work together with different lanes
  active"; "remove the jobs cap => add lanes cap logic, so that each lane is busy always"; "if a system has wa logged
  out and there is an incomplete job whose wa is pending, move that job to another system that has a wa session") —
  **No job cap.** `max_inflight_jobs()` is a crash guard only (default 8, clamp 1..12, same `MAX_INFLIGHT__<DEVICE>` /
  `MAX_INFLIGHT_JOBS` knobs). `job_next_lane(job, enrich_pending, wa_pending)` -> discovery | enrichment | whatsapp |
  None; `may_start_job(lane, ...)` starts a queued job only when THAT lane has a free slot now (Maps: `_disc_job is
  None`; gates: `StageGate.free()`/`busy()` = holders + queue, minus starts promised via `Worker._start_lane`; WhatsApp
  also `wa_account_usable` = enabled, not needs_relink, not W142-paused), plus memory (W129) and the crash guard.
  `capacity()` -> `maps_free` / `enrich_free` / `wa_free` (mirrored-unstarted jobs counted against their next lane),
  `lanes_free` = any, `max_inflight` = `hard_max` = guard, `lane_slots: {discovery: {busy, cap: 1}, enrichment: {busy,
  cap}, whatsapp: {busy, cap, account}}`. **WA give-up (T1024):** the W110 relink wait is bounded by
  `WA_NO_SESSION_GIVE_UP_SEC` (900, 0 = for ever); then the lane ends `wa_no_session` (new `R_WA_NO_SESSION`, eta label
  "no WhatsApp session on this machine"), logs `WhatsApp lane gave up after 15 min without a linked account — the CRM
  moves this job's WhatsApp pass to a machine with a session`, writes `wa_verify_total = done + pending` (same shape as
  `wa_daily_cap`), the job ends `done` locally and the CRM trigger reclassifies it `incomplete` with the WhatsApp leftover
  — the CRM auto-heal re-runs it on a WA-capable machine. 2.2.8, `tests/test_w144_lane_caps.py`.
  **Lane situation matrix** (situation -> handler):
  Maps idle + queued discovery job -> start it (W141/W144) · enrichment slot idle + enrichment-next job -> start it ·
  WhatsApp slot idle + usable account + WA-next job -> start it · WhatsApp idle, no account -> never take WA-next jobs
  (`wa_free` false), in-flight WA lanes give up after 15 min (`wa_no_session`, CRM moves the pass) · WA re-sync loop ->
  W143 per-account ladder (park, recovery, needs_relink) · WA daily cap -> lane ends `wa_daily_cap`, CRM moves/defers ·
  Maps `max_minutes` cap -> lane ends `maps_cap`, next discovery job starts at once, leftover resumes as a continuation ·
  profile lock -> W142 eviction · agent hang -> W142 loop watchdog (`os._exit(3)`, supervisor relaunch) · slot deadlock
  (idle holders) -> W136 `_slot_idle` / `_slot_resume` · memory >= `MEMORY_START_MAX_PCT` -> no new jobs, lanes continue
  (W129) · crash guard -> `max_inflight_jobs()` · AI research providers down -> enrichment continues without research ·
  browser fetch worker died -> `Relauncher` / eviction (W120 / T397).

- [x] **W143** `wa_verify.py` / `lanes.py` / `store.py` / `healthcheck.py` / `agent.py` (CRM T1021, 2026-10-05, owner: "add some
  logic of failsafe so that we do not face this issue again on mac") — the Mac 09:29-15:05: WhatsApp Web showed "messages are
  downloading" on every load, W137 benched `main`, the lane parked 5 min, next job's lane started its park count from zero —
  92 pauses, 0 verdicts, no alert; the W131 recycle re-triggered the sync on a heavy-history profile. (1) **Per-account
  re-sync ladder** (`_RESYNC_EPISODES`, module-level): a slice that benched the account with zero yes/no = one episode;
  1-2 park as before; 3 = `_resync_recover` (close its Chrome, `kill_profile_holder` incl. SingletonLock/Socket/Cookie/
  lockfile, relaunch with ONE long sync window `WA_RESYNC_LONG_WAIT_SEC` 900 via `_SYNC_MAX_OVERRIDE`; synced = the lane
  goes straight on); 4 = `store.set_wa_needs_relink` (new `wa_accounts.needs_relink[_at]`, out of `pick_wa_account` /
  `enabled_wa_accounts`), one error line `WhatsApp [main] needs a fresh QR relink — WhatsApp Web never finished syncing
  (N episodes, X min)`, no more parks — `verify_places` then raises WaNotLoggedIn naming it and the lane takes the W110
  relink wait. A decided verdict resets the ladder; a finished `wa_login` clears the flag; the profile is never wiped.
  `WA_SYNC_GIVE_UP` 6 -> 12 is only a backstop now. (2) Self-check `wa_session.detail`: `main: NEEDS RELINK (sync never
  finished, since HH:MM)` (CRM agents table reads it verbatim). (3) **Honest work counter**: new `jobs.wa_decided` (yes/no
  only) reported as progress `wa_decided` + `lanes[whatsapp].useful`; `wa_verify_done` / `lanes[whatsapp].done` still count
  every attempt for the bar + ETA. (4) **Recycle guard**: a boot whose sync took > 60 s holds the W131 recycle for
  `WA_RECYCLE_BACKOFF_CHECKS` (400) checks. 2.2.7, `tests/test_w143_resync_failsafe.py`.

- [x] **W142** `agent.py` / `wa_verify.py` / `browser_recovery.py` (CRM T1020, 2026-10-05, owner: "can u add this in agent on
  ur own") — the Mac at 15:05-15:11: `wa_login main` died on "Opening in existing browser session … profile is already in
  use" (an older Chrome held the profile), `wa_delete main` was refused with "a job is running — stop it, then delete", then
  the loop hung without exiting so launchd never restarted it and every command sat at "requested". Three self-heals:
  (1) **loop watchdog** — `_LOOP_WD` records each heartbeat attempt / ok / network error; a daemon thread trips
  `_watchdog_should_restart` (pure) when no heartbeat for `AGENT_LOOP_WATCHDOG_SEC` (300, 0 = off) and the cause is not
  the network (hung call, or no attempt at all), ships the error line, flags in-flight jobs `stop_requested`, kills our
  Chromes, `os._exit(3)` — `run-agent-loop.sh` and `.bat` both relaunch after 15 s on any exit code. (2) **profile-lock
  eviction** — `browser_recovery.launch_evicting` (kill holder by lock pid + by command line via `profile_holder_pids`,
  wait ≤5 s, retry once) wraps `Relauncher.open`, `_login_attempt`, the unlink launch and the status probe. (3) **WA
  commands pause the lane** — `with_lane_paused`: `_PAUSED` takes the account out of `verify_places`' rotation (its Chrome
  is closed at the next number; a lane with nothing else waits ≤240 s instead of "no enabled account left"), the command
  waits ≤90 s for the profile to be free, evicts otherwise, runs, resumes; unlink leaves the row `disabled`. 2.2.6,
  `tests/test_w142_self_heal.py`.

- [x] **W141** `server.py` (CRM T1019, 2026-10-05, owner: "a google maps lane for any job running 24x7") — MI / ASUS /
  DELL had every `max_inflight` slot held by jobs in enrichment / WhatsApp, so the Maps tab idled for hours with 100+
  discovery jobs queued. One overflow slot above `max_inflight` is now reserved for a job that needs Maps:
  `may_start_job()` lets a Maps job start at `len(inflight) == max` when `_disc_job is None` (never two overflows;
  non-Maps jobs and the memory block unchanged); `capacity()` adds `maps_free` = Maps slot free, not memory-blocked, no
  mirrored-unstarted job already needing Maps, `inflight < max + 1`. `lanes_free` / `discovery_free` unchanged; the
  overflow job's lanes queue on the W122/W136 stage gates. 2.2.5, `tests/test_w141_maps_overflow.py`.

- [ ] **W140** `wa_verify.py` / `agent.py` — after a CRM `restart now` (T1016, 21:19 IST) three WhatsApp lanes on ASUS/DELL
  died at `launch_persistent_context`: "Opening in existing browser session … profile is already in use" / "Target page,
  context or browser has been closed" — the relaunched agent opened the WhatsApp profile while the old process's Chrome
  still held it. Todo: `_do_restart` waits for `_close_browsers()` to finish (poll the profile lock / pids) before
  `os._exit`, and `_ensure_session` evicts the holder (`browser_recovery`) + retries once on that error instead of
  failing the lane. Jobs #21552 #21554 #21558 ran websites only; auto-heal queues their WhatsApp follow-up.

- [x] **W139** `server.py` (CRM T1016, 2026-10-04) — over-claim: `capacity().inflight` counted only STARTED jobs, so
  one poll per 5 s claimed one more job each time until the local queue held 5 for `max_inflight` 3 (ASUS / DELL
  21:20 IST) — jobs other machines could have run. Claimed-but-unstarted cloud jobs (mirrored `jobs` rows with a
  `cloud_id`, phase queued/waiting) now count; `started` is reported separately. 2.2.4, 337 tests (W136 test accepts the W138 "alongside" path).

- [x] **W138** `server.py` + `lanes.py` + CRM `lead-finder-agent` (T1016, 2026-10-04, owner: "different lanes of
  different jobs together to maximise productivity") — two idle-capacity bugs. (1) A machine whose Maps tab was busy
  claimed NOTHING, even re-enrich / WhatsApp-only jobs that never touch Maps: `capacity()` now sends `lanes_free`
  (room + memory), the Edge Function offers lane-only jobs (`reenrich_only` without `discovery_pending`,
  `wa_verify_only`) while discovery is busy, and the Worker starts them without taking the Maps slot
  (`job_needs_discovery`). (2) W76 "websites wait until WhatsApp clears the Maps numbers" idled the websites slot
  for the whole WhatsApp pass (MAC: hours at 60 s/number) — it is a PRIORITY now: crawl alongside Maps / WhatsApp
  when no other job is queued for the websites slot, hand the slot over (W136) when one is. CRM
  `max_inflight__MAC/ASUS` 1 -> 3. 2.2.3, 336 tests.

- [x] **W137** `wa_verify.py` + `lanes.py` + `agent.py` (CRM T1016, 2026-10-04) — MAC "produced nothing" for an hour
  and nothing noticed: WhatsApp Web landed on "messages are downloading" on EVERY send-URL load, each number waited
  90-300 s and was recorded 'could not decide' (34 unknowns, 0 verdicts), the websites lane waited behind it (W76),
  and every counter still moved. Now: `WA_SYNC_STRIKES` = 3 sync non-answers in a row bench the account for the
  slice (still linked, browser closed for a clean boot), nothing is recorded, `verify_places` returns
  `sync_blocked`; a re-check straight off the splash that still cannot decide is a non-answer too. The lane parks
  (`WA_SYNC_PARK_SEC` 5 min, slot released) and after `WA_SYNC_GIVE_UP` = 6 parks ends `error:WhatsApp Web keeps
  re-syncing — relink on this machine` so websites proceed and the CRM shows the cause. `restart` with arg `now`
  (the CRM frozen-machine backstop) is never deferred. 2.2.2, 333 tests.

- [x] **W136** `lanes.py` + `agent.py` (CRM T1015, 2026-10-04) — DELL did nothing for 21 h (2026-10-03 16:53 UTC ->):
  a slot DEADLOCK. #21540's enrichment lane held the enrichment slot while parked on "websites wait — WhatsApp
  first"; its WhatsApp lane queued for the WhatsApp slot, held by #21543's WhatsApp lane, which sat idle waiting
  for numbers from #21543's enrichment lane — queued behind #21540. Every lane logged "waiting for the … slot —
  held by job #N" every 90 s and BOTH watchdogs counted those lines as progress. Fix: an idle lane does not own a
  slot — `Lane._slot_idle()` releases it at once when another job waits (or after `IDLE_SLOT_SEC` = 60 s), and
  `_slot_resume()` queues again the moment a batch is in hand (enrichment: the WhatsApp-first wait + empty
  queue; WhatsApp: empty queue, login wait, relink wait). `lane_states` reports `idle`; `_restart_if_all_stalled`
  ignores slot-wait lines. This is also what lets job A's WhatsApp lane run while job B's merely waits for
  numbers. 2.2.1, 328 tests.

- [x] **W133** `agent.py` (CRM T788, 2026-09-20) — a leads re-verify waiting for the machine's WhatsApp slot
  (W127) logged only to the agent log: its job row never changed, so the CRM's `lead_gen_stop_stuck_jobs(30)`
  marked #21476 incomplete after 31 min of a perfectly correct wait. The wait now pings `progress` with a
  `waiting` block + minute counter, the same shape W124 gave the lanes. 302 tests.

- [x] **W132** `agent.py` (2026-09-19) — `STALL_SEC` 120 -> 600. W126 made the stall watchdog work again and it
  promptly failed a HEALTHY job (#19882, DELL): a WhatsApp verdict that ends "could not decide" burns its full
  ~25 s timeout, and a few of those in a row (plus pacing) leave a 3-minute gap between log lines with nothing
  wrong. A hung lane is still caught long before the CRM's 30-min stuck-job cron. 301 tests.

- [x] **W131c** `wa_verify.py` (2026-09-19) — the recycle still never fired: `relaunchers[name]` is only
  registered by the `_ensure_session` call that OPENS a session, so on every later `verify_places` call (the lane
  hands it 25 numbers at a time and reuses the open handle) `relaunchers.get(name)` was None and the branch fell
  through silently. It now closes the context directly in that case — the next number re-opens it via
  `_ensure_session` — and logs "WhatsApp recycle due after N checks" whenever the branch is entered, so the CRM
  agent log answers "did it fire?". 301 tests.

- [x] **T793** `maps.py` + `wa_verify.py` + `browser_fetch.py` + `agent.py` (owner, 2026-09-19: "can u fix asus one
  and check dell, mac and mi ones as well") — the three browser-memory knobs are now per machine and live, set
  from the CRM (`wa_relaunch__<device>` -> `WA_RELAUNCH__<DEVICE>`, `maps_relaunch__<device>`, `enrich_idle__<device>`;
  migration 20260919T0950). ASUS (8 GB, 95 %): WhatsApp recycle every 60 checks, Maps every 20 places / 10 tiles,
  enrichment Chrome closed after 60 s idle, cap 1 job. MI + Mac: 80 / 30 / 120 s. DELL (17 GB) and the PC keep the
  defaults. 301 tests.

- [x] **W131b** `wa_verify.py` (owner: "are all issues fixed?", 2026-09-19) — W131 never fired: the WhatsApp lane
  calls `verify_places` with 25 numbers at a time (`pending_wa_verify(job_id, 25)`), so the per-call counter
  reset long before 150 — 0 WhatsApp recycles in 3 h on every machine while the Maps ones fired constantly, and
  ASUS climbed back to 92 % / 4.9 GB. The counter is now module-level (`_CHECKS_SINCE_RECYCLE`). 300 tests.

- [x] **W131** `wa_verify.py` (owner, 2026-09-19: "why is so much RAM being used… it's mainly because of Chrome") —
  W120 gave the MAPS tabs a planned recycle but never the WhatsApp browser, and every verdict is a full
  `page.goto` of a wa.me send URL: the same DOM/compositor growth, never reclaimed. An 8 GB laptop running ONE
  job still sat at 86-92 % with 4.3-4.8 GB of Chrome. The lane now recycles each account's context every
  `WA_RELAUNCH_EVERY_NUMBERS` checks (default 150, 0 = off, read live) via `Relauncher.recycle`, storing the
  (context, page) pair back into `open_ctx` — 2.1.0 stored only the context, which would have broken the next
  check on that account; fixed in 2.1.1 before any machine reached 150 checks. 299 tests.

- [x] **W130** `agent.py` (CRM T788/T790, 2026-09-19) — a job the CRM itself stopped (roll-update pause, stuck-job
  cron, park, revoked token) no longer reports `done("error")`: the CRM re-queues such a job one tick later and
  the stale verdict landed on the fresh row, turning #7038 / #19888 / #20004 into Error during the 2.0.8 roll.
  Leads still sync; only the verdict is suppressed (`_cancelled_by_crm`, `_CRM_STOP_MARKS`). 298 tests.

- [x] **W128/W129** `server.py`/`agent.py` (2026-09-19) — 8 GB laptops OOM under W122 pipelining. W128:
  `MAX_INFLIGHT_JOBS` is now `max_inflight_jobs()`, re-evaluated per scheduling decision (env
  `MAX_INFLIGHT__<DEVICE>` > `MAX_INFLIGHT_JOBS` > 3, clamp 1..6); `agent.py` refreshes cloud-sourced
  `MAX_INFLIGHT__`/`WA_PARALLEL__`/`WA_DELAY__`/`WA_WINDOW__` env every `CONFIG_REFRESH_SEC` (300s), local
  `.env` still wins. W129: `memory_blocked()` (`MEMORY_START_MAX_PCT`, default 85%) stops the Worker from
  starting a new job while RAM is high; `capacity()` reports `discovery_free: False` + `memory_pct`. 297 tests.

- [x] **W127** `agent.py` (CRM T788, 2026-09-19) — a leads re-verify (#21475) started beside a running job's
  WhatsApp lane on the Mac and died on "profile is already in use by another instance of Chromium": both drive
  the same WhatsApp profiles. The re-verify thread now takes the W122 `whatsapp` stage slot (key `-cloud_id`)
  before verifying, so it waits for the lane ahead and the lanes behind wait for it. 293 tests.

- [x] **W126** `agent.py` (CRM T788, 2026-09-19) — the W66 stall watchdog had been a no-op since W83: `_lanes_all_ended`
  read `ok is None` as "lane never asked for", but `ok` is None for a RUNNING lane too, so every job with a live
  lane counted as finished and was never stopped (the Mac sat 45 min on #7038 with a hung WhatsApp lane, nothing
  logged, every update "deferred"). Only a missing START stamp now means not asked for. And a job the watchdog
  failed whose lanes still have not ended `STALL_EXIT_SEC` (180 s) later — a lane hung inside a browser call —
  makes the agent close its Chromes and exit; the supervisor restarts it and the other jobs resume. 293 tests.
- [x] **W125** `healthcheck.py` (2026-09-19) — absolute paths for `sysctl` / `vm_stat` / `ps`: launchd's PATH has no
  `/usr/sbin`, so the Mac reported memory null.

- [x] **W124** `agent.py` + `lanes.py` (CRM T788, 2026-09-19) — five re-enrich follow-ups (#7029 #7034 #7036 #7037
  #7041) were stopped by the CRM's `lead_gen_stop_stuck_jobs` (T746: progress JSON unchanged for 10 min) while
  their lanes queued on the W122 stage gates behind another job. `StageGate.waiting_on()` + a `waiting` block
  (`{enrichment: {behind, position}, minute}`) in the progress payload keep the row changing while the wait is real.

- [x] **W123** `lanes.py` (CRM T788, 2026-09-19) — a WhatsApp lane parked on `_wait_for_relink` (no linked
  account on the machine) held its W122 stage slot for enrichment + 30 min per job, so on ASUS / DELL / MI every
  later job's WhatsApp lane queued behind it and the in-flight cap filled with parked jobs. The lane now releases
  the gate while parked and re-acquires it on relink. 301 tests.

- [x] **W122** `store.py` + `lanes.py` + `server.py` + `agent.py` + `healthcheck.py` (CRM
  T784/T786, owner directive 2026-09-19): "start the maps lane for the next job so it
  never stops" + "give each job a priority number". `jobs.priority` (default 0),
  `queued_jobs()` orders by priority desc, id. `Worker` runs up to `MAX_INFLIGHT_JOBS`
  (default 3) jobs at once, each its own thread, but still ONE Maps tab at a time
  (`_disc_job`) — the next job's discovery starts the moment the current job's discovery
  lane ends, even while its enrichment/WhatsApp keep draining. `current_job` is now a
  property; new `inflight_jobs()` + `capacity()`. Enrichment/WhatsApp concurrency across
  jobs is capped separately by `lanes.StageGate` (FIFO, `LANE_SLOTS_ENRICHMENT` /
  `LANE_SLOTS_WHATSAPP`, default 1 each). `agent.py` claims one fresh cloud job/tick,
  mirrors `priority`, sends `capacity()` = `{pipelining, discovery_free, inflight,
  max_inflight}` in the CRM `jobs`/`claim` payloads. `healthcheck.run_checks()` gained
  top-level `memory`/`chrome`/`load` (stdlib only). 6 new tests, 300 total. v2.0.2.
- [x] **W121** `agent.py` (CRM T767, 2026-09-18) — "update the agents first": with a full queue `_tick` mirrored the finished job AND claimed the next queued one in the same pass, so `_run_deferred` never saw an idle machine (5 - MI took #6994 on 1.9.9 the moment #6992 was cancelled; its 2.0.0 update kept waiting). Now `_claims_held()` (a parked update/restart) makes `_tick` skip every claim — Maps and re-verify — until the deferred command has run. 2 tests. Live workaround used: accept-jobs OFF + cancel → updated in 75 s → ON. v2.0.1.
- [x] **W120** `browser_recovery.py` + `maps.py` + `browser_fetch.py` (CRM T767,
  2026-09-18) — Windows agent black-screened OOM at 76% RAM with two headed "Chrome for
  Testing" Maps tabs plus the real-Chrome enrichment fallback all alive at once. Measured:
  one Maps tab grows 513 → 1,450 MB over 40 `page.goto` navigations (renderer 175 → 800
  MB); `ctx.new_page()` + closing the old page does NOT reclaim it (grew to 2,150 MB
  instead — old renderers linger); `--disable-features=BackForwardCache` made no
  difference; `--js-flags=--max-old-space-size=256` barely helped (1,290 MB — the growth is
  DOM/compositor, JS heap stayed 60-160 MB); closing and relaunching the persistent context
  brought it back to ~280 MB every time, ~1.8 s cost. Fix: `Relauncher.recycle()` (close +
  settle + reopen, relaunch cap/`on_restart` untouched) called on a cadence from both Maps
  loops — `MAPS_RELAUNCH_EVERY_PLACES` (opener, default 40) and `MAPS_RELAUNCH_EVERY_TILES`
  (collector, default 20), `recycle_due()` picks the point, 0 disables either. The
  enrichment fallback Chrome (`browser_fetch.py`, launched once per run and previously kept
  open forever at ~370 MB idle) now closes itself after `ENRICH_BROWSER_IDLE_SEC` (default
  300s) with no fetch and reopens lazily on the next blocked site. 294 tests
  (`tests/test_w120_browser_memory.py`).

- [x] **W119** `maps.py` (CRM T765, 2026-09-18) — "run … for 3 hrs or until we have properly
  covered the whole 10 km radius area": a circle of ≤ 16 km now starts as ONE whole-circle tile
  (`initial_tiles`) instead of the fixed 2 km grid (a 10 km job was 37 tiles × every keyword =
  8,510 searches for a 230-keyword sector at ~22 s each; the 72-min collector share covered ~5 of 37
  tiles and no job ever ended on "covered"). The saturation quadtree still refines — but only the
  keywords whose own feed came back full (`saturated_keywords`, `kw_hits`) are re-searched on the
  four children, per band (`kid_seen`). Circles > 16 km keep the radius/8 grid. 287 tests.

- [x] **W118** `agent.py` + `server.py` (CRM T765, 2026-09-17/18) — "cross check duplicate
  leads … both scraper and Leads module": `unique_new` jobs also skip places ANY OTHER
  machine already scraped, not just this one's local sqlite. `CrmCloud.known_keys(country)`
  hits a new CRM Edge Fn action (`lead_gen_known_place_keys` RPC, service_role only) once per
  job start (never per tile — the collector only ever sees the already-merged set);
  `server.fetch_known_cloud_keys()` merges it into the local `all_place_keys()` set and logs
  `known places skipped: local N + cloud M`. An old Edge Fn / a down CRM / the SaaS `Cloud`
  (no such method) all degrade to "no cloud keys", never a failed job; a job without
  `unique_new` never calls the cloud. CRM half (same migration): a BEFORE INSERT/UPDATE
  trigger on `lead_gen_results` links a result to a live `leads` row by phone (exact, else
  last-10 digits, same expression as `lead_finder_import_whatsapp`) when not already linked —
  the scraper against the Leads module, at result-write time. Tests:
  `tests/test_w118_known_keys.py` (8, no network).
- [x] **W117** `geocode.py` (new) + `maps.py` + `server.py` (CRM T759, 2026-09-17) — a tiny UK
  place ("Sandwick") that Maps can't find served results near the scraping machines
  (Noida/India), and the radius centre (median of those results) drifted with them so the
  `far` guard never fired; `geocode_location()` (Nominatim, 1 call/job, LRU-cached, never
  raises) now cross-checks the median and, past `center_drift_km`, wins as the centre
  (`location_drift` event); a per-place `is_place_far_from_geocode` guard also runs with no
  radius at all (`place_far_km`); rejected places are `store.drop_stub` → `detail_status='far'`
  → `agent._flat()` `_delete`, same as the existing radius guard — never sent to the CRM. An
  all-drifted job ends via `location_drift: … none near "<location>"` instead of "completed".
  Tests: `tests/test_w117_geocode.py` (8, no network).

## Session 2026-09-09 — W77: a mid-job wa-login no longer kills the WhatsApp lane (CRM T477)

- [x] **W79** `research.py` — **several keys per AI provider (CRM T478).** The CRM's new
  `ai_api_keys` registry mirrors into `lead_gen_settings` as `<p>_api_key`, `<p>_api_key_2`,
  `_3` …, and the agent's config push (unchanged) turns those into `GROQ_API_KEY`,
  `GROQ_API_KEY_2`, … env. `_keys_for(provider)` reads that list (stops at the first gap:
  `X_API_KEY_3` without `_2` is ignored); `_ask_llm` now tries EVERY key of a provider in
  position order before it moves to the next provider — sticky, not round-robin, so quota
  keys drain in order. A 429'd key cools down for `KEY_COOLDOWN_SEC` (600 s) in-process, a
  401/403'd key is not presented again; 5xx / timeout / parse failure → next key. Usage rows
  (local `ai_usage`, shipped to `lead_gen_ai_usage`) carry `key_index`. ⚠ Config → env
  happens once at agent start, so every agent needs a restart to see a newly added key.
  Tests: `tests/test_research_keys.py` (7, no network). 147 pass / 1 skipped. VERSION 1.5.5.
- [x] **W109** `agent.py` (CRM T576, 2026-09-11) — a re-verify / leads-verify now runs one
  WhatsApp session per linked account AT ONCE (`_verify_slices`, same ceiling as the live lane:
  `min(wa_parallel__<device>, linked accounts)`). It used to rotate every account on one thread:
  20,868 CRM leads on the PC's two accounts read ~77 h while the Mac's four accounts idled.
  Each slice pins its account, opens its own `Store`; the shared `onp` callback is locked and
  never touches the caller's sqlite (history rate read once up front, `_jlog` logs through the
  slice's Store via `_SLICE_STORE`). One slice failing (logged out / never rendered) leaves the
  rest running. Tests: `tests/test_w109_reverify_parallel.py` (3). 223 pass / 1 skipped. VERSION 1.8.6.
- [x] **W108** `agent.py` + `wa_verify.py` (CRM T566) — the Mac looked offline for 6 minutes
  (2026-09-10 17:43–17:49) and its Restart went unanswered. The WhatsApp-only re-verify ran
  inside `_tick` on the main loop, and the main loop is what heartbeats and polls commands.
  In that window spare2's Chrome died mid-number, the relaunch landed on WhatsApp's "messages
  are downloading" splash for the whole sync wait, and the resulting `WaUnavailable` escaped
  `verify_places` and failed the entire re-verify of #6621 (129 numbers done, three healthy
  accounts). Now: the re-verify runs on its own thread with its own Store (`_start_reverify`,
  `_reverify_busy`); `_tick` claims nothing beside it; update/restart defer behind it
  (`_defer_command(cloud_job=)`, `_run_deferred`). A still-syncing account after a relaunch is
  skipped for the run, like the same condition at session start. `threading` moved to a
  module-level import (the new code NameErrored without it, the 1.8.1 `sys` trap again,
  caught this time by `tests/test_w108_reverify_thread.py`).
- [x] **W107** `scripts/vwe-wa-check.py` (CRM T562) — does each Valve World exhibitor's number
  exist on WhatsApp? One number per company (published wa.me link > expo phone > first website
  phone; only fully-qualified +E.164 — a guessed country code would be a wrong verdict), checked
  through `wa_verify.verify_places` with the machine's linked accounts, one thread per account,
  headless. Every verdict is appended to a `.wa.jsonl` checkpoint before the next number, so a
  stop costs nothing and `--resume` is the default. Writes `whatsapp_exists` /
  `whatsapp_checked_number` / `whatsapp_checked_at` back into the workbook (green = yes).
  492 numbers in 33 min on the PC's two accounts (14.9/min): 44 yes, 448 no, 0 unknown.
  ⚠ It needs the machine's WhatsApp profiles, so the running Lead Finder job has to be paused
  first (T397: a second launch on a live profile evicts the holder and breaks that job's lane).
- [x] **W106** `scripts/vwe-scrape.py` (CRM T561) — VALVE WORLD EXPO 2026 exhibitor directory →
  Excel. The public page is an empty shell; the data is the Messe Düsseldorf **VIS JSON API**
  (`/vis-api/vis/v1/en/...`) and every call needs the header `x-vis-domain: <host>` — without it
  the API answers `400 No config set found`. Per letter a–z **plus `other`** (not `oth`, which the
  page's own links say) `directory/<letter>` lists the exhibitors; per exhibitor
  `exhibitors/<id>/slices/{profile,contacts,products}` carry company data, contact persons and
  products. Website emails/socials/phones come from the repo's own `enrich.crawl_site` (httpx
  tier). 550 exhibitors, 4 sheets. Re-runnable for the next edition: only the host and the
  `event` key change.
- [x] **W105** `fdcount.py` + `agent.py` (CRM T553) — the Mac's launchd plist installed before W102
  had no `SoftResourceLimits`, so every login restarted the agent at 256 open files until someone
  re-ran `scripts/install-agent-autostart-mac.sh` by hand. The agent now repairs the plist itself
  at start on macOS (`ensure_launchd_limit`: writes `NumberOfFiles 4096` into the file — no
  launchctl, which would kill the running process; launchd reads it on the next login; the
  running process already raised its own limit). `tests/test_w105_launchd_limit.py`.
- [x] **W104** `agent.py` + `store.py` (CRM T547) — the WhatsApp-only re-run over CRM rows
  (`_reverify_wa` → Edge Fn `set_wa`) sent only `wa_verified` per lead, never the per-number
  history, so the CRM's `wa_numbers[].checks` never moved: a number still undecided after its
  second look stayed "outstanding" for ever (T536 rule) → Incomplete → follow-up 2/2 → Incomplete
  for good. Now every verdict ships a delta `{number, source, verdict, checks: 1}` the Edge
  Function merges by number (counts accumulate). Same gap the other way: a re-run hydrated on a
  fresh machine started every number at zero and its later wholesale `sync` wrote `checks: 1`
  over the CRM's 2 — `Store.seed_wa_checks` now seeds local `wa_checks` from the CRM's
  `wa_numbers` (Edge Fn `results` ships it), higher count wins. `tests/test_w104_reverify_checks.py`.
- [x] **W103** `maps.py` (CRM T546) — one place's `net::ERR_ABORTED` ended the discovery lane.
  `1 - PC` job #1625 / local 54: discovery at 7h18m, 1455/1578 places opened, 09:15:34 UTC —
  `page.goto` on `Lifespan Mortgage Services` raised `Page.goto: net::ERR_ABORTED`, then
  `lane discovery failed for job 54`, job Incomplete with 133 places never opened. Root cause
  `maps.py:758` (opener loop in `run_scrape`): `except PWError` knew exactly one case — `is_closed(e)`
  → `rl.recover()` relaunch — and re-raised everything else, so any plain navigation failure
  (ERR_ABORTED, ERR_CONNECTION_RESET/CLOSED, ERR_NETWORK_CHANGED …) on ONE place propagated through
  `server._discovery` → `lanes.run_discovery` → `Lane.run`, which records `error:<msg>` for the lane.
  The WhatsApp lane has retried the same class of error in place since T338 (`wa_verify._check`);
  the opener never got it. Fix (same pattern): a non-`is_closed` `PWError` retries that place once
  after `NAV_RETRY_SLEEP_SEC` (3 s); a second failure logs `skipped <name>: <reason>` at warn, emits
  `skip` (`reason: navigation failed`) and continues — the link is already `opened=1` and the stub
  row stays `detail_status='pending'`, which is exactly what `reopen_stub_links` (W62/W98) hands
  back to the opener on the next pending run, the same route a timeout takes. `nav_failures` counts
  skipped places IN A ROW (reset by every place that opens, untouched by a timeout or a relaunch);
  `MAX_CONSECUTIVE_NAV_FAILURES` (5) re-raises the last error so a dead network still fails the lane.
  `is_closed` keeps the relaunch path unchanged. `_first_line()` trims Playwright's multi-line call
  log out of the warn line and the event. Audited the collector too: a tile that dies is caught
  in `_collect_links` (`collect_failed` → "link collection stopped: … — opening what was found")
  and only re-raised when nothing at all was saved — already graceful (#6611 this morning), left
  alone. Tests: `tests/test_w103_place_nav_failure.py` (5 — four fail on the old code: retry-once
  opens, twice skips and the lane finishes with the stub re-openable, five in a row raise the last
  error, a success resets the count; plus the dead-browser relaunch path). 207 pass / 1 skipped.
  VERSION 1.7.9. Agents pick it up on their next auto-update.
- [x] **W102** `wa_verify.py` / `browser_fetch.py` / `fdcount.py` (CRM T545) — `[Errno 24] Too many open files`.
  `2 - MAC` (Python 3.14, 4 WhatsApp accounts in parallel), job #6619 / local 29: the WhatsApp lane
  started 05:50 UTC and at 08:09 every slice failed with Errno 24, then `lane whatsapp failed`, then
  Playwright's `Future exception was never retrieved — OSError(24)` on every later driver start
  (696/931 numbers done; discovery, whose browser was already up, kept going). macOS caps a process
  at 256 open files; Windows has no cap, so a slow leak was invisible on the four PCs (0 lines) and
  fatal on the Mac (8 lines in 2 days). Every Playwright sync session is a driver process with two
  pipes plus its own asyncio loop (kqueue + self-pipe) ≈ 5 descriptors, and the lane starts one per
  slice per batch. Traced every launch site for a matching stop and found three paths without one:
  (1) `wa_verify.py:488` `pw = sync_playwright().start()` ran BEFORE the `try`, and the target
  expansion between them writes sqlite (`set_wa_verify`, the progress callback) — a `database is
  locked` there (4 slices + 3 lanes on one WAL file) left the driver, pipes and loop alive for the
  rest of the agent; (2) `browser_fetch.py:236` `BrowserFetcher.__init__` raised on the 90 s boot
  timeout but its worker thread kept launching, then parked on `_jobs.get()` for ever inside
  `with playwright` with nobody holding a reference to close it — one driver + one Chrome per
  enrichment batch that booted slowly (`enrich_places` builds a fresh fetcher per batch, and a
  busy-profile evict + retry is two 75 s launches > 90 s on a Mac already running five Chromes);
  (3) `wa_verify.py:649` `pw.stop()` was unguarded in the `finally` — Playwright 1.58 marks the
  session exited BEFORE `loop.close()`, so a stop that raised kept the loop's descriptors and hid
  the slice's real error. Fixes: the driver starts inside the `try` and only when there are
  targets; contexts and `stop()` each close in their own try/except (a failed stop is logged);
  a timed-out `BrowserFetcher` marks itself closed and queues the stop sentinel so the late worker
  releases its context and Playwright; a pinned slice (`account=`) now ENDS when its account is
  logged out or drops mid-run instead of relaunching the unlinked profile (a launch + 40 s wait)
  for every remaining number. Instrumentation: `webscraper/fdcount.py` (`fd_count` — psutil if
  present, else `GetProcessHandleCount` / `/proc/self/fd` / an `fstat` sweep on macOS; `fd_limit`,
  `fd_status`, `raise_fd_limit`) — `fd=<open>/<limit>` is logged at every WhatsApp batch boundary
  (`WhatsAppLane._work`, also in the job log line) and when a verify slice ends. Belt: `run_agent`
  raises the soft `RLIMIT_NOFILE` to min(4096, hard) on POSIX and logs `open-files limit raised
  256 -> 4096`; `run-agent-loop.sh` runs `ulimit -n 4096`; the launchd plist gains
  `SoftResourceLimits NumberOfFiles 4096` (re-run `install-agent-autostart-mac.sh` on the Mac);
  `healthcheck` gains `fd_limit` (warns under 1024; "no limit" on Windows); `MAC-SETUP.md` updated.
  Tests: `tests/test_w102_fd_leaks.py` (11 — six fail on the old code: unguarded stop, driver
  before expansion, no-targets driver, both pinned-slice exits, the boot-timeout orphan; plus the
  launch-failure teardown, a context that will not close, Relauncher close-before-open, fdcount,
  healthcheck). 202 pass / 1 skipped. VERSION 1.7.8. Not fixed: Playwright's own
  `sync_playwright().start()` leaks its event loop when the driver cannot be spawned — the
  post-exhaustion amplifier behind the repeated "never retrieved" lines, harmless once nothing leaks.
- [x] **W101** `agent.py` (CRM T538 follow-up) — the parked Stop (W75) never flagged the running job.
  Its branch in `_poll_command` wrote `store.update_job(cur, stop_requested=1, …)`, but the command
  thread has no `store` (the loop's one is a local of `run_agent`, and sqlite connections are
  thread-bound anyway) — a `NameError` swallowed by the branch's own `except`, so `stop_requested`
  was never set on Stop and the lanes only halted once the CRM's cancel came back through
  `cloud.progress()` on a later tick. Now the branch opens its own `Store()` (as `_cloud_job_id` does),
  writes `stop_requested=1` + the message and the job log line, and closes it. Test:
  `tests/test_w100_defer_update.py::test_stop_flags_the_running_job_in_its_own_store` — runs the real
  `_poll_command` stop branch against a temp DB with a fake worker holding `current_job` and asserts
  the flag, the message and the `done` ack. 191 pass / 1 skipped. VERSION 1.7.7.
- [x] **W100** `agent.py` (CRM T538) — `update` / `restart` wait for the running job. Both end in
  `os._exit`, so one landing mid-job killed the in-flight Chromes, threw away the WhatsApp batch and
  cost a full boot (job #1618 on `1 - PC`, 2026-09-10 01:22: the restart itself was survivable —
  `_requeue_orphans` resumed the job — but the roll script's pause three minutes later cancelled it).
  Now `_should_defer(cmd, current_job)` parks either command while `worker.current_job` is set: the
  CRM command is closed as **done** with result `deferred — will update after job #<cloud id> finishes`
  (`_defer_command`, cloud id from `jobs.cloud_id`; the CRM never re-sends a done command, so nothing
  waits on a second request) and the name is kept in the one-slot `_DEFERRED_CMD`. The main loop calls
  `_run_deferred(cloud)` right after `_tick` — the job boundary, once the finished job's final status
  and leads are pushed — and from the standby branch (a Stop that parked the machine also stopped the
  job it was waiting for); it waits while the command slot is busy (a wa_login QR must not die either),
  clears the slot BEFORE running so nothing runs twice, and a failed pull is logged once and dropped
  (press Update agent again on the now-idle machine). The old inline `update` body became
  `_do_update(cloud, cmd_id | None)` and `restart` became `_do_restart(cloud, cmd_id | None)` — the
  command loop passes the id (closes the command before exiting), the deferred run passes None and only
  logs. `stop` / `start` / `checks` / `wa_*` / `rename` / `relocate` unchanged. Tests:
  `tests/test_w100_defer_update.py` (8: the decision, the result line, the boundary run, the busy slot,
  once-only, and `_poll_command` end to end with a fake cloud). 190 pass / 1 skipped. VERSION 1.7.6.
- [x] **W99** `store.py` (CRM T536) — W97's one-retry cap never fired. `wa_checks` is keyed
  (job_id, place_key, number) and `record_wa_check` UPSERTs — a second look overwrites the first
  row — so W97's `COUNT(*) >= 2` settle rule counted a row that could not exist: an 'unknown' was
  re-offered on EVERY poll and a WhatsApp lane could loop on its unknowns instead of finishing
  (1.7.4 was live on all five agents). Now `wa_checks.checks` (migrated in, default 1) is bumped
  by the upsert, which keeps the newest verdict / account / time; a number is settled by a yes/no
  verdict OR `checks >= 2`, and only an 'unknown' with `checks < 2` goes to the retry list (still
  after every fresh number). The `wa_numbers` summary on `places` becomes
  `[{number, source, verdict, checks}]` so the CRM (`lead_gen_job_outstanding`, the lane card)
  applies the same rule: no job is Done while a number is undecided, and undecided means "not
  yet looked at twice". Tests: `tests/test_w99_wa_unknown_twice.py` (3). 182 pass. VERSION 1.7.5.
- [x] **W98** `server.py` (CRM T535) — discovery finishes its own stubs. A run that opened every link could
  still end "completed" with places saved from the feed card whose panel never rendered (#6611:
  795/795 opened, 103 stubs, #6610: 4) — only a CRM re-run with `discovery_pending` ever reopened
  them, so the CRM's outstanding check flipped the job Incomplete. The pending-links pass is now a
  helper (`_open_pending`) shared with the `discovery_pending` branch; after the areas loop, when the
  clock has not run out and no stop was asked for, `reopen_stub_links` + one pass over them (at most
  once per run, Maps headed as always — W65). The CRM side (T535) re-queues a finishing job itself,
  at most twice, when anything is still outstanding — `discovery_pending` when stubs remain, else
  re-enrich / re-verify — instead of marking it Incomplete. VERSION 1.7.4.
- [x] **W97** `store.py` (CRM T535) — one automatic retry for an 'unknown' verdict. `_wa_unchecked`
  used to treat a number with ANY `wa_checks` row as checked, so an unknown never healed inside a
  run (only the CRM's Re-verify). A number is now settled once it has a yes/no verdict OR two
  `wa_checks` rows; a number whose only row is 'unknown' is offered once more, after every fresh
  number in the batch. The 2-row cap is the bound the old docstring feared was missing.
- [x] **W96** `wa_verify.py` (CRM T535) — sync-aware decide. MI answered 'unknown' on 412 of 699
  checks (59 %), DELL on 83/131: the WhatsApp lane relaunches Chrome per 25-number batch, a real
  account re-syncs on every boot ("messages are downloading" at every batch boundary in the logs),
  and each send-URL goto is a full reload that can land on the sync splash / a blank page — 25 s
  later `_decide` gave up. Sessions were linked the whole time; the client was not ready. When
  `_decide` says unknown and `_boot_state` is syncing/blank, `_check` waits for the client once
  (`wait_boot`, ≤ 120 s), reloads the number and decides again — one retry, logged at info.
  `_CHECK_TIMEOUT_MS` unchanged. `agent.py::_flat` also ships `enrich_attempts` to the CRM now
  (the Edge Function accepts it since T535): rows the agent gave up on (dns, http_404, …) sat at
  attempts=0 in the CRM and counted as pending work forever (#51/#52).
- [x] **W95** `store.py` (CRM T534) — `wa_candidates` no longer offers a wa.me number with a leading 0
  as-is (no country code starts with 0): it is re-read as a national number for the lead's region
  or dropped. Job #30's "+090968645850" link answered "unknown" on every check and kept the job
  Incomplete; the CRM side (`lead_gen_job_outstanding`) now also treats a recorded 'unknown'
  verdict as checked. VERSION 1.7.3.
- [x] **W94** `wa_verify.py` (CRM T533) — the PC's Start session died the same way as the Mac's: WhatsApp
  Web sat on its OWN sync splash ("Don't close this window. Your messages are downloading.") for
  minutes after a headless run / browser switch, and the boot waits (90 s login, 40 s check) only
  looked for the chat list or a QR — so a linked, syncing session read as "never rendered" (W70
  wipe, W65 unlink). `wait_boot` now tells chat / QR / syncing / blank apart: a sync splash keeps the
  wait alive up to `WA_SYNC_MAX_SEC` (360 s), login treats it as linked and keeps the profile, a job
  skips the account for the run (`WaUnavailable`), the probe answers unknown (90 s cap). The
  bundled-Chromium retry crashing at launch on a Chrome-upgraded profile is caught (was a failed
  command). VERSION 1.7.2.
- [x] **W93** `wa_verify.py` + `store.py` (CRM T531) — the Mac's three accounts were marked "logged out" inside
  job #30: W91 had linked them with the bundled Chromium, W90 opened the same profiles with the
  installed Chrome for the job's checks, and that Chrome never renders WhatsApp Web there. The
  browser that painted a profile (QR or chat list) is now written into it (`.wa-browser`) and
  wins for every later open; a machine whose Chrome failed once prefers Chromium for new links
  (`.wa-browser-default`). Inside a job a visible window that shows neither the chat list nor
  the QR retries with the other binary, then raises `WaUnavailable` — the account is skipped for
  the run (`pick_wa_account(exclude=)`) and is never disabled or marked logged out for it; only
  a rendered QR means logged out. VERSION 1.7.0 (1.7.1 = this note).
- [x] **W92** `agent.py` + `wa_verify.py` (CRM T530) — Re-link felt slow: the idle loop slept the whole
  `poll_sec` (5–15 s) between command polls, and the login `goto` waited for WhatsApp Web's full
  `load` (assets keep streaming long after the QR is up). Commands are now polled every second
  inside every idle sleep (`_idle_sleep`), and the login navigation waits for `domcontentloaded`
  only — the QR / chat-list selector wait is the real gate. VERSION 1.6.9.
- [x] **W91** `wa_verify.py` + `agent.py` (CRM T528) — `wa_reset <label>` command: evict any Chrome on
  the profile, delete the profile dir and the store row, so the next wa-login is a clean QR. And the
  W70 wipe-on-never-rendered rule now retries once with the bundled Chromium before wiping — the
  Mac's `main` was wiped three times in an hour by that rule while the installed Chrome would not
  paint WhatsApp Web. `tests/test_wa_reset.py`. VERSION 1.6.8.
- [x] **W90** `wa_verify.py` (CRM T522) — Re-link died with `launch_persistent_context: Target page,
  context or browser has been closed`: verify/probe opened profiles with the installed Chrome 152,
  login with bundled Chromium 145, and Chrome upgrades a profile's databases on open so the older
  build refuses it afterwards. Every WhatsApp launch now uses ONE browser — installed Chrome when
  present (`_chrome_channel()`), bundled Chromium otherwise; without Chrome, `headless` degrades to
  `hidden`. (1.6.5 shipped without this code — a patch assert failed silently.) VERSION 1.6.6.
- [x] **W89** `wa_verify.py` + `config.py` (CRM T521) — the random pause between two numbers on a
  session drops from 3–8 s to **1.5–4 s** by default and becomes per machine: `WA_DELAY__<DEVICE>`
  = "<min>-<max>" from the CRM Systems card (or `WA_DELAY` in .env), read at call time (cloud
  config lands in os.environ after `settings` is built). Floor 0.5 s. `tests/test_wa_delay.py`.
  VERSION 1.6.4.
- [x] **W88** `wa_verify.py` + `server.py` — the before/after-job probe (`account_status`) now launches
  the installed Chrome `--headless=new` (the W86 headless kwargs) instead of headless Chromium, so
  it answers in ~5 s instead of "unknown" after 40 s. And W82's 20-minute skip never worked:
  `timedelta` was not imported in server.py, so the skip raised before it could skip (caught by
  the outer try) and every job boundary still paid 40 s per account. VERSION 1.6.2.
- [x] **W87** `wa_verify.py` — hidden mode also minimises the window through CDP (`Browser.setWindowBounds`
  windowState=minimized): off-screen was honoured (OS rect stayed at -32000) but the window kept a
  taskbar / Alt-Tab entry, which read as "hidden is not working". Headless mode has no window at
  all. VERSION 1.6.1.
- [x] **W86** `wa_verify.py` (CRM T520) — per-machine WhatsApp window mode `visible | hidden | headless`
  (`WA_WINDOW__<DEVICE>` from the CRM Systems card, `WA_WINDOW` in .env). Hidden = installed
  Chrome at `--window-position=-32000,-32000`; headless = installed Chrome `--headless=new`.
  Probe 2026-09-09 on the PC's spare1: chat list in 6 s / 5 s — headless CHROMIUM is what never
  rendered (W65). Non-visible launch that shows neither chat list nor QR falls back to visible
  for that account. `tests/test_wa_window_mode.py`. VERSION 1.6.0 (bump script rolled 1.5.9 → 1.6.0).
- [x] **W85** `agent.py` — `_poll_command` returned while the previous command thread was alive,
  with no age limit: a `wa_login` whose Chrome never came up on the Mac held the slot for an
  hour and every later command (update, restart, wa_rename, even Start) sat 'requested'
  forever. A thread older than `CMD_MAX_SEC` (15 min) is abandoned, reported to the CRM as
  failed, and the poller moves on. `tests/test_cmd_stuck.py`. VERSION 1.5.9.
- [x] **W84** `agent.py` — `wa_rename` died with `cannot access local variable 'wa_verify'`: the
  `wa_login` branch imports `wa_verify` inside the handler, which makes the name local to the
  whole function, so the rename branch needed its own import. VERSION 1.5.8.
- [x] **W81** `lanes.py` (CRM T500) — a re-run whose websites choice is "Skip — mark done"
  settled its leads only AFTER the W76 wait-for-WhatsApp loop, so the enrichment lane sat
  "running 575 / 575" for the whole WhatsApp run (job #1631). The skip is answered first now.
- [x] **W82** `server.py` (CRM T499) — the before/after-job WhatsApp probe is a headless page
  load with a 40 s ceiling per account, and WhatsApp Web rarely renders headless on these
  profiles (W65): 80–160 s between jobs answering "unknown". A profile the lanes saw in the
  last 20 minutes is taken as read; only stale ones are probed.
- [x] **W83** `server.py` + `agent.py` (CRM T501) — finished jobs reached the CRM as **Error**
  ("discovery: completed · enrichment: completed · whatsapp: completed"): the final status was
  written only after the probe + Supabase push, the stall watchdog (no counter / log for
  120 s) stopped the already-finished job, and `stopped` mapped to cloud `error`. Now: status
  is written before the housekeeping; the watchdog ignores a job whose lanes have all ended;
  `stopped` with every lane ok reports `done`. VERSION 1.5.7.
- [x] **W80** `wa_rename` agent command (CRM T489) — `arg` = `<old>><new>`: renames a WhatsApp
  account's profile dir (`data/wa-profiles/<name>`) and its `wa_accounts` row (+ `wa_checks`
  history) so a number can be called what it is instead of main/spare1. `wa_verify.rename_account()`
  refuses: bad name (lowercase/digits/-/_ ≤30), same name, target taken, unknown source, a job in
  flight on this machine, or a login window open on either name; evicts a Chrome holding the old
  profile first. Tests `tests/test_wa_rename.py` (2). VERSION 1.5.6.
- [x] **W78** `lanes.py` — **2-session mode had never verified a number.** W76's slice
  threads were handed the LANE's `should_stop` and `on_wa`, both bound to the lane thread's
  sqlite connection → `ProgrammingError: SQLite objects created in a thread can only be used
  in that same thread` on the first `should_stop()`; both slices died, `raise errors[0]`,
  lane reason `error:SQLite…` (1 - PC job 36, right after the "2 WhatsApp sessions in
  parallel" line). Behind it a second crash: the parallel result was `{capped}` only and the
  summary note reads `res['yes']` → KeyError. Now every slice gets `make_on_wa(st)` + a stop
  poll on its own Store, and the results are summed. Test:
  `test_parallel_whatsapp_slices_never_touch_the_lane_threads_sqlite`. VERSION 1.5.4.
- [x] **W77** `lanes.py` — linking a second number from the CRM ("WhatsApp login", arg `spare1`)
  while a job ran ENDED that job's WhatsApp lane: the rotation reached the account being
  scanned, `_ensure_session` raised `WaNotLoggedIn("a WhatsApp login is open")` (correct), and
  the lane returned `wa_not_logged_in` for good — seen live on `1 - PC` job 36 at 03:51 UTC,
  the new number never used until a restart. Now the lane pauses while
  `wa_verify.login_in_progress()` (up to `WA_LOGIN_WAIT_SEC` 240 s; the QR window itself
  times out at 2 min) and continues the same batch. Test:
  `test_whatsapp_lane_waits_out_an_open_login_instead_of_giving_up`. VERSION 1.5.3.
  Context: the CRM's `wa_parallel__<device>` save had been failing on the
  `lead_gen_settings_key_check` constraint (CRM migration 20260909T0900); parallel sessions =
  min(setting, linked accounts) — a machine with one linked number runs one session whatever
  the setting says.


## Session 2026-09-04 — bug reports (CRM tasks.md T336/T338): orphaned Chrome windows + lane auto-retry

| # | What | State |
|---|---|---|
| **W56** | CRM T398 (2026-09-06/07): "review all blocked websites for web scraper agents and improve webscraper as well" + "find all websites from all jobs that have run till now, and make a list of websites that we can use to improve web scraper" | `[x]` 2026-09-07 — **Audit** over 19,463 enriched CRM leads (16,563 distinct sites): 1,445 failures = dns 35% · network 24% · 404/410 15% · timeout 10% · deny-body `blocked` 5% · 5xx 4% · 403 2.5% · odd 4xx 3% · Cloudflare walls 1.6% · recaptcha/429 <1%; plus **1,434 domains marked done with nothing extracted**. Re-probe of 198 failed domains from this PC: 34 read fine by plain httpx now (transient timeouts/network/5xx), curl_cffi chrome rescued 4/20 403s, safari/firefox identities added 0, www-toggle rescued 0/30 dns; every `blocked`/`cf_*` left is a Cloudflare JS challenge page (needs the browser), 403s split 13 Cloudflare / 1 Akamai / 1 Sucuri. Browser diagnostic (own profile, 11 sites): 5 read, 3 still walled, **2 lost to a `page.content()` race** during a redirect. done-but-empty sample (72): **47 had website phones in the local DB that never reached the CRM** (`site_phones` was not in the sync row), 6 were JS-only shells, JSON-LD added phone on 22 / email on 1, ranked contact page added email on 4. **Deliverables:** `docs/test-sites.csv` (all 16,563), `docs/test-sites.md` (curated per blocker, with expectations), `scripts/regress-sites.py` (runs the real ladder over the list, totals per section, `--json` for before/after). **Fixes (all with tests, 152 pass):** `network` split into `tls` / `reset` / `refused`; Cloudflare 1020/1015 body → `cf_deny` (static IP deny — no tier is spent on it unless a proxy pool exists; browser tier classifies it too); 429 backs off once (Retry-After); www. ⇄ bare host variant tried once on host-level failures; JS-only shells (`is_js_shell`) go straight to the browser; JSON-LD email/telephone/sameAs read (`extract_structured`); contact links ranked contact > about > find-us; browser tier waits out a page that is still navigating instead of storing `network`; `site_phones` now rides the CRM sync; optional `ENRICH_TLS_ROTATION` (off by default — measured +0). **Measured with `scripts/regress-sites.py` on the curated list (115 sites, headless, home IP): 71/115 pass; on the 64 previously-failed sites the old-code probe could also see, the old httpx+tls path read 18, the new full ladder reads 34 (httpx 16 · tls 5 · browser 13); done-but-empty 8/15 now yield a contact (7 phones, 1 email); dead stayed dead 13/15 (`rsindustry.in`, `karishmatiles.com` came back — move them); clean 14/15. Still failing: 13 `blocked` = Cloudflare JS challenges the HEADLESS tier does not pass (the agents run headed Chrome, which does), 3 × 409, 3 × 402 expired hosting, a few 5xx.** CRM side (T398): Enrich-issues dialog gained `cf_deny` / `tls` / `reset` / `refused` buckets and a per-bucket **Retry these N windowed** button (scoped `reenrich` + `place_keys`, headed). |
| **W55** | T397 (2026-09-06): the Mac showed ONE Chrome window with ~12 `about:blank` tabs + "Restore pages? Chrome didn't shut down correctly" while running headed jobs; "again mac agent opened blank chrome tabs that got stuck => check why is this happening and fix this issue => if its blank then close it" | `[x]` 2026-09-06 (`1.2.7`→`1.2.8`: the orphan test is now "holder not descended from this agent process" — its parent is the old Playwright node driver, not launchd) — **root cause (from the Mac's own device log):** 15:30 UTC a real-Chrome launch for the enrichment browser tier hung; `BrowserFetcher` gave up at its 90 s `BOOT_TIMEOUT_SEC` while Playwright's launch timeout is 180 s, so the Chrome that came up at 15:32 belonged to nobody and kept `fetch-profile` locked for the rest of job #48. Every later launch on that profile (16:07, 16:08, 16:38, 16:44, 16:46, 16:48, 16:53, 17:04 …) was swallowed by Chrome's process singleton — the running instance opens the new launch's start URL, `about:blank`, as a NEW TAB and the launcher dies with `Opening in existing browser session` — one blank tab per collision, and the bundled-Chromium fallback then hit `ProcessSingleton` too, so the browser tier was dead from 16:01 on (every 403 after that has no browser retry). The tabs are NOT abandoned navigations: the page that would have loaded the site never existed. The restore bubble: `--disable-session-crashed-bubble` is a dead switch in modern Chrome, and the agent's `os._exit` restarts kill Chrome hard so every profile reads as crashed. **Fix (`browser_recovery.py`):** `is_profile_busy` + `kill_profile_holder` (SingletonLock → PID, SIGTERM/SIGKILL, anchored `pkill -f`, lock files cleared) + `reap_orphan_browsers` (stale lock cleared, live holder whose parent is gone = orphan, killed) + `close_blank_pages` + `mark_profile_clean` (Preferences `exit_type=Normal`, `restore_on_startup=5`) + `RESTORE_BUBBLE_ARGS` (`--hide-crash-restore-bubble`). `Relauncher(profile_dir=…)` evicts a busy profile's holder and retries once on `open()`, evicts the zombie before every `recover()`, prunes blank tabs after every open. `browser_fetch`: launch `timeout` = 75 s (< the caller's 90 s), busy profile no longer falls back to bundled Chromium, `close()` kills the Chrome when the worker does not stop in 30 s, blank tabs pruned before every goto, orphan sweep before boot. `maps` / `wa_verify`: restore-bubble args + clean-exit prefs on every persistent launch, Relaunchers know their profile dir. `agent.py`: `reap_orphan_browsers(known_profile_dirs())` at start, `_close_browsers()` before each of the four `os._exit(0)`. 13 new tests (`tests/test_browser_recovery.py`), 136 pass / 1 skipped (symlink test, Windows). |
| **W54** | CRM-side audit (T364/T365): job #45's numbers reconciled exactly against the CRM (4997 / 4304 / 7241), but the data under them had four faults | `[x]` 2026-09-05 (`1.2.4`) — **(1) country:** `maps.py` took `country_from_address(address) or country`, and a service-area listing has no address, so with the job country unset it fell to `settings.default_country` = `IN` — 808 London businesses with +44 numbers on #45, 839 on #46. An international-format phone (raw starts with `+`) now names the country ahead of that fallback (`region_of_phone`); a national number is deliberately NOT trusted for this, it would launder the same mistake. **(2) far stubs:** the collector's stub row was already streamed to the CRM before the opener rejected the place as outside the radius, and `drop_stub` DELETEd it locally — the CRM kept a blank row forever (3 on #45, 4 on #46, 15 across six jobs), and every COUNT(*) on `lead_gen_results` was off by that. `drop_stub` now marks `detail_status='far'` and `agent._flat()` turns such a row into `{place_key, _delete: true}`; the CRM's `sync` action (redeployed) deletes it. Every "real place" reader already filtered on `COALESCE(detail_status,'done')='done'`, so `far` is invisible to the lanes. **(3) models:** OpenRouter dropped `openai/gpt-oss-20b:free` (404), NVIDIA retired `meta/llama-3.3-70b-instruct` (410) — `research.py` defaults now `nvidia/nemotron-3-super-120b-a12b:free` / `openai/gpt-oss-20b`, both read off the live catalogues. Cerebras 402 = no credit (not code). **(4) unknowns:** #46's WhatsApp Web on the ASUS timed out for two windows and left 503 `unknown` verdicts counted as done; `_wa_unchecked` never re-offers a number with any `wa_checks` row, so only the CRM's re-verify path (`_reverify_wa`, which re-tries `unknown`) clears them — the CRM now has a button for it. ⚠ Config → env happens once at agent start (`agent.py:667`) — restart every agent for the model ids. |
| **W53** | CRM-side ask (T359): "same for re-enrich websites and resume job on some other system" — resume a re-enrich/both re-run on an agent that never ran the job before | `[x]` 2026-09-04 — new `_hydrate_enrichment_from_cloud()` in `agent.py`, called from `_tick()`'s brand-new-local-job branch when a claimed `reenrich_only` (non-`discovery_pending`) job has no local mirror on this agent yet. Fetches `cloud.results()` (the same narrow endpoint `_reverify_wa` already uses safely), `upsert_place()`s each row, patches `enrich_error` (not a `Place`/`PLACE_COLS` field) via a follow-up `UPDATE`. Verified safe against real risk, not assumed: `_flat()` drops None/"" fields before every `cloud.sync()` call, and the CRM's `sync` handler is a documented partial patch (absent column = untouched) — so a hydrated row's missing lat/lng/category/socials can never wipe what the CRM already has when this job later syncs back up. `Place.detail_status` defaults `"done"`, correct for every synced row. **Deliberately NOT built for discovery**: `job_links` (which Maps links are still unopened) is confirmed never synced to the CRM — nothing to rebuild `discovery_pending` from; `discovery_missed`/`discovery_more` (fresh searches) weren't re-examined this pass either, left pinned same as before. **Known gap**: local `wa_checks` (per-number WA history) also never syncs, so a hydrated `both`-mode run's WhatsApp lane re-checks already-decided numbers — wasted daily-cap budget, not a correctness bug. New `tests/test_agent_hydration.py`, 6 tests, mocked `cloud.results()`, temp sqlite. `python -m pytest tests/ -q -k "not cloud"` → 104/104 (98 prior + 6 new). |
| **W52** | Mac agent opened many orphaned `about:blank` Chrome windows over time, lagging the machine (bug report, screenshots); plus a follow-up "add logic to restart and try again" ask, and later "add more details in logs and how we can fix it" | `[x]` 2026-09-04 — root cause: `wa_verify.py`'s `_ensure_session._open()` and `login()` launched a persistent Chrome context then called `page.goto()` with no try/finally; a goto that threw (offline, DNS hiccup, WA down) skipped `ctx.close()` and left a real Chrome process sitting at `about:blank` forever. Both now close the context on any failure. `_check()`'s per-number WhatsApp goto no longer treats a plain `net::ERR_CONNECTION_CLOSED`-class navigation error as fatal (it was being mis-routed past `is_closed()`'s "browser died" check straight to `raise`, killing the entire WA lane on one flaky request — the exact screenshot: 133/2894 numbers checked over 2h46m, then Failed): it now retries navigation on the same page up to 2 times before giving that one number an `unknown` verdict and moving on. **Tried and reverted:** a blanket `Lane.run()` retry-the-whole-lane wrapper (`MAX_LANE_RETRIES=2`, 15s backoff) — the test suite caught that it broke `test_crashed_feeder_releases_the_lane_waiting_on_it` and `test_enrichment_bails_instead_of_looping_on_a_stuck_queue` (a lane that fails deterministically must give up fast, not get blindly re-run 3×, per this file's own "a hot infinite loop is a much worse failure than giving up"). Removed; retry stays at the per-number/per-browser-crash grain above, which each lane already had. **Error messages:** `_ask_openai_compat`'s except-block (`research.py`) now explains AI-provider HTTP errors instead of just the code — 404 means the model id doesn't exist on that provider any more (fix: pick a different model in Lead Finder → AI APIs), 429 is a quota/rate limit, 401/403 a bad key, 400 includes the provider's own message. `lanes.py`'s `_enrich_line` similarly expands `enrich_error` tokens (`dns`, `timeout`, `http_404`, Cloudflare variants, …) into a plain sentence + whether retrying could ever help. 98/98 tests pass. |

## Session 2026-08-27 — Vivobook install: wrong python, closing window, wrong folder

| # | What | State |
|---|---|---|
| **W51** | CRM T263 — verify WhatsApp for CRM **leads**, not just Lead Finder results | `[x]` 2026-08-29 — `_reverify_wa(..., leads_verify=True)`: the job's rows come from the CRM `leads` table (one candidate per lead, `whatsapp_number ?? phone`, source `leads`), so no `wa_candidates` expansion and no source-demotion on a miss — the Edge Function writes `wa_verified` / `whatsapp_number` / `wa_verified_at` straight back onto the lead. Dispatched from `_tick` when the claimed job carries `leads_verify`. Same engine, delays and account rotation as the Lead Finder lane (8-20 s/number, headed WhatsApp Web session per account). **Agents need Update** to pick this up. v1.1.4. |
| **W50** | "does it cover every inch of that 50 km?" — it did not: a fixed 2 km grid capped at 150 tiles only searched the central ~22 km of any big circle | `[x]` 2026-08-27 — adaptive quadtree in `run_scrape`: coarse pass over the WHOLE circle first (tile = max(2, radius/8) km → 89 tiles at any radius ≥ 20 km), then every tile whose feed hit Maps' ~110-result cap (`SPLIT_AT = 100`) is split into 4 half-size tiles (parent 1.6×tile square → children at ±0.4×tile) and re-searched, down to 0.5 km; children outside the circle / already seen are skipped; `MAX_STEPS = 6000` safety. `steps` grows while walked (index by hand), tile zoom per tile size. New `tile_split` event → job log "tile N was full (hits at X km) → split into 4 tiles of Y km". Reality check: searches = tiles × keywords — 22 keywords × 89 coarse tiles ≈ 1,958 Maps searches (~2–3 h) before any split; big radii need a big max-minutes or fewer keywords. v1.1.3. |
| **W49** | Radius cap 300 km → 500 km (CRM T235 raises the map slider from 50 to 500) | `[x]` 2026-08-27 — `maps.py` clamp + `server.py` JobIn `le=500`. Tile grid scales with radius²: 500 km ≈ 100× the tiles of 50 km — pair with a max-minutes budget. v1.1.2. |
| **W48** | Dell: "Update agent" dialog spun on queued with nothing to read; folder already on the new commit (root-repo pull updated the submodule) but the process stayed old; Re-check still said v1.0.7 | `[x]` 2026-08-27 — update handler narrates every step to the CRM log (`on <sha> (branch/detached HEAD…)`, `pulled …`, `pip install …`) and logs the failure at error level; every failed command ships its log lines BEFORE `command_done`; `unknown command` (old agent asked for `restart`) is logged with "Update agent first". Version is read once at start (`healthcheck.AGENT_VERSION`) → a pulled folder + old process reports the old version until restarted; the CRM `⚠ outdated (already pulled — restart)` hint is exactly that case → new **Restart agent** button (CRM T234). v1.1.1. |
| **W47** | Dell: `update` failed with "You are not currently on a branch" (detached HEAD) so the stuck agent could not be restarted remotely; user rule: a job whose worker does not start in 5 min must stop with a reason | `[x]` 2026-08-27 — `update` now does `git fetch origin main` + `checkout -B main origin/main` when HEAD is detached (same cure as the installer) before `pull --ff-only`. New `_fail_unstarted()` in the agent loop: any mirrored job still `queued` after `START_GRACE_SEC` (5 min) → local `phase=error` + `cloud.done(…, "error", reason)`; reason names the cause it can see (worker thread dead / worker busy with local job #N / never picked up — browser launch or SQLite lock hung) and tells the user to restart the agent + Re-run. CRM shows it as the red `error` tag + message (no CRM change needed). v1.1.0. |
| **W46** | Dell Vostro: job #32 claimed at 07:25:38 UTC, then total silence (0 job logs, 0 results, agent heartbeat + self-check fine) — nothing to read from the CRM | `[x]` 2026-08-27 — visibility + remote restart: worker logs `job #N starting: <query> near <location> (headless=…)` and maps logs `launching headed/headless Chrome (profile …)` right before `launch_persistent_context` (the step that can hang with no output); new agent command `restart` (exit, supervisor relaunches, `_requeue_orphans` resumes the job). v1.0.9. Dell gets it via **Update agent** (pull + restart) — which also un-sticks #32. |
| **W45** | Dell Vostro install: red `NativeCommandError` at `install-agent.ps1:142` right after "Done", QR step never ran, "WhatsApp accounts: none" | `[x]` 2026-08-27 — the "already linked?" python probe writes a traceback to stderr on a fresh box (agent just started in step 6 holds `data/leads.db` → most likely `database is locked`); under `$ErrorActionPreference=Stop` PowerShell 5.1 turns native stderr into a terminating error and `2>$null` does not stop that. Probe now runs with EAP=Continue inside try/catch, parses only a `0`/`1` line, any failure = "not linked" → continues to the 7/7 QR scan. v1.0.8. Dell needs a re-run (re-runs skip clone/venv, land on the QR). |
| **W44** | ASUS install showed "Done" but never appeared in the CRM; rename left a twin row; CRM wants to move an agent's folder remotely (CRM T221) | `[x]` 2026-08-27 — **autostart**: `install-agent-autostart.ps1` only *registered* the task (its "Once at now" trigger can already be past) → now `Start-ScheduledTask` right after. **installer proof**: step 6 waits up to 60 s for a `webscraper agent` process and tails `data/agent.log` — green only on "agent up", else the tail + what to run (both .ps1 and .sh). **new commands** `verify_folder <path>` (`_inspect_folder`: exists / holds scraper / empty / creatable / file / no drive, answered in `command_result`) and `relocate <path>` (`_relocate`: copies `data/` incl. WhatsApp profiles if the target has none, launches our own installer detached with `-Dir`/`--dir` + `-SkipWaLogin`, `command_done` first, then `_exit`). v1.0.6. |
| **W43** | CRM Re-check shows nothing while it runs (CRM T220) | `[x]` 2026-08-27 — the `checks` command now runs `run_checks()` inline in the command thread, logs one `check <name> OK/opt/FAIL <detail> -> <fix>` line per check (warn level for failures) plus a `self-check done: N/M fine, agent …` summary, ships the device log BEFORE `command_done`, and answers `self-check: N/M fine`. The report still rides on the next poll (`_checks_sent_at = 0`). v1.0.5 — machines need **Update agent** (or a restart) to narrate. |
| **W42** | Vivobook (`3 - ASUS`) "could not install": the installer had in fact finished 6/6 OK, but (a) the final hint said run `python -m webscraper wa-login main` → user ran bare system `python` → `ModuleNotFoundError: No module named 'typer'`; (b) "Press any key" closed the window before any WhatsApp link; (c) a run without `-Dir` clones a second copy to `%USERPROFILE%\hvt-lead-finder-agent` instead of using the mono-repo checkout already on disk | `[x]` 2026-08-27 — both installers gained **step 7/7: `wa-login main` runs INLINE** (headed QR window, 2 min) unless a linked account already exists on the machine (`wa_accounts` row + profile `Default/`); opt out with `-SkipWaLogin` / `--skip-wa-login`. Empty `-Dir` now **auto-detects**: the existing scheduled task's / launchd plist's working dir → a checkout holding `webscraper/agent.py` at or above cwd or the script → only then the `~/hvt-lead-finder-agent` default. Final hint points at `wa-login.bat` / the CRM "Start WhatsApp session" button and warns against bare `python`. v1.0.3 (rule 2026-08-27: bump VERSION on ANY change, not only agent code). **Hotfix v1.0.4 (08:10):** the 1.0.3 patch was written through a Python string, so `webscrapergent.py` shipped with a BEL byte (``) and the Mac sed's `` as SOH → Vivobook died at `Test-Path : Illegal characters in path`. Bytes fixed; both scripts now grep-clean of control chars, ps1 parses, `Is-Checkout` verified true/false. |

## Session 2026-08-26 — installer 404 → repo PUBLIC; Mac pip fix; CRM-driven wa-login; honest AI-research failures

| # | What | State |
|---|---|---|
| **W41** | Mac installer into the mono repo's `web-scraper/` died: "destination path already exists and is not an empty directory" (submodule `.git` is a FILE, so `-d .git` was false → clone) | `[x]` 2026-08-26 — both installers detect a checkout with `git rev-parse --is-inside-work-tree`, put a detached submodule HEAD on `main` tracking `origin/main` (else `git pull` — and the self-updating loop — refuse), pull; a non-empty non-git folder is used as-is if it holds the scraper, else a clear error. v1.0.2. |
| **W40** | Numbered agent versions (CRM T215): `1.0.1 → 1.0.2 … 1.0.9 → 1.1.0 … 1.9.9 → 2.0.0` | `[x]` 2026-08-26 — `VERSION` file at the repo root is the single source of truth (`AGENT_VERSION` reads it; `0.0.0` if missing); `scripts/bump-version.py` does the base-10 rollover. **Rule: bump before EVERY push, whatever changed (user, 2026-08-27)** — the CRM compares each machine's reported version with main's `VERSION`. Starts at **1.0.1**. |
| **W39** | Version per agent (CRM T214) | `[x]` 2026-08-26 — `agent.RUNNING_GIT` = commit the process started from, sent as `checks.running_git` on the heartbeat and in `/whoami`; `checks.git` stays the on-disk HEAD, so the CRM can say "on disk X — restart" vs "outdated — Update agent". |
| **W38** | CRM "Detect this PC" + agents predating remote commands (CRM T213) | `[x]` 2026-08-26 — agent (crm mode) serves `GET http://127.0.0.1:8766/whoami` → `{device, root, git}` with CORS + Private-Network-Access headers so the CRM page can tag the card it is running on; `AGENT_VERSION` bumped to `2026-08-26` (CRM gates command buttons on it); installers now stop any running loop/agent before starting so "run the installer again" = update + restart on machines too old to receive the `update` command. |
| **W37** | PC had 27 zombie `run-agent-loop.bat` shells + one 10:37 python on old code (the CRM buttons could not reach it); health `git` column misread as "running commit"; user wants install location shown / changeable | `[x]` 2026-08-26 — `timeout /t` blocks forever without a console under the scheduled task and the task re-fires every 10 min → `ping`-sleep in the .bat, `agent-autostart.vbs` quits if a loop is already alive; `healthcheck` reports `root` (install folder) for the CRM device card (T210). Note: `checks.git` is the on-disk HEAD, not the running process — only a restart loads new code. |
| **W36** | "Update agent" from the CRM (T209): `update` command → `git pull --ff-only` + `pip install -r requirements.txt` + report `updated a1b2c3d → e4f5g6h, restarting` + `os._exit(0)` so the supervisor loop restarts on the new code | `[x]` 2026-08-26 — only agents already on 2026-08-26 code poll commands; older ones (the VivoBook on `71680d4`) still need one manual restart, after which the loop self-updates. |
| **W35** | CRM asks: which machine does what + per-machine Logs + more AI providers (CRM T208) | `[x]` 2026-08-26 — `agent.py`: `_CrmLogHandler` buffers this process's log lines (INFO+) and the loop ships them each tick via new `agent_logs` action (≤200/batch, retry-on-failure, capped 500). `research.py`: provider chain — Gemini → Groq (`openai/gpt-oss-20b`) → Cerebras (`gpt-oss-120b`) → OpenRouter → NVIDIA (`meta/llama-3.3-70b-instruct`) → xAI (`grok-3-mini`) → OpenAI (`gpt-4o-mini`); first with a key, next on any failure; `AI_RESEARCH_PROVIDERS` / `AI_RESEARCH_MODEL_<NAME>` overrides; `counts.provider` says who answered. `healthcheck` lists all 7 keys. Keys reach the agent as `<NAME>_API_KEY` from the CRM Setup tab on start. |
| **W34** | Mac re-registered as `Unknown_26:e5:…` then `Unknown_ba:67:…` — a fresh device on every reboot (launchd hostname), orphaning pinned jobs + queued commands | `[x]` 2026-08-26 — `_device_name()` now persists its pick in `data/device_name` (order: file → `LEAD_FINDER_DEVICE` → `scutil ComputerName`/`LocalHostName` → hostname) so the label never changes again; new CRM commands `rename <new>` (writes the file + swaps `DEVICE_NAME` live) and `checks` (self-check now). CRM T207 has the Rename / Remove / Re-check / Start-WhatsApp buttons. |
| **W33** | Mac stuck at "waiting for Hardiks-MacBook-Pro.local to pick it up" after the Start-WhatsApp-session click — the Mac agent still ran install-time commit `71680d4`, so it never polled `command` | `[x]` 2026-08-26 — `run-agent-loop.sh` / `.bat` now `git pull --ff-only` + `pip install -r requirements.txt` before EVERY agent start (offline/diverged = run what is on disk), so a restart is an upgrade. One last manual restart per machine is needed to get THIS change: Mac `cd ~/hvt-lead-finder-agent && git pull && launchctl kickstart -k gui/$(id -u)/app.hvtechnologies.leadfinder-agent`; PC = restart the "HVT Lead Finder Agent" task. |
| **W31** | CRM can start a WhatsApp session on an agent machine (CRM T202): `agent.py` polls `command` each tick, runs `wa_verify.login(<label>)` in a thread (headed WhatsApp Web + QR on THAT machine), reports `command_done`, re-sends the self-check | `[x]` 2026-08-26 — needs the agent restarted on each machine to pick up the new code (Mac: re-run the installer one-liner or `launchctl kickstart`; PC: restart the "HVT Lead Finder Agent" task). |
| **W32** | Job #17 (Mac, Singapore clinics): AI research lane said "50 done" while every Gemini call 429'd (key out of quota) — CRM showed 0 summary / 0 owner and no reason. Website crawl itself was fine (50/50 sites, 34 emails, 45 IG/FB, 43 WA) | `[x]` 2026-08-26 — `research.py` now records the HTTP status per failure (`Gemini quota exhausted (HTTP 429) — replace GEMINI_API_KEY …`), `lanes.py` logs `AI research failed for N of M — <why>` per batch and ends the enrichment lane `error:AI research: <why>` when ≥ half the Gemini calls fail, so the CRM lane card reads Failed with the reason instead of Completed. Root cause (exhausted Gemini key shared with the WA chatbots) is the user's to fix: new key in Lead Finder Setup or the agent `.env`. |
| **W30** | Mac installer (screenshot 2026-08-26 11:41, `Hardik - MAC`, Python 3.14.4) got past the clone (W29 public flip works) then died at step 3/6 `python deps`: `ERROR: Invalid requirement: 'curl_cffi>=0.7': Expected a marker variable or quoted string` | `[x]` 2026-08-26 — root cause: three `requirements.txt` lines (`curl_cffi`, `patchright`, `psycopg2-binary`) used `;` to start an inline comment; pip parses `;` as the PEP 508 environment-marker separator, so the comment text was read as a marker and rejected. Changed all three to `#` comments (`pip install --dry-run -r requirements.txt` exit 0). Installer clones `main`, so the push is the fix — user re-runs the same install line on the Mac. |
| **W29** | One-click agent installer 404'd on both a Mac and a second Windows laptop (`iwr raw.githubusercontent.com/.../install-agent.ps1` → 404, then CommandNotFoundException on the missing file) | `[x]` 2026-08-26 — root cause: `hardikvij195/web-scraper` was still **private**, so both the raw download AND the `git clone` inside the script fail without auth (the long-known blocker). Scanned every tracked file for key material (JWTs, `sk_live`, `wsk_`, `rzp_live`): **none** — only `.env.example` is tracked, `.env`/`data/` gitignored. User approved → flipped repo to **public** via GitHub API (`PATCH /repos … {"private":false}`). Verified: raw URL now 200. User re-runs the same installer line on both machines. ⚠ Screenshot showed agent token `wsk_jPoT…g42R` in the command — hash-only server-side; re-mint from SaaS Settings if it ever leaks beyond a screenshot. |

---

## Session 2026-08-25 — concurrent discovery + every-number WhatsApp

Prompt (verbatim): "divide google discovery into 2 jobs => as it scraps the places, it adds
whatever info it has in the crm, it runs one more chrome tab to open those places one by one
and scrape reviews and more info => so 2 chrome tabs will run side by side for the google
maps scraper => and then as soon as each place comes in and updates in crm => websites
scraper starts and wa scraper starts side by side => make sure to check all nos in whatsapp
verification => the number we have got from google maps and all numbers we have got from
website".

### W28 — Google reCAPTCHA handling (was slipping through / not clicked)  [x]
`osbournepinner.com` served a Google reCAPTCHA "I'm not a robot" checkbox (NOT Cloudflare
Turnstile, which is all `_click_turnstile` handled). It slipped past `looks_blocked` (no
matching marker) so the challenge HTML was returned as a "page" with no contacts, and the
checkbox was never pressed. Added: reCAPTCHA markers to `_BLOCK_MARKERS`; `detect_cloudflare`
returns `recaptcha`; `cf_error`/`is_block` treat it as a block; `_click_recaptcha` presses
the anchor-iframe checkbox (same `ENRICH_CF_CLICK` gate) and BAILS if the image (bframe)
challenge appears — no solver crossed. 117 tests pass.

### W27 — installers take the CRM's Supabase URL (clone tenants)  [x]
`install-agent.sh --crm-url` / `install-agent.ps1 -CrmUrl` write `VITE_SUPABASE_URL` into the
agent `.env`, which `cli._crm_base()` already prefers over the HVT default — so the launcher a
CLONED CRM downloads points its agent at the tenant project. The CRM embeds its own
`VITE_SUPABASE_URL` in the launcher (CRM T184).

### W26 — concurrent discovery (collector + opener) + every-number WhatsApp  [x]
**Why.** `run_scrape` collected ALL links (tiles × keywords, up to `collect_until` /
`collect_target`) and only then opened places, so enrichment and WhatsApp — which poll the
`places` table — idled for the whole collect phase. Job #16: 96 min, 1,260 links, 0 places,
nothing in the CRM.

**A. Discovery = two Chrome tabs side by side** (`maps.py`). A **collector** thread runs
today's tile/keyword loop on `data/browser-profile` and, per tile, commits a stub `places`
row (`detail_status='pending'`: name, rating, review count, coords, maps_url from the feed
card) and then the `job_links` row — stub first, so the opener never picks a link whose row
is missing. The **opener** (the discovery lane's own thread, profile
`data/browser-profile-open`) takes `next_pending_link` in feed order → `scrape_place` →
`upsert_place` (now `COALESCE(excluded.c, places.c)` per column, so a NULL from the headless
panel keeps the stub's rating/reviews/coords) → `detail_status='done'`; it idles 2 s when the
queue is empty and ends when the collector is done and the queue is drained, or on
`should_stop` (Stop / Maps deadline), which also tells the collector to quit. Each thread has
its own Playwright, own `Store`, own profile; the collector never touches the lane's closures
(sqlite is thread-bound) — it reads `stop_ev`/`pause_ev` and queues events the opener drains
on the lane thread. `collect_until`/`collect_target` cap the collector only; the opener runs
to the deadline. Far-on-exact-coords → the stub is dropped again. `preset_links`
(`discovery_pending`, W21) seeds stubs+links and runs the opener alone. Enrichment queues only
`detail_status='done'` rows (`pending_enrichment`, `count_pending_enrichment`); old rows are
migrated to `'done'`. `eta._live_counts` discovery = (panels read, `jobs.disc_active`,
unopened links). Logs: `tile i/n: +k links, total m` per tile, the existing per-place line,
`collect_failed` / `browser_restart` as warnings. A search that fails with nothing opened
still raises (lane `error:`), not a silent "done".

**B. WhatsApp checks every number** (`store.py`, `wa_verify.py`, `lanes.py`, `agent.py`,
`enrich.py`, `extractors.py`). New table **`wa_checks(job_id, place_key, number, source
maps|wa_link|site, verdict yes|no|unknown, checked_at, account)`**, PK `(job_id, place_key,
number)`. `wa_candidates(row)` = WhatsApp link > Maps phone > every number the website
listed, deduped on digits (the `unverified` guess IS the Maps phone and collapses into it);
site numbers only once `enrich_status` has resolved, the Maps phone **immediately** — no
enrichment wait. Enrichment now stores **`site_phones`** (new `extract_phones`: `tel:` links,
then phonenumbers' VALID matcher over the visible text, ≤6, E.164 `+`). `pending_wa_verify`
/ `count_wa_pending` / `count_wa_done` are per NUMBER (place row + `number` + `source`); a
number with any `wa_checks` row is not re-offered in the run (an `unknown` used to loop).
`record_wa_check` re-derives the place: `wa_verified` = yes if ANY number is yes, no if all
checked are no, else unknown; `whatsapp_number` = first yes in wa_link > maps > site
(`whatsapp_source='verified'`); all-no clears an `unverified` guess; `wa_numbers` JSON
`[{number, source, verdict}]` on the row. `verify_places` takes one-number rows from the lane
or expands bare rows itself; callback is `(place_key, status, number, source)`. Log line:
`Name · +44… (maps|whatsapp link|website) → ON WhatsApp ✓ / not on WhatsApp ✗`. The WA
lane's done/total/queued are numbers. CRM re-verify (`agent._reverify_wa`) uses the same
candidates + aggregation (units = numbers) — but the CRM `results` action carries no
`site_phones`, so a re-verify covers Maps phone + WhatsApp link only; website numbers are
checked in the live job. `wa_numbers` rides in the sync row (`supa._COLS`): the CRM Edge
Function's `sync` whitelists `LEAD_COLS` and silently drops unknown keys, so it is harmless
there and becomes useful once the CRM adds the column (`set_wa` likewise ignores it).
`python -m webscraper wa-verify <job>` now iterates unchecked numbers.

**C. Tests + smoke.** `tests/test_w26_discovery.py` (+13): extract_phones; stub → fill via
COALESCE (+ `changed_at` bump for W20 streaming); pending_enrichment excludes stubs; old-row
migration; WA pending = Maps phone before enrichment, wa_link + site after, dedupe, verdict
aggregation and promotion order, unverified clearing; `_wa_line` wording; the real
`verify_places` with a fake WhatsApp page recording two per-number verdicts;
`_live_counts` discovery = (1, 1, 2); and `run_scrape` with a fake Playwright: the opener
fills tile 1 while tile 3 is still collecting, every place existed as a stub before its
fill, feed-card name/rating survive; preset_links never starts the collector; Stop ends both
threads in < 5 s. **104 → 117 pass.**

Smoke (real Maps, headless, temp store + temp profiles, 2 keywords `cafe, bakery`, 1 km
radius around Koregaon Park, `max_places=8`, delay 2 s):

```
   0.77s  center 18.5362,73.8939 z15
  28.77s  collector tile 1/2: +8 links, total 8      ← limit reached on tile 1
  31.01s  opener   opening ChIJqUxT…                ← opener starts while the collector is finishing
  32.39s  opener   filled 1/8 'Cafe - The Voyage' · +918596950267
  32.39s  collector DONE — 8 links (far 4)
  35.72s  opener   filled 2/8 'Cafe MAPLE'
  …
  52.86s  opener   filled 8/8 'Cafe Soussol' · +919112372777 · https://soussol.in/
places: 8  detailed: 8  links: (8, 8) — every row has changed_at set, i.e. the fill was an
UPDATE on a pre-existing stub (only the UPDATE trigger writes changed_at)
WA numbers checkable right now (Maps phones, before enrichment): 6
```

Unlimited variant (`max_places=0`, stop after 10 fills) — the second keyword's tile is
collected while the opener is already opening the first keyword's places:

```
   2.46s  center 18.5362,73.8939 z15
  22.46s  collector tile 1/2 (cafe): +17 links, total 17
  24.05s  opener   opening ChIJqUxT…  (row before fill: pending)   ← stub existed
  25.49s  opener   filled 1/17 'Cafe - The Voyage' · +918596950267
  27.62s  opener   opening ChIJM-jw…  (row before fill: pending)
  …
  42.51s  opener   opening ChIJo3RE…  (row before fill: pending)
  43.23s  opener   filled 6/22 'Jubilee cafe Pune' · +919272102369
  43.23s  collector tile 2/2 (bakery): +5 links, total 22          ← landed while the opener was on place 6
  46.37s  collector DONE — 22 links (far 58)
  48.58s  opener   filled 8/22 'Cafe Soussol' · +919112372777 · https://soussol.in/
  54.80s  opener   filled 10/22 'Café Vinyaasa' · +918010255853
  54.80s  abort stopped by user (should_stop after 10)             ← collector already ended; join instant
places: 22  detailed: 10  links: (22, 10) — the 12 unopened ones are stubs (name + rating
+ coords from the feed card, detail_status='pending'); WA numbers checkable now: 8 (maps)
```

---

## Session 2026-08-25 — nodriver / Scrapling / Camoufox source read, techniques ported

Prompt (CRM session, ported): "This is the result of reading nodriver, Scrapling and Camoufox
source. Port these techniques (no new heavy dependencies except optional camoufox which is
ALREADY installed locally …). No proxies needed (leave W15 plumbing intact/inert). No
CAPTCHA-solving services." Follow-up the same day: "the Turnstile checkbox click is
APPROVED and must be ENABLED BY DEFAULT."

### W25 — detailed job logs (CRM T179)  [x]
The CRM Logs dialog now tells the whole story: discovery logs "Google Maps offered N places"
and one line per place opened (`i/n Name · phone · website`); enrichment logs each batch
("crawling 10 website(s): …") and one line per lead — `Name · site → done via tls · 2 emails,
instagram, whatsapp (wa_link)` / `→ FAILED: cf_interactive` (warn) / `no website listed`;
WhatsApp logs the batch start with the accounts in play and one line per number —
`Name · +44… → ON WhatsApp ✓` / `not on WhatsApp ✗` / `no number to check`. The CRM-driven
re-verify writes the same lines onto the mirrored local job so they reach the dialog too.
~1 line per lead per lane (job #14 ≈ 800 lines) — the CRM dialog paginates.

### W24 — WhatsApp daily cap removed (user directive)  [x]
`WA_DAILY_CAP` now defaults to **0 = no cap**; `pick_wa_account` rotates over every enabled
account regardless of `sent_today`, `verify_places` only reports `capped` when a cap is set.
Set `WA_DAILY_CAP=200` to restore the old per-account ceiling. Also: the CRM re-verify path
now ends its lane with a real reason (`wa_daily_cap` / `completed`) instead of leaving the
CRM to print "Interrupted · ran 0s" (job #14, T178).

### W23 — headed browser tier died after W22 ("Show window" showed nothing)  [x]
Job #14's follow-up re-enrich ran with the window toggle on and no browser appeared. Not
headless: real Chrome REFUSED to launch — Playwright rejects `device_scale_factor` together
with `no_viewport` ("deviceScaleFactor option is not supported with null viewport"), which
W22 combined for headed runs — and the bundled-Chromium fallback was patchright 1.62's
chromium-1234, never installed, so the tier vanished silently (`browser fallback
unavailable`). Fix: DPR 2 only with the headless fixed viewport; headed keeps the real
window's DPR. Also `python -m patchright install chromium` on the PC so the fallback exists.
Verified: `BrowserFetcher(headless=False).fetch()` opens a real window and reads the page.

### W22 — nodriver/Scrapling/Camoufox techniques ported  [x]
Four tiers touched, W15 proxy plumbing untouched and still inert.
**A. httpx** (`enrich.HEADERS`): the bare Chrome/126 UA + 2 headers became a full,
hand-written Chrome **150** identity matching curl_cffi's `chrome` alias (chrome150, macOS
UA): `sec-ch-ua` / `-mobile` / `-platform`, all four `Sec-Fetch-*`, `Upgrade-Insecure-Requests`,
`Referer: https://www.google.com/`, `Accept-Language: en-GB,en;q=0.9`, and an
`Accept-Encoding` that only advertises what httpx can decode here (`brotli` present → `br`;
`zstandard` absent → no `zstd`). Not browserforge — its Sec-Fetch output is wrong on this box.
**B. curl_cffi** (`impersonate_fetch.py`): same `Referer` + `Accept-Language` on top of the
alias's own headers; ONE retry after 1 s on `curl_cffi.curl.CurlError` (connection-level
only — a 403 is never retried).
**C. Browser** (`browser_fetch.py`, Scrapling's stealth ported): launch args =
Scrapling DEFAULT+STEALTH set **minus** `--disable-features=IsolateOrigins,site-per-process`
(nodriver: a non-default feature flag is itself fingerprintable) and minus the
window-position pair; `--lang=en-GB --accept-lang=en-GB,en` replace the context `locale`
(Cloudflare compares worker vs document language); `ignore_default_args` drops
`--enable-automation` + 4 others; the `AutomationControlled` blink flag is only added on
stock Playwright (patchright: redundant and a signal). Context: `color_scheme=dark`, DPR 2,
no touch/mobile, service workers allowed, geolocation+notifications granted, 1920×1080
screen+viewport when headless (headed keeps the real window), headless UA has "Headless"
stripped (learned on first launch, relaunched once, cached process-wide); headed real
Chrome keeps its own UA. Asset blocking is now by `request.resource_type`
(image/media/font; stylesheets kept). `CHALLENGE_WAIT_MS` 6 → 12 s. **Cloudflare
classification** (`detect_cloudflare`, port of Scrapling's `_detect_cloudflare`):
`non-interactive` / `managed` / `interactive` from the `cType: '…'` marker, `embedded` from a
Turnstile script tag. The class travels out as `fetch_ex() → (html, 'cf_managed' …)`,
`browser_retry` now returns a 3-tuple, `is_block` accepts `cf_*`/`blocked`, and the reason
lands in `enrich_error` so the CRM's issues dialog says WHICH wall remains. **Turnstile
click** (`ENRICH_CF_CLICK`, **default ON — user directive 2026-08-25**; `0`/`false` turns
it off): for `managed`/`interactive`, find the
`challenges.cloudflare.com/cdn-cgi/challenge-platform/` frame, press `(x+27, y+26)` with a
100–200 ms hold, wait network idle, poll ≤10 s, ≤3 attempts. The flag lives in
`config.Settings.enrich_cf_click`. First bench pass exposed a race — the cleared page
navigates and `page.content()` raises mid-swap — fixed with a tolerant read; the click had
actually worked (the profile held `cf_clearance` afterwards and the same sites loaded in 4 s).
**D. Camoufox** (`camoufox_fetch.py`, `ENRICH_BROWSER_CAMOUFOX=1`, default OFF): last tier
after Chrome fails on a block; `CamoufoxFetcher(BrowserFetcher)` on STOCK Playwright's
`firefox.launch_persistent_context` with `camoufox.utils.launch_options(humanize=False,
block_images=True, os=windows|macos)`; the opts dict is **frozen** to
`data/camoufox-profile/camoufox-opts.json` on first use and reused (a `cf_clearance` is
bound to the fingerprint), only `headless` re-applied. Lazy import; missing package = one
log line and the tier is skipped. `via='camoufox'`.

**Bench** (19 blocked URLs from job #7, headless, ladder via `crawl_site` +
`BrowserFetcher(headless=True)`, ≤30 s/site; baseline before W22 = **9/19**):

| run | readable | tls | browser | camoufox | left |
|---|---|---|---|---|---|
| 1. A+B+C, `ENRICH_CF_CLICK=0` | **12/19** | 9 | 3 | – | fullcarchecks `blocked` (1020 deny), addlestone / autocapital / truckandvanplus `cf_interactive`, yell + staiano `blocked`, jany.io `network` (flaky, OK in runs 2–3) |
| 2. click off + `ENRICH_BROWSER_CAMOUFOX=1` | **13/19** | 9 | 4 | **0** | same walls — Camoufox cleared nothing Chrome had not; the +1 is jany.io answering this time |
| 3. click ON (the new default), fresh profile | **15/19** | 9 | 6 | – | **all three `cf_interactive` sites cleared by the click** (35–53 s each incl. queueing); still `blocked`: fullcarchecks, yell, staiano; browningsgarage flaked `network` this pass |

Per-site (run 3): fullcarchecks FAIL blocked · varianse OK tls · sixt ×5 OK tls · jany.io OK
browser · truckandplant OK tls · addlestone OK browser · autocapital OK browser ·
browningsgarage FAIL network · tvcexports OK tls · global-commercials OK tls ·
truckandvanplus OK browser · dr-azmat OK browser · yell FAIL blocked · reliablemedicare OK
browser · staiano FAIL blocked. So: headers+stealth alone 9 → 12, the click adds +3 (the
whole `cf_interactive` band) and is now on by default, Camoufox is worth 0 on this set and
stays off. Never rescued by anything: a hard 1020 deny and two non-Cloudflare `blocked` pages.
Note the clearance cookie persists in `data/fetch-profile` — a site clicked once loads in
~4 s afterwards, so the per-site cost above is a first-visit cost.

**Deliberately NOT adopted:** nodriver as a library (its own CDP driver — a second browser
stack for no measured gain over patchright), Scrapling as a dependency (its fetchers drag in
browserforge + its own Playwright fork; the two techniques worth having are ~80 lines here),
Camoufox `humanize` (cursor animation, seconds per page, we never interact), `geoip`
(MaxMind download + only meaningful behind a proxy), browserforge headers (wrong Sec-Fetch
on this machine), any CAPTCHA-solving service, proxies (W15 stays inert).
Tests: `tests/test_w22_stealth.py` (+15: header set + UA/impersonate-target match,
`detect_cloudflare` ×4 + negatives, `is_block` on `cf_*`, launch-arg findings, `crawl_site`
carrying `cf_managed` → reason and camoufox → via, opts freeze + corrupt-cache regen,
CurlError retry-once / not-twice / never-on-403). 89 → **104 pass**. Docs: `.env.example`,
`CLAUDE.md` env table + layout.

---

## Session 2026-08-25 — closed-window crash + Mac agent (CRM T165)

### W21 — persisted Maps links + `discovery_pending` re-run (CRM T172)  [x]
New `job_links` table (every feed card, `opened` flag; saved at `links_done`, marked when a
place is attempted). `run_scrape(preset_links=)` skips search/centre/tiling and opens exactly
those; `server._discovery` uses it when `jobs.discovery_pending` (mirrored from the CRM) is
set, then clears the flag. `_local_progress` adds `links_offered/links_opened/skipped_known/
skipped_far`. Old jobs have no links → the CRM tells the user to use Find missed.

### W20 — stream UPDATED rows mid-job; caps are stops, not failures (CRM T171)  [x]
`places.changed_at` bumped by a trigger on every update; `Store.places_changed_since()`;
`_tick` streams changed rows (rowid ≤ synced watermark) before new ones, watermark
`_changed_upto` in memory. The CRM read "64 / 248" while 116 were enriched locally because
only NEW rows were streamed until the job ended. `eta._lane_state`: ok=0 → `failed` only for
`error:` reasons, `stopped` for maps_cap / wa_daily_cap / stopped. Test updated. 89 pass.

### W19 — store-derived lane counts + in-flight/queued per lane (CRM T170)  [x]
`eta.lanes()` no longer trusts the per-run counters on the job row when it has a store:
`_live_counts()` counts places (discovery done), `count_enriched` (enrichment done),
`count_wa_done` (WA done), `count_pending_enrichment` / `count_wa_pending` (queued) and the
new `jobs.enrich_active` / `jobs.wa_active` columns (batch in flight, set by the lanes
around each batch, cleared on exit). Each lane dict gains `active` + `pending`; `total`
= done + active + pending (discovery: max(links_found, done + pending)). Kills the
"6 / 237 beside 83 leads" and "1 / ≥ 1 beside 45 emails" readings after a resume. No
tests broke (89). Needs an agent restart to take effect.

### W18 — counters after an orphan re-queue  [x]
Agent restarted mid-job #14 (W17 rollout) → the Worker re-queued it, but `links_found` is
per-run while `scraped_count` is cumulative ("77 / 29"), and the enrichment lane set
`enrich_done=0` at start, hiding the interrupted run's work ("1 / ≥ 1" beside 45 emails).
`eta._at_least()` keeps every lane's total ≥ done; `Store.count_enriched()` (scope-aware,
website-only, `enrich_status<>'pending'`) seeds the lane's `seen`. Fresh jobs and scoped
re-enrich runs are unchanged (both start at 0). Rule learnt: never stop/start the agent
while a job is running — check `data/agent.log` first.

### W17 — self-check + one-click installers (CRM T168)  [x]
`webscraper/healthcheck.py`: 11 cheap checks (python, crm_token, playwright, chromium,
real_chrome*, curl_cffi*, patchright*, wa_session*, ai_keys*, disk, autostart; * = optional,
degrades a lane, not the agent) → `{ok, os, version, git, python, checks{name:{ok,detail,fix}}}`.
`CrmCloud.jobs()` attaches it every `CHECKS_EVERY_SEC`=300 s; the CRM stores it in
`lead_gen_agents.checks` and renders the Setup tab "Agent health" panel. `python -m webscraper
doctor` prints the same report (exit 1 when a required check fails). `scripts/install-agent.sh`
(mac/linux) + `scripts/install-agent.ps1` (windows): idempotent full install — tools via
brew/winget when missing, clone/pull to `~/hvt-lead-finder-agent`, venv, deps, playwright
chromium, `.env` CRM_AGENT_TOKEN + LEAD_FINDER_DEVICE, autostart, start, doctor. The CRM's
"Install agent on this computer" button mints a token and downloads a `.command`/`.bat` that
curls these from `raw.githubusercontent.com/.../main/scripts/` — **needs the repo public**.
89 tests still pass.

### W16 — discovery lane died on the 2nd closed window; Mac launcher  [x]
Job #13 (CRM) / #28 (local): human closed the headed Chrome window, `Relauncher` relaunched
once ("browser died during tile 1/1050"), the window was closed again 4 s later and the
**retry inside the `except` was unguarded** (`maps.py` old line 526) → `TargetClosedError`
killed the discovery lane, so enrichment + WhatsApp stopped too. Fix: the tile search is now
a `while True` retry through `_recover()` until the relaunch cap (3) is spent; the place loop
already skipped-and-continued. `Relauncher.recover()` now sleeps `RELAUNCH_SETTLE_SEC`=2 s
between closing the dead context and relaunching on the same `user_data_dir`, so a relaunch
can't attach to a still-exiting Chrome. Device targeting (`device` on every CRM call, from
`LEAD_FINDER_DEVICE` or hostname) was already in `agent.py` uncommitted from 08-24; added
the Mac twin of the Windows supervisor: `run-agent-loop.sh` + `scripts/install-agent-autostart-mac.sh`
(launchd, RunAtLoad + KeepAlive) and a README section.

## Session 2026-08-25 — proxy rotation (anti-bot tier 3 plumbing; CRM T163 half a)

Prompt (CRM session, T163): "web-scraper: proxy ROTATION … `ENRICH_PROXIES` … a small
`ProxyPool` … round-robin, per-proxy failure count, temporary quarantine after N consecutive
failures, automatic re-admit after a cooldown … retry once with the next proxy before
escalating tiers … direct (no-proxy) attempt first unless `ENRICH_PROXY_FIRST=1` … surface
which proxy (redacted) … no CAPTCHA solving".

### W15 — proxy rotation  [x]
Builds on W13's single inert `ENRICH_PROXY`. New `proxies.py`: `parse_proxy_list`
(comma/newline/whitespace, `user:pass@host:port`, scheme defaults to http, dedupe, junk
skipped with a warning), `redact()` (`host:port` only — the ONLY shape that reaches logs or
the DB), `proxy_arg()` (Playwright dict; `browser_fetch._proxy_arg` now delegates and takes
an explicit pick), and `ProxyPool` — round-robin `next()`, `failure()`/`success()` streaks,
bench after `ENRICH_PROXY_MAX_FAILURES` (3) consecutive proxy-blamed failures, re-admit after
`ENRICH_PROXY_COOLDOWN_SEC` (300) with an injected clock so it is deterministic under test.
`get_pool()` builds it from `ENRICH_PROXIES` only — **a lone `ENRICH_PROXY` builds no pool
and behaves exactly as W13** (httpx direct, curl_cffi + browser via that proxy).

Ladder (`enrich.crawl_site`): each tier (httpx → curl_cffi → browser) now runs under
`_with_proxies`: direct attempt first; only if that was a BLOCK (403/429/503/timeout) one
attempt via the pool's next proxy; a proxy-blamed failure there (`proxy_407`, or
`proxy_connect` = gateway unreachable) earns ONE retry with the next proxy before the tier
gives up. A proxy failure never becomes the verdict on the site — the tier hands back the
site's own error so the next tier still runs. `ENRICH_PROXY_FIRST=1` flips to proxy → rotate
→ direct; in that mode a proxied 403 followed by a direct 200 is "403 on a known-good page"
and DOES count against the proxy (a bare 403 is ambiguous and does not). httpx gets a
per-attempt short-lived proxied client (`_fetch_ex(proxy=…)`), curl_cffi takes
`impersonate_fetch_ex(url, proxy)` (new; returns `(html, error)` with 407/connect classified),
the browser binds the pool's pick at launch (persistent context = one proxy per launch).
Reporting: `enrich_via='tls@gw.test:7777'`, `enrich_error='http_403@gw.test:7777'`
(`Fetched.tag`, redacted; `is_block` strips the tag). Also closed the T163 denominator gap on
the agent side: `count_pending_enrichment` and the lane's live `enrich_done` now skip
site-less leads, so the CRM's live bar reads done / enrichable like its finished card.
Tests: `tests/test_proxies.py` (+20: parsing, redaction, `_proxy_arg` delegation, rotation,
quarantine/re-admit with a fake clock, all-benched, precedence, every ladder rule, crawl_site
end-to-end with stubbed tiers, curl_cffi error classification). 69 → **89 pass**. Not
exercised against a real proxy (none configured — inert until `ENRICH_PROXIES` is set).
Docs: `.env.example` + `CLAUDE.md` env table.

## Session 2026-08-24 (cont.) — re-enrich counter + headed-window fixes (from live job 11)

Found by driving live job #11 (Clinics, Cambridge) — a `reenrich_only` re-run.

### W14 — enrichment "starting from 0 / 180" + "Show window" ignored on re-run  [x]
Two real bugs, both surfaced on job 11:
1. **Counter**: `EnrichmentLane` set `enrich_total = count_places()` (all 180) while `enrich_done`
   counted only THIS run — so a 21-lead re-enrich read "5 / 180", looking like it restarted from
   scratch. Fixed: `enrich_total = seen + count_pending_enrichment(job)` (new store method, scoped
   to `place_keys`) — tracks correctly for a fresh job (pending grows as discovery feeds) AND a
   re-enrich (fixed subset → "5 / 21"). The agent's re-enrich reset itself was already correct
   (server.py resets only `failed`/`thin` rows, scoped to place_keys).
2. **Headed window**: the CRM's per-job "Show window" toggle (`job.headless`) never reached the
   enrichment browser — `browser_fetch` read the `ENRICH_BROWSER_HEADLESS` env only, and the agent's
   RE-RUN mirror dropped `headless` entirely. So a re-enrich asked to run headed ran hidden. Fixed:
   `enrich_places(headless=…)` threads the flag to `BrowserFetcher`, `EnrichmentLane` passes
   `job.headless`, and the agent re-run mirror now carries `headless`. Verified end-to-end headed on
   job 11's real 403 site (injuryactive.com) — rescued `via=tls` with email+IG, browser launched
   headed and alive. NOTE for the user: because TLS now rescues most 403s cheaply, the browser
   rarely launches during enrichment, so a visible window is now rare-by-design (that is the fast
   path working). 69 tests pass.

## Session 2026-08-24 (cont.) — stealth browser + proxy plumbing (anti-bot tier 2)

Prompt: "do t158 … can't we use my system and run chrom on playwrite and bypass that?" User
picked "stealth browser now + proxy plumbing (off until creds)". The user's instinct — run
their OWN real Chrome, headed, on their home IP — is the right cheap tier and is what got
built.

### W13 — real Chrome + patchright stealth browser + proxy plumbing  [x]
`browser_fetch.py` now (1) prefers **patchright** (drop-in Playwright fork that strips
`navigator.webdriver` / CDP / headless tells) with automatic fallback to stock Playwright;
(2) launches the machine's **real Google Chrome** (`channel="chrome"`, `ENRICH_BROWSER_REAL_CHROME`,
default on) with an automatic fall-back to bundled Chromium when Chrome is absent; (3) reads an
optional **`ENRICH_PROXY`** and wires it into BOTH the browser (`_proxy_arg` → Playwright proxy
dict, user/pass split out) and curl_cffi (`impersonate_fetch`), inert until a URL is supplied;
(4) re-polls a challenge page for up to `CHALLENGE_WAIT_MS`=6 s so a Cloudflare JS challenge
that auto-solves in 3-5 s is caught (the old 1.5 s settle missed those). 67→**69 tests pass**
(added `_proxy_arg` parse tests). Lifts the old `browser_fetch.py` "will not spoof fingerprints"
stance for public-page enrichment, by user directive.

**Honest result — tested headed on the two sites TLS could not crack:** varianse (control)
reads fine; **fullcarchecks.co.uk = a hard Cloudflare 1020 deny** and **autocapital.co.uk = a
managed Turnstile that never auto-solves even at 16 s** — neither passes with real Chrome +
patchright + headed. Those need a CAPTCHA-solving service (2captcha etc.), which is the line
NOT crossed. So tier-2 raises the pass rate on the middle band of blocks (JS challenges a real
browser can ride out) but the hardest managed challenges stay closed. Proxies would not change
these two (they are UA/JS-challenge, not IP-reputation); proxy plumbing is there for the VPS
datacenter-IP case.

## Session 2026-08-24 — TLS-impersonation fetch (anti-bot tier 1)

Prompt (CRM session, ported here): "find best public repos on github on scraping which can
bypass all types of securities … improve ur scraping code so that it can bypass any types of
security". Brainstormed → scoped DOWN to the cheapest legitimate tier (user chose "TLS
fingerprint only"): scraping public business marketing sites past Cloudflare/WAF for contact
info, no proxies, no CAPTCHA solving, no identity rotation. The full stealth-browser +
residential-proxy stack was explicitly deferred.

### W12 — curl_cffi TLS-impersonation retry between httpx and the browser  [x]
**Shipped + proven on real sites.** Smoke against job #7's own 403 domains: varianse.co.uk
and sixt.co.uk (httpx 403) both read 200 via TLS impersonation (105 KB / 232 KB); e2e
`crawl_site("varianse.com")` with NO browser returned `via=tls`, extracted an Instagram — a
lead that would have stayed `http_403`. fullcarchecks + autocapital still block (JS challenge
/ IP reputation → browser or proxies). ~50 % of fingerprint-403s recovered at httpx cost.
67/67 tests pass. Below = the design as built:
Many Cloudflare 403s reject on the TLS/HTTP2 handshake fingerprint alone; `curl_cffi`
`AsyncSession(impersonate="chrome")` sends a real Chrome handshake and gets 200 with no
browser (~0.3s vs the browser's ~5s). New fetch order in `crawl_site`:
`httpx → curl_cffi impersonate → headless browser`. New module `impersonate_fetch.py`
(lazy-imported, optional dep, degrades to today's behaviour if `curl_cffi` absent), a ~5-line
insert in `enrich.py` mirroring the existing `browser_retry` slow-path, an `enrich_via`
(httpx / tls / browser) tag so the rescue method is visible, `ENRICH_TLS_IMPERSONATE` env
(default on), and `curl_cffi` in requirements. Measured target: the 15 http_403s on live job
#7 (11 timeouts / 5 dns / 2 404 are not fingerprint-fixable). Overrides the old
`browser_fetch.py:50-52` "will not spoof fingerprints" stance — by user directive, for
public-data lead-gen only.

## Session 2026-08-23 — three concurrent lanes

Design: [`docs/superpowers/specs/2026-08-23-lead-finder-lanes-design.md`](./docs/superpowers/specs/2026-08-23-lead-finder-lanes-design.md).
CRM half = **T141-T143** in `../hvt-ai-crm-live/tasks.md`.

### W5 - Discovery, enrichment and WhatsApp run at the same time  [x]
Prompt: "in leads finder, can we do lead enrichment and whatsapp verify side by side of each
lead => like 3 different widnows, leads window will pass leads as soon as they get the lead
into the crm, then side by side as new leads come in, the enrichment will happen for leads
that have come in and once lead enrichment is done for that lead, then find wa as well".
`lanes.py` runs three threads against one job; **the `places` table is the queue** (B takes
`enrich_status='pending'`, C takes rows whose enrichment resolved and whose `wa_verified` is
undecided) rather than an in-memory handoff, which leaves `maps.py` alone and makes every
lane restart-safe for free. Each lane owns its own `Store` - sqlite3 connections are not
thread-safe - and lanes write **disjoint columns**, which is the property that makes three
threads on one SQLite file safe. `max_minutes` now caps **discovery only**; enrichment and
WhatsApp drain the backlog afterwards (user's call: a lead found at minute 29 is worth
nothing unverified). AI research is folded into the enrichment lane so a lead reaches
WhatsApp only once everything known about it is known.

### W6 - Per-lane runtime, end reason and success  [x]
Prompt: "also show info how much time time each ran, and the reason of end and was it
successfull".
Job #6 rendered `WhatsApp verification - 2 / 30 numbers` and then the word **done**. It was
not done: enrichment + AI research had spent the shared ~2.5 min post-Maps budget and the
lane exited after two checks. One `phase` column cannot describe three concurrent lanes, so
each lane now writes its own `*_ended_at` / `*_ok` / `*_reason` (`completed`, `no_targets`,
`maps_cap`, `stopped`, `wa_daily_cap`, `wa_not_logged_in`, `disabled`, `error:<detail>`);
`ok` is 1 only for the first two. **A lane that gave up can no longer render as done.**

### W7 - Job logs  [x]
Prompt: "add a logs btn to show logs in ad dialog box for each job on that page".
There was nothing to show: `jobs.message` holds only the latest line and is overwritten
constantly, and the real log went to `data/agent.log` on the PC. New `job_logs` table +
`Store.log()/logs()`, shipped to the CRM on each progress tick behind a `logs_synced_upto`
watermark that only advances after the POST succeeds.

### W8 - Crash recovery on every lane  [x]
Prompt: "is there a backup logic, if chrome shuts down due to some error or any issues, will
it open ?". Partly - **for discovery only**. `a544ae7` gave `maps.py` a relaunch-and-retry;
WhatsApp had none, so a dead WhatsApp Chrome killed that lane. The mechanism moved to
`browser_recovery.py` (`Relauncher`, `is_closed`, cap 3) and is now used by the WhatsApp lane
and the enrichment 403 retry too. Process-level recovery already existed
(`run-agent-loop.bat` + resetting stuck jobs to `queued` on startup).

### W9 - Say WHY enrichment failed, and beat the 403  [x]
Prompt: "why did enrichment failed for some leads => check job 6 once".
Reproduced live: of job #6's 9 failures, **8 are WAF/Cloudflare 403s**
(`lookers.co.uk`, `hrowen.co.uk` x3, `carluv.co.uk`, `mayfairmotorsolutions.com`,
`maryleboneminicabs.co.uk`, `luxurycarsltd.co.uk`) and 1 is a dead domain
(`atypesourcing.com`, `getaddrinfo failed`). `enrich_status='failed'` is set whenever
`pages_fetched == 0` and the reason was never recorded, so a quarter of a London job looked
arbitrarily broken. New `places.enrich_error` (`http_403` | `http_<code>` | `dns` | `timeout`
| `non_html` | `no_pages`), and a block-shaped failure is retried **once through a real
browser**. httpx stays the fast path - a browser is ~15x slower per site and that speed is
why enrichment keeps up with discovery.

### W11 - SaaS lead sync is broken on a missing column  [x]  (found 2026-08-23, FIXED 2026-08-30)
Surfaced by the live lane smoke, NOT caused by the lane work:
`supabase push 400 {"code":"PGRST204", "message":"Could not find the 'wa_verified' column of
'web_scraper_leads' in the schema cache"}`. `wa_verified` was added to the local `places`
table when WhatsApp verification shipped, but **no migration ever added it to the cloud
table** - `grep -rn wa_verified supabase_migrations/` returns nothing. So every
`supa.push_job()` to the SaaS project fails outright and those leads never reach
`web_scraper_leads`. The CRM path (`agent.py` -> `lead-finder-agent`) is unaffected; only the
`web-scraper-leads.vercel.app` product is. Fix = a migration adding `wa_verified`
(plus `whatsapp_source`, `enrich_error`, and the other columns added since) to
`web_scraper_leads`, applied against Supabase `gfgkcnjxvxlusplwmvae`.
**FIXED 2026-08-30:** `supabase_migrations/004_leads_wa_columns.sql` adds `wa_verified` /
`enrich_error` / `wa_numbers` (types mirror the CRM's `lead_gen_results`); applied via
`python scripts/apply_migrations.py 004` + `NOTIFY pgrst, 'reload schema'`. Verified: every
column in `supa._COLS` now exists on the SaaS table. (`whatsapp_source` etc. were already
there — only these 3 were missing.) Leftover: `synced_upto` still in-memory.

### W10 - "Assumed Mobile" retired, and every WA number gets a `+`  [x]
Prompt: "remove => Assumed Mobile tag => verify it and show the wa link tag, donot assume any
wa link, also add + as well in front of all wa nos".
A plain mobile number is a **candidate for verification, never a claim**. `assumed_mobile`
becomes `unverified` and renders **no tag at all**; only `maps_link`/`wa_link` show "WA link"
and only a real check shows "Verified". Numbers are stored and displayed E.164 with a leading
`+`; `wa.me/` links strip it because that URL form wants bare digits.

---

## Session 2026-08-22

### W1 — Push this repo to GitHub  [x]
Done — `hardikvij195/web-scraper`, `main` pushed. Before this, every commit since
2026-08-21 existed on this disk only.

### W0 — Time-budget split + live streaming  [x]  (committed in `fc7a1f8`)
Was found on disk uncommitted and undocumented — written before this log existed.
- `maps.py` — link collection now takes `collect_until` (a monotonic deadline) and
  `collect_target` (stop once there are more links than the remaining time could ever
  visit). A wide radius tiles into thousands of sub-searches, so without the cap a job
  burned its whole budget collecting links and scraped **zero** places.
- `server.py` — sets that split at **40% collect / 60% scrape** of `max_minutes`, derives
  `collect_target` from `scrape_seconds / delay_sec * 1.3`, and reports the cutover to the
  user ("collection time up at tile 12/150 — scraping the 240 places found so far").
- `maps.py` — tile order changed from query-major to **centre-major**. At 50 km × 52
  keywords that is 7,800 searches; ordered by query a truncated run came back with only
  keyword 1. Now every centre sweeps all keywords, so cutting the run short still leaves
  every category represented.
- `store.py` + `agent.py` — `places_after(job_id, after_rowid)` and a `synced_upto`
  watermark stream places to the CRM **while the job is still running**, so a stopped or
  timed-out job has already delivered what it found. This is **most of W3**.

### W2 — Second phase: enrichment after discovery  [x]  (`65509ac`)
Prompt (2026-08-22): "if the max time is 30 mins => search leads on google maps for 30 mins
and then stop that and start research on leads website and linkedin, insta, fb, whatsapp
numbers, summary".
The Maps deadline now ends **discovery only**. `enriching`, `researching` and
`verifying_wa` run against their **own** deadline with their own `budget_up` predicate, each
writing its phase to the job so the CRM can mirror it. **"30 mins" is read as the Maps cap**,
with research after — the literal reading of the prompt. `MAPS_BUDGET_FRAC` (default `1.0`)
and `ENRICH_BUDGET_FRAC` (default `0.5`) in `webscraper/config.py` make it configurable the
other way, e.g. `0.7`/`0.3` to fit everything inside the 30 minutes.

### W3 — Stream each lead into the job as it is found  [x]  (delivered by W0)
Prompt: "as soon as u find a lead => pass it into lead finder job".
Delivered by the `places_after` + `synced_upto` work in W0: places reach the
CRM as they are scraped, so a job killed mid-run keeps everything it had. Upserts are keyed
on (job_id, place_key) both locally and CRM-side, so re-sending is harmless.
Left to do: `synced_upto` is **in memory only**, so a restarted agent re-sends one job's
rows once (absorbed by the upsert, but wasteful), and the CRM UI does not yet refresh
mid-job to show them arriving.

### W4 — Estimated time on every task  [x]  (`65509ac`)
Prompt: "always show an estimated time for all tasks".
ETAs come from **banked rates, not guesses**: `phase_rates(job_id, phase, units, seconds,
recorded_at)` in `store.py`, read back as a **units-weighted** rolling average over the last
20 rows so a 3-place run cannot swing the number the way a 300-place one should. Precedence
per phase: the live rate from this run (needs a minimum unit count **and** 20s elapsed —
without the elapsed guard a just-resumed phase computes a near-zero rate and promises to
finish in seconds), then history, then nothing, which renders "estimating…". The whole-job
ETA is **null if any remaining phase is unestimable**, because a partial sum silently
under-promises. The old hardcoded `PLACE_OVERHEAD_SEC` / `ENRICH_SEC_PER_SITE` constants are
gone. Verified: pytest 26/26, and a scraping ETA of 2400s correctly clamped to the 1800s cap.

## W49 / W50 — Dell Vostro: update impossible, agent unstoppable (2026-08-31)

Three symptoms from one machine, three different causes. Diagnosed from the screenshots
plus the agent's own self-check line: `root D:\hv-technologies\web-scraper`.

**W49 — "not able to update".** `git pull failed: fatal: not a git repository: (NULL)`.
`D:\hv-technologies\web-scraper` was never a git checkout (installer/zip deployment), so
`git pull` could never work there and the CRM could never update that agent again. The
`update` command now detects a non-repo ROOT and repairs it in place — `git init`,
`remote add origin`, `fetch`, `checkout -f -B main origin/main` — then continues with the
normal pull. Safe because `data/` and `.env` are gitignored, so the SQLite DB, the WhatsApp
profiles and `CRM_AGENT_TOKEN` all survive. A failed repair reports the reason instead of
the raw git error.

**W50 — "make logic to stop agent" / "folder is still in use".** There was no way to stop an
agent, and exiting was never enough: `run-agent-loop` restarts it 15s later and the
scheduled task restarts the loop at logon. That is exactly why the old folder could not be
deleted. New `stop` command: writes `data/agent.stop`, disables the "HVT Lead Finder Agent"
scheduled task (Windows), then exits. Both supervisor loops (`.bat` and `.sh`) now exit when
the sentinel is present, and clear it when started by hand — otherwise a stopped machine
could never be started again locally, since a stopped agent polls nothing. CRM gained a red
**Stop agent** button.

**"folder not changing on the 2nd line" — NOT a display bug.** The `Folder:` line was telling
the truth: the relocate never completed. The C:\ copy got as far as a git checkout with no
venv, while the old D:\ agent stayed alive (its supervisor loop restarts it 15s after the
2s sleep in `_relocate`) and kept reporting `root D:`. With W50 the correct sequence is now
possible: **Stop agent → delete/move the folder → re-run the installer at the new path.**
Making relocate itself fully atomic is follow-up work; the race is documented here.

## W50b — relocate: stop the old supervisor resurrecting the agent (2026-08-31)

Follow-up to the "folder still shows D:" report, which was never a display bug.
`_relocate` spawns the installer at the new path, then the agent exits ~2s later —
but `run-agent-loop` in the OLD folder restarts it after 15s, while the installer
is still building a venv (minutes). The old agent therefore came back, kept
reporting `root <old folder>`, and won. Two agents, and the wrong one alive.

Fixed by reusing W50's stop sentinel: `_relocate` writes `data/agent.stop` in the
OLD root after spawning the installer, so that supervisor exits instead of
restarting. Written AFTER the `data/` copytree, so the new folder never inherits
it. If the install fails the machine is left with no agent — deliberately visible
as "offline" in the CRM rather than silently running from the wrong folder;
running run-agent-loop by hand clears the sentinel and revives it.

- [x] W173 — reboot survival: `scripts/enable-autologon.ps1` (auto-logon via Sysinternals Autologon; `-Check`/`-Disable`) — root cause of T1046: AtLogOn task + no auto-logon → agent OFFLINE after Windows Update reboots (MI 2026-10-07 16:32)
- [x] W175 - power hardening: `scripts/set-agent-power.ps1` (never sleep/hibernate, lid do nothing, NIC power mgmt off; `-Check`) - DELL suspended 16:40-16:59 2026-10-07 while the CRM showed OFFLINE

- [x] **W182** `scripts/fix-agent.ps1` / `scripts/fix-agent.sh` / `scripts/agent-autostart.vbs` / `run-agent-loop.{bat,sh}` / `agent.py` (2026-10-09, VERSION 2.5.3, CRM T1078) — DELL silent 2026-10-08 19:00 -> 09:50 next day while on and online: the W142 watchdog did `os._exit(3)`, the supervisor loop then hung in `git pull` (flaky network, no timeout, `GIT_TERMINAL_PROMPT` unset) and `agent-autostart.vbs` saw that cmd.exe and never relaunched. Fixes: loops run `GIT_TERMINAL_PROMPT=0 git -c http.lowSpeedLimit=1000 -c http.lowSpeedTime=60 pull` + `pip --timeout 30 --retries 2`; the agent touches `data/agent.alive` on every successful CRM poll (`_loop_wd_mark("ok")`); the vbs kills a loop + its python children and relaunches when `agent.alive` (or, missing, `agent.log`) is older than 30 min AND `agent.log` is silent 30 min (offline machines keep logging, so they are left alone), logging `autostart: loop stale (...) - killed PID ... and relaunched`. Owner one-shot (CRM Systems page copy icon): `cd "<root>"; git pull --ff-only; powershell -NoProfile -ExecutionPolicy Bypass -File .\scripts\fix-agent.ps1` (PS 5.1 safe, `-Check`) / `bash scripts/fix-agent.sh` (`--check`, launchd kickstart/bootstrap, Linux nohup): identity, evidence, fix, verdict `AGENT UP` / `NOT UP` block, exit 0/1. `tests/test_w182_fix_agent_alive_touch.py` (8).
- [x] **W202 (CRM T1464, owner 2026-10-30, v2.7.8-2.7.9) — real CPU % + process analysis + safe reaper.** `webscraper/sysload.py` (stdlib): Windows = typeperf total (CIM `_Total` reads 0 on single queries) + one PowerShell call: per-process CPU = Get-Process CPU-seconds delta over 2 s ÷ cores (CIM PerfProc read 0 for every process on DELL), working set + chrome/python command lines; macOS/Linux = `ps` sum ÷ cores. Cached 45 s. Self-check now sends `load: {cpu_pct (real 0-100, was loadavg on the Mac / None on Windows), load1, cores}` and `processes: {top_cpu, top_rss (8 each, agent-owned marked), agent_rss_mb, count, killed}`. Every 5-min self-check runs `sysload.reap()`: orphan agent Chrome via `reap_orphan_browsers(known_profile_dirs())` (skipped while a WhatsApp login is open), a second `-m webscraper agent` python (not self / ancestor / child), and ONLY owner-approved third-party exes from CRM `proc_kill__<device>` (comma list, refreshed live; default empty = report only); each kill logged `W202: stopped ...`. `update` arg `now` no longer defers (same as `restart now`). `tests/test_sysload.py` (3).
- [x] **W203 (CRM T1466, owner 2026-10-30) — CPU split by lane + live CPU while a job runs.** `sysload.by_lane`: every process takes the lane of its nearest ancestor-or-self Chrome whose `--user-data-dir` is ours (wa-profiles -> whatsapp; browser-profile / browser-profile-open -> maps; fetch-profile / camoufox-profile -> websites), else `agent` (our python + descendants, e.g. node driver / snapshot powershell), else `other` (= machine total - our lanes). Windows snapshot now lists ppid for every process. Self-check `load` = {cpu_pct, load1, cores, by_lane, age_s}. While a job runs (`capacity.inflight`), `CrmCloud.jobs` re-sends the last full self-check with fresh load/processes every `LIVE_CHECKS_SEC`=90 s from the cached sample (refreshed on a daemon thread, never blocks the poll); full checks stay every 300 s. `tests/test_sysload.py` (4).
- [x] **W204 (CRM T1470, owner 2026-10-30) — WhatsApp sync keep-alive + 10 sessions (2.8.1-2.8.2).** MAC did ~216 checks/h on 4 sessions: every pinned re-verify session hit W137's 3 sync strikes, closed its browser and left the job, the re-verify ended early and the next job reloaded WhatsApp Web, so the sync started over every time. Now a pinned session that hits the strikes keeps its page open, puts the number back on its queue and waits the sync out in place with `wait_boot` (no new send-URL load), using up to `WA_SYNC_KEEPALIVE_SEC[__DEVICE]` (default 600 s) per account. A real verdict refills that budget. Past the budget the session is benched (W137) and flagged `sync_stuck` (W171). Unpinned lane runs keep W137 as before. `_wa_parallel()` cap raised from 4 to 10 (2.8.2); RAM start-limit joins are unchanged. `tests/test_w204_sync_keepalive.py` (6).
- [x] **W205 (CRM T1472, owner 2026-10-30) — WhatsApp checks in-app, no reload per number (2.8.3).** Every check was `page.goto(send URL)` = a full WhatsApp Web reload per number (boot + IndexedDB + "messages are downloading" each time; MAC 61 checks/10 min on 8 sessions). Now the booted page asks the running app `window.require('WAWebQueryExistsJob').queryWidExists(createWid(num@c.us))` (the query the app itself fires for a send URL; module names verified on live web.whatsapp.com) — no navigation, no chat, never a message. A window marker proves no reload. The first 3 verdicts per account and every 50th are cross-checked with the send URL; one mismatch or 3 errors in a row switch the account back to the send-URL path. `WA_INAPP[__DEVICE]`, default on for MAC only. Also fixed W204: the boot sync-out raised in `_ensure_session` before the keep-alive could run. The page now stays open at boot and waits up to `WA_SYNC_KEEPALIVE_SEC` plus the downloading banner ("sync once, then check"). This applies on in-app machines only. `tests/test_w205_wa_inapp.py` (8).
- [x] **W205b (CRM T1472) — in-app knobs for the MAC improvement loop (2.8.4).** `WA_INAPP_AUDIT_EVERY[__DEVICE]` (default 50) sets how often an in-app verdict is re-checked with a send-URL reload. `WA_INAPP_PREFETCH[__DEVICE]` (default 0) turns on pipelining: the next queued number's lookup is already in flight in the page while the current one is read, and feed mode keeps one row of look-ahead, which is handed back if unused. `WA_INAPP*` CRM keys are refreshed live. Tests +3.
- [x] **W206 (CRM T1476, owner 2026-10-31) — pool / re-verify WhatsApp verdicts settle the CRM row (2.8.5).** Root cause: the CRM trigger `lead_gen_results_wa_no_2x` (T1441, 2 looks before a 'no') keeps a FIRST 'no' at `wa_verified` NULL (number tagged `no_once`), and a re-verify never gave it the second look, so ~half of a pool job's checks (MAC #23346: 5,086 checks, 2,288 rows NULL, every one `no_once`) left the row undecided while the job ended 'done'. Also: the end-of-run flush re-sent EVERY place's bare verdict in one set_wa (5,000 rows = Edge Function timeout; where it landed, a bare 'no' bypassed the 2-looks rule), and a failed `progress` call skipped that verdict's live set_wa. Fix (`agent._reverify_wa_run`): set_wa first + registered unsent before any CRM call; end-of-run flush = only unsent rows, chunks of `SET_WA_CHUNK`=50; after the queue a second pass re-checks every number whose looks (CRM `wa_numbers.checks` + this run) are one 'no' (`second_look_targets`), total grows by that count. CRM side (Edge `done`): a pool job with NULL rows left re-queues itself (or goes incomplete if it checked nothing). Tests: `tests/test_w206_pool_verdicts.py` (+5).
- [x] **W207 (CRM T1477, owner 2026-10-31 "3-4 together per acc") — N in-app lookups in flight per WhatsApp account (2.8.6).** `WA_INAPP_CONCURRENCY[__DEVICE]` (CRM `wa_inapp_concurrency__<device>`, default 1, clamp 1..4): the in-app query (W205) starts the current number plus the next N-1 queued numbers together in the page (`_INAPP_JS` `ahead`), so each later number's answer is already in hand; feed mode keeps N-1 numbers of look-ahead (handed back to the shared queue if the session ends). The per-account `wa_delay` runs once per N in-app verdicts (between batches); a send-URL check (calibration / audit / fallback) always waits and is still cross-checked per number. Never sends. Tests: `tests/test_w207_inapp_concurrency.py` (+5).
- [x] **W215 (CRM T1557, owner 2026-11-09 "do 1k checks on poco biz, iphone, realme papa, realme biz and mi and take a cooldown for 2 hrs and then resume") — WhatsApp per-NUMBER check budget + cooldown (2.9.5).** `webscraper/wa_budget.py`: budget per 10-digit number (account-name suffix, shared across machines) reserved 10 at a time from the CRM RPC `wa_number_take` via Edge action `wa_budget`; refused -> that account leaves the rotation until `cooldown_until` (verify_places excludes it / pinned slice ends, the lane drops it from its sessions so its Chrome is released, all cooling -> lane idles, never ends), resumes by itself; one job-log line per cooldown start / end. CRM unreachable -> local per-number counter (`data/wa_number_budget.json`) enforces the same cap. Settings live-refreshed (`WA_NUMBER_` prefix): `wa_number_cap` 1000, `wa_number_cooldown_min` 120, `wa_number_cap_numbers` (default `all` since OnePlus 9773603818 was logged out too, 2.9.6; a comma list of numbers also works). `wa_checked_by` (account of the last check) now ships on `sync` (from `wa_verify_account`) and re-verify `set_wa`. Tests: `tests/test_w215_wa_number_budget.py` (6).

- [x] **W217 (CRM T1814, owner 2026-12-12 "Maps 24x7, more than one Maps job on a machine with spare RAM + CPU") — parallel Maps jobs.** `Worker._disc_job` -> `_disc_jobs` {job: profile slot}; discovery cap = `lanes.maps_slots()` (`MAPS_SLOTS__<DEVICE>` > `MAPS_SLOTS` > 2, clamp 1..4) when `server.maps_headroom` (RAM >= 3 GB free or < 75 % used AND CPU < 75 %, sysload cached snapshot; unknown = no) else 1; a 2nd+ Maps job never uses the W149 overflow slot. `capacity()` `maps_free` / `discovery_free` / `lane_slots.discovery` {busy, cap, max} follow it (the CRM edge already trusts `maps_free`, no CRM change). Slot N>1 Chromes use `browser-profile-N` + `browser-profile-open-N` (`maps.collector_profile_dir` / `opener_profile_dir`; added to `known_profile_dirs`). Tick skips a job already in flight (no double start before its phase flips). Tests: `tests/test_w217_maps_slots.py`; conftest pins CPU unknown so older suites keep one Maps job.
- [x] **W218 (CRM T1816, owner 2026-12-12 "divide maps into small squares, multiple agents search multiple areas, track areas already searched"):** big circles (> 16 km) snap to one global grid (`grid.py`, `L<level>:<row>:<col>`, level 0 ≈ 14.2 km, quadtree children); CRM ledger `lead_gen_map_cells` (`map_cells` action: status / record) skips (square, keyword) searched within `MAP_CELL_FRESH_DAYS` (30) on `unique_new` jobs (saturated -> children; `lead_gen_jobs.map_force_recheck` = off); in-job pruning (`ledger.GridRun`): empty square on the lead keyword skips the rest, keyword novelty drop (last 8 searches < 2 % new), density-first order, early stop after 12 zero-new squares when only low-density squares are left (rest recorded `deferred`); shards `lead_gen_job_cells` (seed / claim lease SKIP LOCKED / complete / take_cards / help) for jobs > 200 searches, helper thread behind `MAP_SHARD_HELP` (default 0). Every cloud call degrades to the old local plan. Tests `tests/test_w218_map_grid.py`; design + simulation `imp_files/T1816_MAPS_GRID.md` (24 US tire jobs: 29,904 -> ~8,900 searches).
- [x] **W219 (CRM T1814, 2026-12-12):** self-update falls back when `git pull --ff-only` fails (MI: "Cannot fast-forward to multiple branches", stuck on 2.9.7 during the 2.9.8 roll): unset `branch.main.merge`, fetch, `checkout -f -B main origin/main`, re-point upstream (same cure as W49; data/ + .env gitignored). v3.0.0.
