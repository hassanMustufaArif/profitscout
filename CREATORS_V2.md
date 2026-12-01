# Creators v2 + Free blur + one-time unlock

Branch `hark/creators-v2` in both repos (API: profitscout, app: tikprofitpro-v2). Built on 2 Dec 2026.
It already includes everything on `main` up to 2 Dec 2026 (journey tracking, GROQ_MODEL, the second autopilot run, pricing/login changes), so it merges into `main` with no conflicts.
**Everything is behind flags. With the flags off, the app behaves exactly as it does today.**

## What was built

### 1. Creators per product (CREATORS_V2_ENABLED)
- `scripts/fetch_product_creators.py`: a weekly job. It asks the Apify actor `lergassy~tiktok-shop-sales-tracker` which creators sell each product, keeps the top 10 per product by promo views, and saves them.
- `.github/workflows/creators.yml` runs every Monday 03:00 UTC (08:00 Pakistan time), or by hand. It only runs when the repo **variable** `CREATORS_V2_ENABLED` is `true`.
- `GET /products/{id}/creators` returns:
  - **exact** creators (from that job)
  - **similar** creators: same category and a price band (0.5x–2x), from the existing creators table, top by GMV
  - a **Find more** link to TikTok Affiliate Center
- The product drawer has a "Creators selling this" section.

### 2. Free blur (FREE_BLUR_ENABLED). All locks happen on the server.
The rule we followed: show the signal, lock the answer.

| Where | Free user sees | Locked (never sent by the API) |
|---|---|---|
| Products list (`/products`, `/search`, `/products/tier/*`, `/products/{id}`) | Revenue and units on the **top 3** rows. Every row keeps its name, picture, price, score, stage, growth %, and a revenue bucket ("$5K+"). The header and footer read "You're seeing 10 of 200 products · See all 200". | Revenue, units, ad spend, video/live revenue on rows 4–10. The UI draws a fake blurred number instead. |
| Shops catalogue (`/shops/catalogue`) | Revenue of top products that are in the top 3 | the other top products' revenue |
| Drawer > Suppliers | "🔒 Supplier found · margin 35–45% · See exact cost", the supplier count per marketplace, a High/Medium/Low margin badge, and the minimum order | exact unit cost, supplier name, link, exact margin |
| Drawer > Creators | "12 creators selling this · 8 with email". The first 2 rows show a masked handle (`ke•••••rd`), rounded followers (~410K), rounded video views, and a masked email (`j***@gmail.com`). | Rows 3+ are blurred placeholders. Email, profile link, and best-video link are never sent to Free users. |
| Creators tab (`/creators`) | Masked emails (`j***@gmail.com`) and "you're seeing 10 of 2,006" | real emails (already locked before) |

Upgrade copy comes from the blur research: "8 creators with emails sell this. **Unlock contacts**", "You're seeing 10 of 200 products. **See all 200**", and "Real supplier cost, exact margin, and 8 creator emails. Pro $39/mo · cancel anytime".

Pro, Ultimate, and admins see everything, as before.

### 3. One-time unlock (default "$1 per product")
- The drawer shows an **"Unlock this product for $1"** button with **"or go Pro for unlimited"** next to it.
- `POST /create-unlock-checkout {product_id}` opens a Lemon Squeezy checkout for the variant in `LS_UNLOCK_VARIANT_ID`. Custom data carries the signed user id plus a signature over (user id, product id), so a hosted link can't be edited to unlock a different product.
- Webhook: a **new branch only** for that variant. `order_created` (status paid) adds rows to `product_unlocks`. `order_refunded` revokes them. It never touches `users.plan` or credits. If `LS_UNLOCK_VARIANT_ID` is unset the branch never matches, so subscriptions and credits work exactly as before.
- An unlocked product shows its exact creators, emails, video links, revenue, and suppliers to that user.
- Suppliers come through `GET /products/{id}/unlocked-suppliers/{platform}` (Alibaba/AliExpress). It reads the same verified supplier list and **uses no credit**, because the unlock was paid with money. The credit system and sourcing code were not changed.
- **Turning it into a pack later needs no code change.** Set `UNLOCK_PRICE_LABEL=$9` and `UNLOCK_PACK_SIZE=15`, and point `LS_UNLOCK_VARIANT_ID` at a $9 variant. The button then reads "Get 15 product unlocks for $9", and the drawer offers "Use 1 of your N unlocks" (`POST /products/{id}/unlock/claim`).
- **Fees:** Lemon Squeezy takes 5% + $0.50, so **about $0.45 of each $1 reaches you**, and one $15 chargeback wipes out ~33 unlocks. The blur research recommends selling Pro, or a pack of at least $9. Lemon Squeezy also stops processing on 31 Mar 2027.

