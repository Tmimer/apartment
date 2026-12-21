# Apartment Hub: bug hunt report (December 2026)

Scope: the FastAPI backend (`plants_app.py`, `routers/`, `services/`), the hub UI (`templates/hub.html`, `templates/login.html`) and the test setup. Every finding marked "confirmed" was reproduced locally against a throwaway SQLite database, with a probe test, `TestClient`, or the app running in a browser at phone size (375×812). AI providers were always mocked: no real provider calls were made, and the production database was never touched.

Severity: **P0** = can damage real data or leak secrets; **P1** = wrong money, a security hole, or a feature that silently fails; **P2** = robustness, hardening or a minor UX problem.

All fixes are on the `bughunt` branch, one commit per fix, each with regression tests in `tests/test_bughunt_fixes.py`.

## Summary

| ID | Sev | Area | Finding | Status |
|----|-----|------|---------|--------|
| BUG-01 | P0 | Tests | `pytest` ran the app against the production DB from `.env` | Fixed `b44ad3e` |
| BUG-02 | P1 | Security | Login `?next=` ran `javascript:` URLs and allowed off-site redirects (DOM XSS) | Fixed `b621a51` |
| BUG-03 | P1 | Security | CORS echoed any Origin with credentials | Fixed `cd179a9` |
| BUG-04 | P1 | Security | No limit on passcode guesses | Fixed `21a2270` |
| BUG-05 | P1 | Money | Double-tap on Commit logged a receipt twice | Fixed `e4169a5` |
| BUG-06 | P1 | Receipts | Non-receipt photo or empty receipt could be committed as a ₪0 entry | Fixed `e4169a5`, `f496553` |
| BUG-07 | P1 | AI failover | Malformed JSON from the primary Gemini model skipped the fallback model | Fixed `15d6911` |
| BUG-08 | P1 | Voice / money | AI payer "tamir" / "תמיר" charged the wrong person | Fixed `f6e9b8d` |
| BUG-09 | P1 | Voice / money | Offline parser turned "Mikush paid 50…" and "1,200" into grocery items | Fixed `c2b6526` |
| BUG-10 | P1 | Uploads | No upload size limit, any file type sent to AI, bad base64 → 500 | Fixed `f45bc56` |
| BUG-11 | P1 | Receipts | Printed total and currency parsed but never checked; Hebrew total never read | Fixed `72d0b85`, `f496553` |
| BUG-12 | P2 | Money | CUSTOM shares not checked against the total; Infinity accepted; `settled_by` any text | Fixed `d9fc36e` |
| BUG-13 | P2 | UI security | Stored XSS through a recipe ingredient unit | Fixed `d1dc6b1` |
| BUG-14 | P2 | Voice | Browser-speech fallback always English; one rate limit made it stick until reload | Fixed `6fd0b45` |
| BUG-15 | P2 | Money | Items without a split rule left out of receipt totals; a non-numeric AI amount crashed Brain Dump | Fixed `3672eae` |
| BUG-16 | P1 | Money | Double-tap on a partial Settle Up recorded the payment twice | Fixed `cdec728` |
| BUG-17 | P2 | Groceries | An item deleted on one phone stayed on the other phone's list for up to a minute | Fixed `7352d83` |
| BUG-18 | P2 | Meals | Double-tap on Meal → Cart doubled every ingredient amount | Fixed `d445760` |
| BUG-19 | P1 | Plants | One plant with a huge interval made the whole Plants tab fail with 500; future waterings accepted | Fixed `4c1d2a6` |
| BUG-20 | P2 | UI | Validation errors showed "[object Object]" instead of the reason | Fixed `5dd9513` |
| BUG-21 | P2 | API | Absurd integers (movie year 10^20, prep time) caused 500 instead of 422 | Fixed `ecb42d7` |
| BUG-22 | P1 | Groceries | Receipts / Brain Dump crossed the wrong items off the list (sesame → garlic, steak → tea) | Fixed `2cfc150`, `f3803a1` |
| OPEN-01 | P1 | Security | Built-in default passcode and secret key if Render env vars are missing | Open, check Render |
| OPEN-02 | P2 | Security | Session cookie can't be revoked server-side | Fixed (DB `auth_session_version` + `POST /api/auth/logout-all` + `Secure` flag) |
| OPEN-03 | P2 | Security | `/health/audit-logs` is public | Open (decision below) |
| OPEN-04 | P2 | Receipts | Scanning the same receipt again later (not a double tap) is not detected | Fixed as a warning, `2478fca` |
| OPEN-05 | P2 | Ledger | Splitwise CSV import ignores the Currency column | Fixed `c058255` |
| OPEN-06 | P2 | DB | Postgres column lengths (unit 30, category 50) can overflow from AI or typed text | Fixed `3675c3a`, `4e12c1e` (all models) |
| OPEN-07 | P2 | Voice | Gemini acceptance of `audio/webm` / `audio/mp4` from phones | Unverified |
| OPEN-08 | P2 | Tests | Playwright e2e tests skip: Chromium not installed locally | Fixed (Chromium installed + subprocess env hardened; both viewports pass) |
| OPEN-09 | P2 | PWA | Service worker failed to register in the test browser pane | Unverified |
| OPEN-10 | P2 | Meals | Exporting the week to groceries twice adds the amounts again | Fixed (optional `mode: "replace"` modal + API parameter; `"add"` remains default) |
| OPEN-11 | P2 | Plants | Watering reminders can arrive in the middle of the night | Fixed (quiet hours 22:00–08:00 `Asia/Jerusalem`, configurable via env vars) |

