# Changelog

What changed in each version pushed to users, newest first. Every push that
bumps `VERSION` must add a `## <version>` section here with at least one
bullet: CI refuses the push otherwise, and the in-app update prompt shows
these bullets to anyone updating. Entries before 2026-09-24 were rebuilt
from the commit history.

## 2026-12-30
- Trading Plan: "Load into Editor" now really fills the editor with the saved plan. Before, the fields could stay blank in the browser
- After loading a plan, the page scrolls up to the editor and confirms which plan was loaded

## 2026-12-29
- Editing a trade's entry date, quantity or price now updates its tax lot too. Before, the Group by ticker table and the position's detail panel could show different sizes (for example 10 contracts in the table, 20 in the detail)
- Trades already affected are repaired automatically the first time each log opens after this update. This also corrects a few older IB imports whose opening lot showed the closing fill
- Position detail: options' Cost Basis and Total Basis now include the contract multiplier (10 contracts at $2.85 is $2,850, not $28.50)
- Position detail: tax lot dates now use your date format from Settings

## 2026-12-28
- Export for Review now includes, under each trade's chart, its chart notes, any chart screenshots attached to the trade, and the trade plan it's linked to (with the plan's own pictures). Attachments that aren't pictures, or that aren't on this computer, are listed by name
- Export for Review no longer shows "nan" in the Tags or Notes column for trades that have none
- Plan → Trading Plan: "Load into Editor" now fills the editor with the saved plan, and "Clear Plan" now empties it. Before, both left the editor unchanged
- Plan → Allocation Plan: your saved numbers, and any changes you haven't saved yet, are still there when you come back from another page
- Plan → Allocation Plan: the wording now explains that a Reset is a limit on how much you can lose, not money set aside in a separate account. Your whole account stays available for trading; you track each Reset from the account value when it starts
- Journal: your table columns and their order are saved as you change them (the "Set current view as my default" button is gone), and a newly opened log starts with your current layout

## 2026-12-21.1
- The thinkorswim CSV import now also reads the Transaction History export (Equities & Options), with each trade's fees added to its notes
- That export doesn't say whether a fill opened or closed a position, so Trade Log works it out from what your log held when the file starts. For a sale with nothing before it to close, you choose whether such sales closed positions bought earlier or opened shorts; every line it had to guess is marked for you to check
- Options that expired with no closing fill in the file are flagged so you can close them, and stock received from an option assignment is brought in at its assignment price

## 2026-12-21
- New thinkorswim import on Data → File Import (also works for paperMoney). Upload your Account Statement CSV (Monitor → Account Statement → Export to File) to bring in your trades with their real fill prices, spreads included, with buys and sells paired into trades by open/close
- Screenshot import (beta): drop in a thinkorswim screenshot and Trade Log works out whether it shows an order list, your Positions panel, or both. Filled orders become trades; working and canceled orders are read but left out; each position becomes an open trade at its average cost, on an entry date you pick
- Every line is checked against your log before import: anything already there is unticked, so the same screenshot or statement can't go in twice, and near matches (a trade you may have typed in by hand, a position with a different size) are flagged for you to decide
- You check and sign off on what was read before anything imports: tick or untick lines, fix any value in the table, then confirm. Your sign-off is noted on each imported trade
- The screenshot reader installs with this update (about 80 MB). If it didn't, the screenshot tab has a one-click button to set it up
- Updates now install new add-ons reliably on Windows. Before, an update that needed one could finish without installing it
- Prices from Yahoo Finance are more reliable on slow connections: fewer requests at once, longer timeouts and an automatic retry, and a failed lookup is no longer remembered, so prices come back as soon as the connection does

## 2026-11-24
- Every save in the Journal's action bar (Edit, Add / Exit Lots, Dividend, Roll, Close / Stops, Spread, Tag) now shows a confirmation you have to click OK on. Your table selection is cleared after each save, so a second click can no longer save onto the next trade in the list by mistake. Pick the next trade, check its ticker and date, then save
- Add to Position and Exit in Pieces stay on the same trade after you save, instead of jumping to the first trade in the list
- Full app: shorts show a negative quantity in the trade table and in Group by ticker
- Tags are listed A to Z everywhere, whether or not they start with a capital, including on each trade
- Consolidate Scaled Positions now finds trades you typed in by hand alongside your broker's trades for the same stock. Hand-entered trades used to be kept apart because they carry no broker account
- When IB's history doesn't reach back to your buys, a sale it brings in now closes the hand-entered trades whose sizes add up to it (two buys of 100 closed by one sale of 200). Before, it only matched a single trade of exactly that size. Those trades keep your notes and tags

## 2026-11-11.1
- Trade Log now opens in Easy mode. Turn on "Full app" in the sidebar to get every page back; each log remembers your choice, so if you've switched once it stays the way you left it
- Easy mode's open-trades table now shows Entry Date, Ticker, Price, Q, Tag, Open PnL, Stop and Distance from Stop, then Notes. Shorts show a negative quantity. Distance from Stop is how far the live price is from your stop as a % of the price: positive while there's room left, negative once it's through

## 2026-11-11
- Separate trading logs: the new 📒 button at the top of the sidebar switches between logs, each a completely blank, separate journal with its own trades, tags, settings, balances, equity curve and backups. Create, rename or remove logs there; removing one only moves it aside, nothing is deleted. Your existing journal is the "Main log". Cloud Sync covers the Main log only
- Easy mode: turn off "Full app" in the sidebar for one simple page with a trade entry form, your open trades with live P&L and stops, and boxes to close, tag or delete a trade. Tags can be picked or created as you type. Each log remembers its own mode
- Group by ticker now shows a stop for tickers with several open trades at different stops: their share-weighted stop, marked "≈", instead of "—"
- Performance → Summary: Max Drawdown is now measured on daily totals. Before, trades closed the same day (such as the legs of a spread) were added one at a time, which could show a large drawdown that never happened. Calmar, Recovery Time and the review PDF follow suit
- Expected Ann. Return compounds in % mode (it could show a loss worse than −100%), counts open trades as held until today and same-day trades as one day
- Calmar on Summary and Benchmarks now uses a compounded annual return, matching the Equity Curve, so your Calmar and the benchmarks' compare like for like
- Mac: the app now runs from ~/.tradelog/app, so in-app updates stick instead of being lost when the app is downloaded again

## 2026-11-10.3
- Open trades logged in a foreign currency are now marked to market in that currency: P&L is (live price − entry price) in the trade's own currency, converted to USD at today's rate. Before, a move in the exchange rate showed up as trading P&L, so a position whose price hadn't changed could show a profit or loss
- The Live Price column shows foreign trades in their own currency (A$0.52, ₩71,200), and P&L (Native) now matches the native price move exactly
- Performance stats and the trade export use the same native-currency P&L. Trades in USD, and closed trades, are unchanged

## 2026-11-10.2
- New currencies for logging trades: Korean won (₩), Japanese yen (¥), Hong Kong dollar (HK$), Singapore dollar (S$) and Swiss franc (CHF), covering every non-US market the app knows. Pick them on New Trade, Edit Trade and Settings, or import them from a CSV
- Trades imported from TWS in these currencies keep their own currency instead of being stored as plain USD
- The FX Rate Entry column shows significant figures, so small rates like won (0.000744) and yen (0.0063) no longer round to 0.0007 or 0.0063 → 0.0000

## 2026-11-10.1
- Clicking a column header in the trade tables now sorts by the actual number or date: "$9.00" no longer sorts above "$10,000.00", and dates sort in date order. What's shown in each cell is unchanged; blanks ("—") sort lowest
- New Trade: the Trailing Stop checkbox, unit and amount now sit directly under the stop loss, and the Trail Amount accepts four decimals. Ticking Trailing Stop without an amount now shows an error instead of saving a plain stop
- DIAGNOSE now finds the app when it was installed to your user folder (AppData\Local\TradeLog) rather than reporting the setup as incomplete
- Running INSTALL again on an installed copy now says where it is installed and how to open it
- Windows batch files keep Windows line endings in downloads, so the installer and launchers no longer misbehave when unzipped from GitHub

## 2026-11-10
- Live prices with IB are much faster: US stocks are looked up in one batch instead of one at a time, and foreign listings (ASX, Korea, London…) go straight to Yahoo Finance, which prices them in USD, instead of failing in IB every time
- When IB can't price something, the app stops reconnecting to TWS on every click; it retries after a minute. Settings → Log now says how many symbols IB priced and how many came from Yahoo
- Import Today's Fills from TWS now keeps a foreign stock's exchange and currency: ASX, Korean and other non-US trades are saved with their exchange so live prices work, and their prices are converted to USD instead of being stored as if they were dollars
- Reconcile → Fetch positions from IB asks TWS for positions directly and waits up to 40 seconds, instead of reading a list that came back empty when TWS was slow. If IB reports no positions you now get a warning saying what to check
- Hid the "inplace keyword" warnings that filled the console window on every price download

## 2026-11-04.4
- New Settings → 🧾 Log: a status and error log of what the app does while it runs. It covers broker connections, Flex fetches, imports, stop and balance syncs, reconciles, and every error shown on screen, newest first
- Filter the log by level (error, warning, info) and area (IB, Flex, Import…), search it, and see the full detail behind an entry
- Download the log as a text file to send with a question, or clear it
- IB's own API warnings (for example "client id already in use") are recorded too, which makes connection problems much easier to diagnose
- The log is capped at about 4 MB and repeats of the same warning are recorded at most once every 5 minutes

## 2026-11-04.3
- Penny stocks: prices under $1 now show up to four decimals ($0.3823, $0.0035) instead of being rounded to two, in the trade table, positions, pop-ups and chart labels. Prices of $1 and up still show two decimals
- Entry, exit, stop, premium and target boxes on New Trade, the exit forms and the risk calculators now accept four decimals, so sub-penny prices can be typed in

## 2026-11-04.2
- Fixed IB connections failing with a blank "Connection failed:" message. Every IB feature (auto-connect, live prices, balance sync, stop sync, Test Connection) uses the same Client ID, and TWS refuses a second connection on an ID that's already connected, so overlapping requests timed out. The app now runs one IB request at a time
- IB connects in read-only mode, which is quicker and skips TWS's order sync on connect (a common cause of timeouts on accounts with lots of history)
- Failed IB connections now say why in plain English (TWS API switched off, wrong port, Client ID already in use, unanswered "Accept incoming connection?" pop-up) and what to try

## 2026-11-04.1
- Stop Loss Sync (Settings → Brokers → IB): pulls your working stop, stop-limit and trailing-stop orders from TWS/Gateway and saves each as the Current Stop of the open trade it protects. Trades with no stop also get it as their Opening Stop; a stop you already recorded at entry is kept
- New toggle to run the stop sync automatically once per session when the app opens (needs TWS or Gateway running)
- IB imports no longer bring in currency conversions (NZD.USD, EUR.USD, USD.CAD…) as positions, from either Today's Fills or Flex
- Reconcile Open Positions spots currency "positions" already in the log and offers to delete them, and ignores foreign-currency cash balances in broker positions files

## 2026-11-04
- IB Flex fetches and XML uploads now save your day-by-day account balance to the Equity Curve automatically. Before, only the separate Data → File Import button did, so routine trade imports left the curve stuck at the last time you pressed it
- Importing balance history from IB Flex now covers the whole report by default instead of only the last 30 days
- The sidebar lists the active page's sections so you can jump straight to one
- Performance adds a P&L vs Risk chart: each trade's P&L against what it risked at entry, with +2R/+1R/−1R guide lines (trades with no stop use your fixed 1R)

## 2026-10-22
- Performance → Summary now shows the Highest Open P&L — the single best unrealized profit any trade in the filter ever showed (its best price between entry and exit vs entry) — and the Avg Highest Open P&L across all measured trades
- The Tag Comparison table (Performance → Breakdown) adds Highest Open P&L and Avg Highest Open P&L columns, so you can see which tags tended to run furthest into profit before you closed
- Giveback by Trade adds a Highest Open P&L column, showing each trade's peak paper profit beside what it gave back
- Measured the same way as Giveback: closed stock trades with price history; open trades, options and non-US listings are left out

## 2026-10-16
- Performance no longer says "no balance set" in Connected to Broker mode when you've saved an Account Balance. Sharpe, Sortino, Calmar and % of Account now use it until a broker sync replaces it
- Each account can hold its own balance (Settings → Trading → Accounts), with a total and a button to use it as your Account Balance
- Allocation Plan can be saved and reloads automatically, and a saved plan's max risk per trade is checked against every new trade
- The Trade Added pop-up shows planned risk ($ and % of account) for stocks with a stop and long-only options, and warns when it's over your plan
- Journal shows a Total Open Risk line above the trade table, with its % of your account and any tickers left out for lack of a live price
- Opening a position that holds only a spread now lists its lots and trade IDs instead of coming back empty
- Journal fetches live prices when it opens instead of waiting for a click
- Edit Trade can change a trade's currency and exchange
- Trading-plan types are now Day Trade, Swing Trade and Investment (older labels are converted automatically)

## 2026-10-08
- Five pages instead of nine: Journal, Plan, Performance, Data and Settings, each with its own sections picked from a bar at the top. New Trade opens in a pop-up, and an action bar under the trade table (Edit, Lots, Dividend, Roll, Close/Stops, Spread, Tag, Chart, Delete) works on the rows you select
- Cloud Sync (Settings → Data & Sync): keep your trade log in a Dropbox, OneDrive, iCloud or Google Drive folder so it follows you between computers. It warns before overwriting changes made on both sides, and when the log is open on another computer
- Schwab and Fidelity imports now show what happened after you click Import: trades imported, open trades closed, duplicates skipped, and why any trade wasn't imported. Before, the page reloaded and the result vanished, so it looked like nothing happened
- A Schwab sale whose buy is before the fetch's From date now says so and tells you to fetch from an earlier date
- Schwab trades are filed under the name you gave the account in Name these accounts, instead of Default
- Schwab authorization: login codes pasted with extra spaces, line breaks or quotes, or as a bare code, now work. A failed attempt clears the box, since a code works only once, and the 'Authorization code is invalid, expired or revoked' error now explains the 30-second limit
- Opening the app no longer marks the database as changed when nothing was edited

## 2026-09-24.1
- Time-weighted return no longer spikes when money is withdrawn: withdrawals now count from the end of the period and deposits from the start, so draining an account can't shrink the base to almost nothing (it used to show +1,870% and then stick at -100%). Periods with under $1 invested count as flat
- Manual Entry table on the Equity Curve page shows each entry's period return
- Trading Log opens with Group by ticker on

## 2026-09-24
- Reconcile open positions against your broker (Broker Sync → Reconcile Open Positions): pulls positions live from Schwab or IB, or from a positions CSV from any broker, treats the broker as correct, and lists the adds, closes and size fixes that make the log match
- Reconcile also catches a buy and a sell on the same contract both left open (a same-day close imported as a new short, say) and turns the later one into the earlier one's exit; IB corporate-action lines like AC.ODD are matched to their stock
- IB 'Today's Trades' import no longer logs a sell of shares bought on an earlier day as a new short: each fill is matched against what the log already holds, closes those trades oldest first, and the preview shows exactly what Import will do. Fetching again later skips fills already imported
- Close several positions at once, or a whole option spread in one go (Trading Log → Close Several Positions / Whole Spreads), with live-price and expired-option pre-fills and a net spread price
- Show what changed in each version: the update prompt lists what's new, and the full changelog is in the sidebar

## 2026-09-22.2
- Fix equity-curve drawdown, CAGR on a wiped-out account, and imported fees

## 2026-09-22.1
- Show the trail amount when switching a trade to a trailing stop

## 2026-09-22
- Add a database import with an explicit overwrite warning

## 2026-09-21.2
- Let the Trade Log headers importer carry currency, FX, exchange and fees

## 2026-09-21.1
- Keep the consolidation result on screen until acknowledged

## 2026-09-21
- Add scale-in/scale-out finder that consolidates split positions
- Move Mac launcher venv to ~/.tradelog and reinstall deps on requirements change

## 2026-09-11.2
- Read currency and transaction number from imported CSVs

## 2026-09-11.1
- Fetch a missing module on startup so the CSV importer reaches every install

## 2026-09-11
- Price non-US holdings in USD, and type in the trade's own currency
- Add a tolerant CSV importer that maps unfamiliar exports
- Let a stop be moved from the Open Positions panel
- Stop dropping columns the user selected
- Repair dead sidebar CSS, and make the update prompt look like one
- Clearer labels, a visible filter panel, and a closing confirmation
- Reject an exit date that falls before its entry date
- Ship csv_smart.py through the updater, and pick up new files in the same round

## 2026-08-27
- Add non-US listings, date-format choice, richer review PDF, real-data demo
- Add an opt-in compact layout

## 2026-08-24
- Diagnose Fidelity statements that yield no text

## 2026-08-19
- Harden migration runner against duplicate-column errors
- Rebuild demo data on a normalized-risk model
- Add sector pie metrics, GBP, and per-trade currency on both sides of a trade

## 2026-07-28
- Fix Mac/Windows installer: force cryptography wheel instead of source build

## 2026-07-27.2
- Show empty-state message instead of crashing on a zero-row trade view

## 2026-07-27.1
- Fix empty-view crash on trade log after CSV import (empty-DataFrame apply gotcha)

## 2026-07-02.2
- Fix leftover launch.bat after relocation; forward to per-user install

## 2026-07-02.1
- Force uv copy-mode so installs survive cloud-synced folders
- Install to per-user folder; make Mac app reliably launchable
- Add Fidelity statement PDF import
- Mark Fidelity statement import as beta in the UI
- Ship Fidelity import: bundle module, add pdfplumber, bump VERSION

## 2026-06-19.1
- Fix app failing to start: ship schwab_client.py with builds + updater

## 2026-06-19
- Add chart MRSI + variable EMA, fractional shares, partial-exit fix; ship Schwab sync; clean up release pipeline

## 2026-06-18
- Fix partial-fill handling: free-port launcher and IB execution aggregation
- Onboarding setup tour + installer launch UX (#4)
- Add sidebar Glossary; pin reportlab dependency
- Make demo trade data logically consistent
- Move Glossary from sidebar dropdown to its own main-area page
- Add volume panel to the Trade Log trade chart
- Add 20/50/150/200 SMA overlays to the trade chart
- Collapse weekend gaps on the trade chart
- Mark entry/exit price on chart; move Notes into main Add Trade form
- Highlight required Add Trade fields in a green box
- Make trade chart, buttons, and expander headers follow the active theme
- Theme section headings, number steppers, and file uploader
- Theme form-submit buttons and chart text on light themes
- Match data tables to theme via launch-time base + auto-restart on theme flip
- Fix restart prompt crash: st.iframe height must be >= 1, not 0
- Make updates complete + actually deliverable: bump VERSION, ship launch.py

## 2026-05-27
- Release 2026-05-27: exchange column, Mac bundled-uv installer, launch fixes

## 2026-05-25
- Trade Log v1 with dev workflow
- Fix live prices, spread net price, dropdown styling, stats 3-way P&L mode
- Add GitHub Actions auto-release and tracked installer assets
- Fix Actions release permissions
- Harden installer: OneDrive/ProgramFiles guards, venv cleanup, python.exe verification
- Fix database locked error: add WAL mode and 15s connection timeout
- Fix Select All error: apply selection before widget instantiation
- Equity curve: add date range filter and daily balance table
- Fix Styler.applymap -> map for pandas 2.1+
- Major feature expansion: equity stats, spread tagging, IB Flex cycle-split fix, UI polish
- Add cross-OS install test; gate release on test pass
- Add Mac release build; fix Windows launcher port
- launch.vbs: scan for free port starting at 8502
- Add in-app update checker and installer