## Env vars and flags
API (Render > Environment):

| Name | Default | What it does |
|---|---|---|
| `CREATORS_V2_ENABLED` | false | turns on `GET /products/{id}/creators` |
| `FREE_BLUR_ENABLED` | false | Free GMV only on the top 3, supplier teaser, masked emails, "10 of 200" |
| `LS_UNLOCK_VARIANT_ID` | – | Lemon Squeezy variant id of the unlock product. Empty = no unlock button and no webhook branch. |
| `LS_UNLOCK_PRODUCT_ID` | – | optional: the LS product id, also matched in the webhook |
| `UNLOCK_PRICE_LABEL` | `$1` | what the button says. Must match the LS price. |
| `UNLOCK_PACK_SIZE` | `1` | unlocks per purchase (1 = this product, N = a pack) |
| `UNLOCK_KIND` | `all` | what an unlock opens: `all`, `creators` or `suppliers` |
| `UNLOCK_REDIRECT_URL` | `https://tikprofitpro.shop/products?unlock=success` | where LS sends the buyer back (`&product=<id>` is added) |
| `TIKTOK_FIND_CREATORS_URL` | TikTok Affiliate Center creator search | the "Find more" link |
| existing: `LEMONSQUEEZY_API_KEY`, `LEMONSQUEEZY_STORE_ID`, `LEMONSQUEEZY_WEBHOOK_SECRET`, `CHECKOUT_SIGNING_SECRET` | | already set for Pro |

App (Cloudflare Pages > Settings > Environment variables, then redeploy): `VITE_CREATORS_V2=true` and `VITE_FREE_BLUR=true`.

GitHub (profitscout repo > Settings > Secrets and variables > Actions):
- Secrets: `APIFY_TOKEN`, `SUPABASE_URL`, `SUPABASE_KEY` (service role)
- Variable: `CREATORS_V2_ENABLED` = `true`

## Database
Run `supabase/migrations/20261202_creators_v2.sql` in the Supabase SQL editor. It is additive only (IF NOT EXISTS) and safe to run twice. It adds:
- creator columns: followers, video_count, promo_views, best_video_url, earns_commission, source, last_fetched_at
- product_creators columns and an index on `tiktok_product_id`
- the `product_unlocks` table, with RLS on

## Loading the first 50 products' creators
The first run is already done (2 Dec 2026, $1.10 of Apify credit). The files are on the build machine as `apify/output/creators_50_2026-12-02/` (ask Hark for them; scraped data is never committed to git):
- `product_creators.csv`: one row per creator per product
- `seed.sql`: paste into the Supabase SQL editor **after** the migration. It fills empty creator fields only and never overwrites Kalodata numbers.
- `seed.json` + `raw.json`: the same data as JSON, plus everything the actor returned

The seed is the 50 highest-scoring Hot products (score 80+) from the live catalogue. 44 were still on TikTok Shop US, and 32 of those had creators: 288 creators, 139 of the rows with an email.