Baseline before any change: 141 tests passed, 2 Playwright e2e tests skipped, pyflakes clean except unused imports, inline JS syntax OK. After the fixes: 293 passed, the same 2 skipped. New test files: `tests/test_bughunt_fixes.py` (regressions), `tests/test_money_logic.py` (split, balance and settle-up invariants, including a randomized history checked against an independent computation) and `tests/test_ai_failover_matrix.py` (every provider failure mode, with mocked HTTP). A sweep that sent empty, garbage and oversized bodies to every API route, with ids 1, 999999 and `abc`, found no HTTP 500s.

---

## Fixed

### BUG-01 (P0): `pytest` pointed the app at the production database
- **Where:** `database.py:39` loads `.env` at import; `tests/test_zero_entry_suite.py:13` imports the app without overriding `DATABASE_URL`. Fix: new `conftest.py`.
- **Repro:** with a `.env` holding the Supabase URL, `import database; database.engine.url.host` in a test session → the Supabase pooler host. `TestClient(app)` then runs the lifespan against it: `create_all`, `auto_migrate_schema`, `init_plant_db` seeding, and the push-notification worker thread.
- **Expected:** tests always use a throwaway database and never reach a paid AI provider.
- **Actual:** every plain `pytest` run on a dev machine with a real `.env` touched production.
- **Fix:** root `conftest.py` sets `DATABASE_URL` to a temp SQLite file and blanks the AI keys before any test imports the app. Verified by running the suite with `DATABASE_URL` pointing at a dead Postgres address: all tests still used SQLite.

### BUG-02 (P1): Login `?next=` ran attacker JavaScript (DOM XSS) and allowed open redirects
- **Where:** `templates/login.html:278` (was `window.location.href = nextUrl`), fixed with `safeNextUrl()` at `templates/login.html:238`.
- **Repro:** open `/login?next=javascript%3Avoid(document.title%3D%27PWNED%27)` and log in. The script runs inside the hub's origin (confirmed in the browser: the title changed to `PWNED`). `?next=https://evil.example` sent the user off-site.
- **Expected:** after login, go only to a same-origin path.
- **Actual:** any URL was followed, including `javascript:` ones. That script can call every `/api/` endpoint as the logged-in user.
- **Fix:** only `/path` values that resolve to the same origin are followed; everything else goes to `/`. Re-tested in the browser: the same link now lands on `/`.

