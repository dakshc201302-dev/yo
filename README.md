# Protein Deal Sniper (24/7 Free on GitHub Actions)

Monitors **Blinkit, Flipkart Minutes, BigBasket, Swiggy Instamart, and Zepto** every 15 minutes for steep markdowns on:
- **High-Protein Paneer**
- **Tofu**
- **Chicken (Breast & Bone-in)**

Sends instant Telegram alerts only when an in-stock item hits a real steal rate or drops 45%+ below its own 21-day rolling median (blocking fake MRPs).

## Setup (3 Secrets)
Go to **Settings → Secrets and variables → Actions → New repository secret** and add:
1. `TELEGRAM_BOT_TOKEN`
2. `TELEGRAM_CHAT_ID`
3. `DELIVERY_PINCODE`

Then go to **Actions → Protein Deal Sniper → Run workflow** to verify with a test Telegram ping.

## Editing Thresholds
Edit `catalog.csv` directly on GitHub to tweak `steal_cost_per_g`, `sanity_max_cost_per_g`, or `min_discount_vs_median_pct`.