## Lemon Squeezy setup (you do this once)
1. Lemon Squeezy > Products > **New product**: name "Unlock product", **single payment**, price **$1.00** (or your pack price).
2. Open the product, copy the **variant id** (Variants tab, or the number in the variant's URL).
3. In Render, set `LS_UNLOCK_VARIANT_ID=<that id>` and `UNLOCK_PRICE_LABEL=$1`.
4. The webhook already has `order_created` and `order_refunded` ticked (all 18 events are on).
5. Test mode first: buy one unlock with the LS test card and check that the product opens in the drawer.

## Test it on Windows (VS Code)
Your folders are assumed to be:
- API: `C:\Users\Admin\Downloads\Projects\profitscout`
- App: `C:\Users\Admin\Downloads\Projects\tikprofitpro-v2`

Open VS Code > Terminal > New Terminal (PowerShell).

### API tests (no internet, no real database)
```powershell
cd C:\Users\Admin\Downloads\Projects\profitscout
git fetch fork
git checkout hark/creators-v2
python -m venv venv
.\venv\Scripts\Activate.ps1
pip install -r requirements.txt pytest
python -m pytest tests -q
```
You should see `176 passed`.

### App build and tests
```powershell
cd C:\Users\Admin\Downloads\Projects\tikprofitpro-v2
git fetch fork
git checkout hark/creators-v2
bun install --frozen-lockfile
bun run build
bunx vitest run
```
The build ends with `built in …s`, and the tests show `53 passed`.

### See the blur locally
1. Create `C:\Users\Admin\Downloads\Projects\profitscout\.env.local-test` with your usual API env, plus:
   `CREATORS_V2_ENABLED=true`, `FREE_BLUR_ENABLED=true`, `LS_UNLOCK_VARIANT_ID=<test-mode variant id>`
   (only against a **test** Supabase, or after running the migration)
2. Start the API: `uvicorn main:app --reload --env-file .env.local-test`
3. In `C:\Users\Admin\Downloads\Projects\tikprofitpro-v2\src\lib\api.ts`, temporarily set `BASE_URL` to `http://127.0.0.1:8000`. **Don't commit this.**
4. Create `C:\Users\Admin\Downloads\Projects\tikprofitpro-v2\.env.local` with:
   ```
   VITE_CREATORS_V2=true
   VITE_FREE_BLUR=true
   ```
5. Run `bun run dev`, open http://localhost:8080/products, and sign in with a Free account. Rows 4–10 show blurred revenue. Opening a product shows the supplier teaser, the creators section, and the unlock button.

### Fetch creators by hand
```powershell
cd C:\Users\Admin\Downloads\Projects\profitscout
$env:APIFY_TOKEN="apify_api_..."
python scripts\fetch_product_creators.py --dry-run --product-ids 1729405850428937058
python scripts\fetch_product_creators.py --csv-only --product-ids 1729405850428937058 --budget 0.10
```
`--write` also needs `$env:SUPABASE_URL` and `$env:SUPABASE_KEY`, and the migration must have run.

## Going live (in order)
1. Merge `hark/creators-v2` into sodewala45/profitscout and sodewala45/tikprofitpro-v2. These are standalone forks, so push the branch to upstream first, then merge.
2. Run the migration in Supabase, then (optionally) `seed.sql`.
3. Create the Lemon Squeezy unlock product, then set the Render env vars above and redeploy.
4. Set `VITE_CREATORS_V2` / `VITE_FREE_BLUR` in Cloudflare Pages and redeploy.
5. Add the GitHub secrets and the `CREATORS_V2_ENABLED` variable for the weekly job.

To switch off: set the flags back to `false` (API and app) and redeploy. The tables can stay.

## Not done / notes
- **No "1 free reveal a day".** The research says it helps retention but can hurt revenue; it should be A/B tested first.
- **Amazon suppliers are not part of the unlock.** That search is a live, credit-charged search in the sourcing code, which this branch doesn't touch.
- **Unattributed unlock purchases.** An unlock bought through an unsigned link (not from the app's button) is logged and not recorded. Refund it or add the row by hand.
- **Similar creators** use the old Kalodata creators table (no data date) matched on `niche`/`category`. Rows without a category are never suggested.
- **Video views:** the research says keep video views visible, so Free sees rounded views. Only the video link is locked.
- **Legacy `/creators`** for paid users still returns every email with no daily cap (unchanged).
- **Journey funnel:** a $1 unlock is not a plan upgrade, so it is not logged as `payment_success`. Plan upgrades, checkouts and the app's `upgrade_click` events are logged as on `main` (the new locked-email link in the Creators tab also sends `upgrade_click` from `creator_contact`).