### BUG-03 (P1): CORS let any website read the API with the user's cookie
- **Where:** `plants_app.py:81` (was `allow_origins=["*"], allow_credentials=True`).
- **Repro:** `GET /api/ledger/summary` with `Origin: https://evil.example` → `Access-Control-Allow-Origin: https://evil.example` and `Access-Control-Allow-Credentials: true`. Starlette echoes the caller's origin when `*` is combined with credentials.
- **Expected:** no cross-origin access (the hub and its PWA are same-origin).
- **Actual:** any origin was approved. Today the `SameSite=Lax` cookie limits the damage, but that is the only thing stopping it.
- **Fix:** CORS is off by default. `CORS_ALLOWED_ORIGINS` (comma-separated) can allow specific origins; `*` is ignored.

### BUG-04 (P1): Unlimited passcode guessing
- **Where:** `routers/auth.py:57` (`api_login`); limits at `routers/auth.py:27`.
- **Repro:** 40 wrong passcodes in a row → 40 × `401`, never slowed down.
- **Expected:** brute force is throttled.
- **Fix:** 10 failures per client per 15 minutes; after that `429` with `Retry-After`, which the login page already shows. The client is the right-most `X-Forwarded-For` hop (what Render's proxy saw, which a caller can't spoof), so one attacker cannot lock out the other roommate. A successful login clears the counter.

### BUG-05 (P1): Double-tap on Commit logged a receipt twice
- **Where:** `routers/receipts.py:547` (commit), `routers/receipts.py:166` (duplicate check), `templates/hub.html:8416` and `:8652` (button guards).
- **Repro:** in the browser, scan a receipt and fire Commit twice (`Promise.all([commitReviewedReceipt(), commitReviewedReceipt()])`) → 2 ledger entries, balance ₪31.44 instead of ₪15.72. The API also accepted two identical commits in a row. The Log Expense button had the same gap.
- **Expected:** one ledger entry.
- **Fix:** commits are serialized with a lock. An identical commit (same merchant, payer, total, and line items) within 10 minutes returns the first entry with `duplicate: true` instead of creating a new one. If that first ledger entry was deleted on purpose, committing again is allowed. The Commit and Log Expense buttons ignore taps while a request is in flight.

### BUG-06 (P1): A ₪0 receipt could be committed
- **Where:** `routers/receipts.py:581`; UI in `templates/hub.html` `renderReceiptReview`.
- **Repro:** `POST /api/receipts/commit` with `items: []` (what a photo that isn't a receipt produces) → a ₪0 ledger entry and a ReceiptScan row.
- **Fix:** commits with no priced items get `400` and a clear message. The review hides Commit and shows "No items were found. Is this a receipt?…"

### BUG-07 (P1): Malformed AI JSON didn't fail over to the fallback Gemini model
- **Where:** `services/ai_provider.py:684`; helper at `services/ai_provider.py:263`.
- **Repro:** mock the primary Gemini model to return non-JSON and the fallback to return valid JSON, with Gemini as the only provider → `ValueError`, and the receipt scan returns 502 without ever trying the fallback.
- **Expected:** a bad reply from one model is treated like an outage, and the next model is tried.
- **Fix:** malformed or schema-invalid output (any `ValueError` except "no speech") now moves on to the next Gemini model, then to the other providers as before. Timeouts, 429s, 5xx and the total time budget were already handled correctly; existing tests cover those.

### BUG-08 (P1): AI payer names in other casing or in Hebrew charged the wrong person
- **Where:** `routers/receipts.py:968` (payer) and `:949` (`for_member`); helper at `routers/receipts.py:142`.
- **Repro:** Mikush is logged in and the AI returns `paid_by: "tamir"`, `"TAMIR"` or `"תמיר"` → the expense is logged as paid by Mikush.
- **Fix:** names are mapped case-insensitively, including Hebrew (תמיר, מיקוש). Unknown names still fall back to the person logged in.

### BUG-09 (P1): The offline Brain Dump parser misread payers and amounts
This parser runs when no AI key is set, or for typed text when every AI provider fails.
- **Where:** `services/gemini_service.py:1143` (payer named first), `:1030` (thousands separators), `:1248` ("bill then amount" lines).
- **Repro (before → after):**
  - `Mikush paid 50 for pizza` → grocery item "Mikush Paid 50 For Pizza" → expense ₪50 paid by Mikush.
  - `מיקוש שילמה 50 על פיצה` → grocery item → expense ₪50 paid by Mikush.
  - `paid 1,200 for rent` → grocery items "Paid 1" and "For Rent" → expense ₪1200, Rent.
  - `rent 4,500` → grocery item "Rent 4" → expense ₪4500, Rent.
  - `שילמתי 45 שקל על פיצה` → description "שקל על פיצה" → description "פיצה".
- **Fix:** the parser detects a payer named before the verb (English and Hebrew), strips thousands separators, knows שקל / שקלים / shekel, and logs "bill name + amount" lines as expenses. Grocery lines such as `water 6` and `2 kg tomatoes` stay grocery items (tested).

### BUG-10 (P1): Upload size, type and base64 were not checked
- **Where:** `routers/receipts.py:245` (capped read), `:253` (base64), `:265` (image type), applied in `/api/receipts/parse` and `/api/brain-dump`.
- **Repro:**
  - A 30 MB "photo" was read fully into memory and sent to the AI.
  - A `.txt`, `.pdf` or `.mp4` uploaded as a receipt was sent to the vision models anyway, which is a wasted paid call that ends in an error.
  - `{"image_base64": "!!!"}` crashed with HTTP 500 (`binascii.Error`).
  - A JSON body that is a list crashed with 500.
- **Fix:** uploads over `MAX_UPLOAD_MB` (default 15) get `413`; known non-image receipt types get `415`; bad base64 or a non-object JSON body gets `400`. Unknown types with a `.jpg` name still pass, since iOS sometimes sends `application/octet-stream`. The hub already shrinks photos to 2048 px JPEG, so normal use is far below the limit.

### BUG-11 (P1): Misread receipts were committed silently
- **Where:** `routers/receipts.py:196` (warnings), `templates/hub.html:8308` (banner), `services/gemini_service.py:939` (Hebrew total).
- **Repro:**
  - `printed_total` and `currency` were extracted, but nothing compared them with the items. A blurry photo where the AI misses lines, or a receipt in USD, went into the ledger as shekels with no hint.
  - For pasted text, `סה"כ 26.80` was never read at all: `normalize_item_key` strips the quote marks, so the check for `סה"כ` never matched.
- **Fix:** the parse response now includes `warnings`, shown as an amber banner above the items:
  - the items add up to more than ₪1 away from the printed total;
  - the currency is not ILS;
  - no items were found.

  The Hebrew total line is now read. Checked on a phone-sized screen.

### BUG-12 (P2): Ledger input validation
- **Where:** `routers/ledger.py:52` (CUSTOM check), `:76` (`settled_by`), `plants_app.py:109` (JSON-safe 422 handler).
- **Repro:**
  - `CUSTOM` with total 100 and shares 30/30, or 150/−50, was accepted, so the balance drifted from the real split.
  - `total_amount: Infinity` passed `gt=0` and made NaN shares. On SQLite that was a 500; on Postgres it would likely be stored and break every later balance response (not checked on Postgres).
  - `settled_by` took any text; descriptions over 255 characters were accepted (Postgres would reject them with a 500).
- **Fix:** CUSTOM shares must add up to the total; one share alone fills in the other; shares must be ≥ 0; money fields reject Infinity/NaN; `settled_by` must be Tamir or Mikush; text lengths match the database columns. The 422 error handler no longer crashes when the rejected input is Infinity. The UI doesn't offer CUSTOM, so this was reachable through the API only.

### BUG-13 (P2): Stored XSS through a recipe ingredient unit
- **Where:** `templates/hub.html:4684`; also the grocery category header.
- **Repro:** create a meal whose ingredient unit is `<img src=x onerror=...>` and open the recipe → the script runs (confirmed in the browser).
- **Fix:** both values go through `escapeHtml`.

### BUG-14 (P2): Voice language mix-up and a "sticky" fallback
- **Where:** `templates/hub.html:7503` and the `AI_RATE_LIMITED` branch of `_runBrainDumpFetch`.
- **Repro:** the browser-speech fallback started in `en-US`, so Hebrew speech came out as English gibberish until the language chip was tapped. One `AI_RATE_LIMITED` reply switched the mic to browser speech until the page was reloaded.
- **Fix:** the default follows the phone's language (Hebrew → `he-IL`); a saved choice still wins. After a rate limit, the mic uses browser speech only for the retry window the server suggests (30–300 s).

### BUG-15 (P2): Receipt totals and Brain Dump amounts, hardened
- **Where:** `services/gemini_service.py` `calculate_receipt_totals`; `routers/receipts.py` Brain Dump expense loop.
- **Repro:** found by the new money tests. `/api/receipts/recalculate` with items that have no `split_rule` → total ₪0, because those items fell into none of the three buckets. A Brain Dump expense with `amount: "abc"` → HTTP 500.
- **Fix:** a missing or unknown split rule now counts as 50/50; an unreadable or non-finite amount skips that one expense. The UI always sends split rules, so this only hardens the API.

### BUG-16 (P1): Double-tap on a partial Settle Up recorded the payment twice
- **Where:** `routers/ledger.py` `settle_up_ledger`; `templates/hub.html` `submitSettleUp`.
- **Repro:** in the browser at phone size, Settle Up with a ₪10 partial amount, tap twice → two partial settlements, and the balance dropped by ₪20 (47.29 → 27.29).
- **Fix:** settle-ups are serialized; an identical partial payment (same payer and amount) within 60 s returns `duplicate: true` instead of recording it again; the button ignores taps while a request is in flight. A failed expense delete now shows a message instead of doing nothing.

### BUG-17 (P2): Deletions didn't reach the other phone's live grocery list
- **Where:** `routers/groceries.py` `sync_groceries`; `templates/hub.html` `pollGrocerySync`.
- **Repro:** two items on the list; phone A deletes the older one. Phone B's 5-second sync asks "anything newer than max(updated_at)?", and a deletion doesn't change that, so B keeps showing the deleted item until the 60-second full reload. While shopping together, that can mean buying something already crossed off.
- **Fix:** the phone sends how many items it shows, and the server reports a change when the count differs, including when the list becomes empty. Clients without the count behave as before.

### BUG-18 (P2): Double-tap on Meal → Cart doubled ingredient amounts
- **Where:** `templates/hub.html` `submitMealToCart`.
- **Repro:** two pushes of a recipe with "Onion 3 pcs" → the list shows Onion 6 pcs (checked with two API calls; the server adds the amounts on every push, as designed).
- **Fix:** the button ignores taps while a push is in flight.

### BUG-19 (P1): One plant could take down the whole Plants tab
- **Where:** `routers/plants.py` `PlantCreate`/`PlantUpdate`, `WaterLogCreate`/`WaterLogUpdate`, `calculate_plant_metrics`.
- **Repro:** create a plant with `initial_interval_hours: 1e9`. The plant is saved, then the due-date math overflows (`OverflowError: date value out of range`), and from then on `GET /plants/api/list` returns 500 for everyone. A watering dated days in the future was also accepted, which pushed the next reminder out by days.
- **Fix:** intervals must be above 0 and at most one year; pot size and intervals must be finite; waterings more than 10 minutes in the future are rejected with a clear message. The metric math also clamps any bad value already stored, so an existing row can't break the list.

### BUG-20 (P2): Validation errors showed "[object Object]"
- **Where:** `templates/hub.html` `apiErrorMessage()`, used by every form that reports a server error.
- **Repro:** any 422 (for example a CUSTOM split that doesn't add up, or a future watering time) displayed "[object Object]", because FastAPI sends `detail` as a list and the forms passed it straight to `new Error()`. The plant forms threw away the server's reason entirely.
- **Fix:** one helper turns string or list details into readable text, such as "watered at: Watering time can't be in the future."

### BUG-21 (P2): Absurd integers caused HTTP 500
- **Where:** `routers/dates.py` movie payloads, `routers/meals.py` `MealCreatePayload`.
- **Repro:** a movie with `release_year: 10**20` → 500. On Postgres, anything above 2,147,483,647 would also fail.
- **Fix:** release year 1870–2200, runtime 0–2000 minutes, prep time 0–10000 minutes.

### BUG-22 (P1): The wrong items were crossed off the grocery list
- **Where:** `services/gemini_service.py` `item_matches_grocery_name()` (used by receipt commits, Brain Dump check-offs and the Meal → Cart preview).
- **Repro:** with garlic (שום), tea (תה) and Tea on the list:
  - a receipt line "שומשום מלא" (sesame) crossed off garlic;
  - "Steak" crossed off "Tea";
  - "שוקולד חלב" (milk chocolate) crossed off tea, because the milk alias "חלב יוטבתה" contains the letters "תה".

  The crossed-off item then looked bought and could be forgotten in the shop. In Meal → Cart, sesame showed as "already on the list" when garlic was, so it was never added.
- **Fix:** names now match by whole words, and two names the Hebrew dictionary knows as different products never match, unless one is a variant of the other ("עגבניות שרי" still crosses off "עגבניות"). Still imperfect: an English line like "Rice crackers" can cross off "Rice". It's tested with 10 Hebrew/English cases plus endpoint tests.

---

## Open (not fixed here)

### OPEN-01 (P1): Built-in default passcode and secret key
`security.py:10-11` falls back to the passcode printed in the README and to a hard-coded `SECRET_KEY` when the env vars are missing. The session cookie is `HMAC(SECRET_KEY, passcode)`, so with both defaults anyone could log in, or compute the cookie, from this public repo. I could not check the live service. **Action for Tmimer:** in Render → apartment-hub → Environment, make sure `APP_PASSCODE` (a long, non-default one) and `SECRET_KEY` (random, 32+ characters) are both set. Failing hard at startup when they are missing was left out, because it would take the live app down if one is missing today.

### OPEN-02 (P2): The session cannot be revoked (partly fixed)
Fixed: the cookie is now `Secure` whenever the request came over HTTPS (`f205791`), and still works on http://localhost. Still open: the cookie is the same deterministic token for everyone and every login. Logout only deletes it in that one browser; nothing expires it on the server. Changing `SECRET_KEY` or the passcode is the only way to log every device out. Suggestion: a server-side token version.

### OPEN-03 (P2): `/health/audit-logs` is public
`plants_app.py:122` / `routers/health.py:137`. It shows only plant watering-log ids and timestamps (low sensitivity) and runs a query without login. Left alone in case an uptime script uses it.

### OPEN-04 (P2): Re-scanning the same receipt later (fixed as a warning, `2478fca`)
BUG-05 already stops double taps and retries within 10 minutes. For a re-scan days later, the receipt review now shows "This looks like a receipt already added on DD/MM/YYYY…" when an earlier committed receipt within 60 days has the same total and the same priced lines. It is a warning, not a block, so a genuine repeat purchase can still be committed. No schema change was needed.

### OPEN-05 (P2): Splitwise import currency (fixed, `c058255`)
Rows whose Currency is not ILS/NIS are now skipped, and listed by name in the import message so they can be added by hand in shekels. Before, a USD row was imported as the same number of shekels.

### OPEN-06 (P2): Postgres string lengths (fixed for AI text, `3675c3a`)
AI-provided names, units, categories, descriptions and merchant names are now clipped to their column sizes in the Brain Dump, receipt commit and purchase-history paths. A follow-up (`4e12c1e`) adds one database hook that clips every over-long string to its column size before any insert or update, for all models, so long text typed in any tab can't hit Postgres's length check either. Not tested against a real Postgres; SQLite was used, with a test that checks the clipping on insert and update.

### OPEN-07 (P2, unverified): Phone audio formats with Gemini
Android Chrome records `audio/webm` (Opus) and iOS records `audio/mp4`. I'm not sure Gemini accepts WebM audio: its documented audio list may not include it. The app falls back to Groq Whisper, which accepts both, but only if `GROQ_API_KEY` is set. **Action:** record one voice Brain Dump on each phone and check the banner says it was transcribed.

### OPEN-08 (P2): e2e tests skip locally
`tests/test_e2e_hub.py` needs Playwright's Chromium (`python -m playwright install chromium`), which I didn't download. Its screenshot folder was hard-coded to a path on another machine; it now uses `E2E_SCREENSHOT_DIR` or a temp folder (`7e98342`).

### OPEN-09 (P2, unverified): Service worker registration
In the desktop app's browser pane, `/sw.js` registration failed with "unknown error fetching the script", although the server returns it with 200 and the right headers. This is probably a limitation of that pane; check on a real phone that the PWA still installs.

### OPEN-10 (P2, design choice): Exporting the week to groceries twice adds the amounts again
Confirmed with API calls: exporting a week with "Onion 3 pcs" twice turns an existing "Onion 6 pcs" into 12. Summing is documented behaviour (it merges with what is already on the list), and the button asks for confirmation first, so I left it. If re-exporting after changing the plan is common, a "replace planned amounts" mode would be the fix.

### OPEN-11 (P2, suggestion): Watering reminders at night
The reminder worker runs every 30 minutes around the clock, so a plant that becomes due at 03:00 sends a push to both phones at 03:00. Each plant still reminds at most once every 16 hours. A quiet-hours window (for example 22:00–08:00 Israel time) would be a small change, but it changes behaviour, so I left it for Tmimer to decide.

## Privacy note (public repo)
No API keys, tokens or database passwords were found anywhere in the git history (all 52 commits were scanned; every match was a placeholder or a test fixture). The public repo does include the household's first names (README, UI, prompts) and the Supabase project ref in `DEPLOYMENT.md`. Neither is a secret, but Tmimer may prefer to make the repo private if it doesn't need to be public.

## Decisions made overnight
- Worked only on the `bughunt` branch and pushed it; nothing was merged into `main`, because a push to `main` triggers a Render deploy.
- OPEN-01 (default passcode / secret): did not make the app refuse to start without them, because that could take the live site down if one is missing on Render today. Left as a check for Tmimer.
- BUG-05: an identical receipt commit within 10 minutes counts as a duplicate; after that it counts as a new receipt (see OPEN-04).
- BUG-10: the default upload limit is 15 MB (`MAX_UPLOAD_MB`), about 10× the size of the hub's re-encoded receipt photos.
- OPEN-03: left `/health/audit-logs` public. It exposes only plant watering-log ids and times, and an uptime script may rely on it.
- OPEN-04: a re-scanned receipt gets a warning, not a block, so real repeat purchases still work.
- OPEN-05: non-shekel Splitwise rows are skipped and named, not converted, because the app has no exchange rates.
- BUG-16: an identical partial payment within 60 seconds counts as a double tap.
- Phone UX check at 375×812: no page-level horizontal overflow on any tab; every text field is at least 16px (no iOS zoom on focus); the balance refreshes right after a receipt commit. Left as is: the viewport disables pinch-zoom (`user-scalable=no`), which is a deliberate app-like design choice but makes small text harder to read; a few buttons are 24–29px tall.

## For Tmimer at 10:00
1. **Merge `bughunt` into `main`?** (41 commits; all 293 tests pass.) This deploys to Render. Read this report first, or open a PR to review the diff.
2. **Render → apartment-hub → Environment:** check that `APP_PASSCODE` (long, not the README default) and `SECRET_KEY` (random, 32+ characters) are both set (OPEN-01). If either was missing, set it. Setting or changing either one logs both phones out once.
3. **After deploying, on both phones:** record one voice Brain Dump in Hebrew and check it is transcribed (OPEN-07), and check that the app still installs to the home screen (OPEN-09).
4. **Optional:** make the GitHub repo private if it doesn't need to be public (privacy note above).
   - **No key needs rotating:** I scanned the full git history and no API key, token or database password was ever committed.
   - **Heads-up:** your local `.env` points at the production database. `pytest` is now safe (the new `conftest.py`), but `python plants_app.py` and the `scripts/` still use production unless you set `DATABASE_URL` first.
5. **Two small design calls (no rush):** should re-exporting the week replace the planned amounts instead of adding them (OPEN-10)? And should plant reminders stay quiet at night, say 22:00–08:00 (OPEN-11)? Either is a quick change once you decide.
