# MinReader: project context

MinReader (named like her MinTorrent) is Mindy's personal RSS reader, replacing feeder.co. She is the only user. It is deliberately
minimal: three columns (feeds, posts, open post), read/unread, mark a feed or everything as
read, bookmarks (never call them "starred"), add/edit/remove feeds, and feed sorting (drag and
drop custom order, name A to Z / Z to A, most / fewest unread). No AI, no extra features unless
she asks.

## How it works

- `Fetch Feeds.py` runs in GitHub Actions every 5 minutes (`Update Feeds.yml`). GitHub
  often skips scheduled runs, so the page starts an update itself (`updateIfStale`, same as
  the refresh button but quiet) when `index.updated` is over 20 minutes old. It reads
  `Feeds.json`, keeps posts for 30 days (max 300 per feed), and writes `data/index.json`
  (feed list plus post metadata) and `data/content/<first 2 chars of id>.json` (sanitized
  post HTML, via nh3; feedparser's own sanitizing is off because it drops `srcset`). The
  `data` folder is carried between runs with actions/cache; on a cache miss it falls back to
  downloading the live site's data. The workflow's `tidy` job deletes older caches, and pip
  packages are pinned to exact versions in the workflow. A run stops rather than erase saved
  posts (broken `Feeds.json`, or no cache and the live site failing). `firstSeen` in the index
  dates posts that have no date of their own, so they don't come back as new after 30 days.
- Files published to Pages are listed in the workflow's `cp` line. A new page file must be
  added there (the tests read that line, so they catch a missing one).
- The page is static on GitHub Pages. Reading progress and bookmarks sync through the GitHub
  contents API with a fine-grained token saved in each browser's localStorage:
  `State.json` holds `{read: {id: unixTime}, bookmarks: {id: postMetadata}}`, and each
  bookmark's text is saved to `Bookmarks/<id>.html` so it outlives the 30-day window.
- Changes are queued (`reader-pending` in localStorage), saved 4 seconds after the last
  change, and replayed on top of a fresh copy of State.json, retrying on 409/422, so two
  devices never overwrite each other. Open tabs share that one queue: each change has a
  `key`, the queue is always re-read from localStorage before it's changed, saves take a
  Web Lock (`minreader-save`), and the `storage` event shows other tabs' changes.
- Every request gives up after 30 seconds (`REQUEST_LIMIT`), since a phone can freeze one in the
  background forever. Other devices' progress loads every 30 seconds, and when the page or
  its window comes back (`focus`, `visibilitychange`, `pageshow`), even with changes
  waiting; during a save it loads right after.
- Open tabs update themselves: the workflow makes `?v=` from the contents of index.html,
  Reader.css and Reader.js (not the commit, which changes with every saved read mark).
  `checkVersion` compares the `?v=` on Reader.js with the published index.html, and
  `reloadIfUpdated` reloads when the page is left, or when it comes back with no post open,
  once nothing is waiting to be saved.
- Android closes the app after a while in the background, so `savePlace` keeps the open post and the spot in
  the list when it's left (`reader-place`, 12 hours): in sessionStorage for reloads, and on touch screens also
  in localStorage, because the phone can start it from scratch. A new PC window starts fresh. The spot is a
  post, not a distance, since new posts come in above it. Scrolling inside a post can't be read (sealed frame),
  so on the phone the page never reloads itself while a post is open.
- The tap highlight is off (`-webkit-tap-highlight-color` on html), because post rows are
  focusable and Chrome flashed the whole row when a button in it was tapped.
- `State.json` also holds `feedSort` and `feedOrder` (feed ids), so sorting syncs too.
- Editing a feed's address writes its old id into its `Feeds.json` entry (`"id"`), so its
  post ids, read marks and custom order position stay the same.
- Commits to `State.json` and `Bookmarks/` don't trigger the workflow (`paths-ignore`).
- Post text is shown in a sandboxed iframe (no scripts, no same-origin) on top of the
  server-side sanitizing, because the page holds the access key. Each post gets a new
  iframe (`showInFrame`), because changing `srcdoc` in place adds a history entry and breaks
  the phone's back gesture.
- Only http(s) addresses are used for post links, feed websites and images (`web_url` in
  Python, `webUrl`/`openLink` in Reader.js), since a `javascript:` link opened from the page
  could read the key. index.html has a Content Security Policy (scripts from the site only,
  GitHub API for saving), and the page won't run inside another site's frame.
- Interaction: feeds are dragged directly (mouse: press and move 5px; phone: hold 420ms then
  slide). Right-click (phone: hold and release) opens a menu on feeds, posts, All posts and
  Unread. The feed view's ⋯ button opens the same feed menu. Sorting is a quiet "Sort"
  button next to FEEDS: rows Custom, Name and Unread, with up/down direction arrows.
- Posts have quick actions (read/unread, bookmark, open original). They sit at the end of the
  meta line as plain icons (no box), below any thumbnail. With a mouse they show on hover;
  on touch screens they always show. Feeds show a ⋯ button on hover in place of the unread count.
- Column widths: drag the gaps between columns; double-click a gap to reset. Saved per device
  in localStorage (`reader-widths`), not synced.
- Opening a post marks it read. Nothing is auto-selected when a list opens. In the Unread
  view, read posts leave the list, but posts she opened there stay (`openedHere`) until she
  goes to another list or feed, so an accidental click doesn't make one vanish. Marking one
  read with its check button removes it right away, with Undo. Mark all as read clears the
  opened ones too, and stays clickable while any are still listed.
- Every way to do one action shares one function, so they can't drift apart: Mark as read
  (column button, sidebar menus, feed menus) uses `postsForView(v)`, `canMarkRead(v)` and
  `markListRead(v)`; read, bookmark and open use `toggleRead`, `toggleBookmark` and `openLink`.
- Under 800px wide it shows one column at a time; each step deeper is a history entry so the
  phone's back gesture works. Going from wide to narrow (turning the phone) adds the missing
  steps. A reload keeps the existing history steps (on the open-post
  step it goes back one if the post can't be opened again).
- Keyboard: post rows are focusable (Enter or Space opens, up/down arrows move), the menu
  key or Shift+F10 opens a row's menu, menus take arrow keys, and dialogs make the page
  behind them inert and give focus back when closed.
- Icon: a bookmark with the feed symbol on it. `Icon.svg` switches to a simpler drawing at 22px and
  smaller, for browser tabs. `Icon-Maskable.png` is a full-bleed version with the bookmark scaled to
  80%, so Android's masks don't crop it.

- Scroll bars are the browser's own, styled with `::-webkit-scrollbar` (Reader.css, and again in `FRAME_CSS` for the open
  post). Mindy needs to click and drag them, so never hide them or draw them with a script. They only apply with a mouse;
  the phone keeps its own.
- The labels on the top buttons shorten by their column's own width (container queries), not the window's,
  because the columns can be dragged. `test_desktop_every_width` checks 320 to 1940.

## Style

- Redesigned 2026-12-26, drawing on pagebound.co: Vollkorn
  800/900 for headings, buttons and counts, Hanken Grotesk for everything else (both also in MinKitchen).
- "Sunrise", the direction Mindy picked out of three (2026-12-26): the page is a soft wash of lavender,
  pink, peach and blue (`--wash`) behind white panels. All one lavender was too much of one color for her.
  On the phone the top edge is plain lavender to run into the status bar (`theme-color`).
- Each main button has its own color through `--b`: aqua Mark read and Add feed, lavender read/unread,
  yellow Bookmark, lime Open. Ink marks the selected list, pale yellow the open post's row, and the list's title has a pink underline.
- No clashing colors (Mindy's rule).
- `feedColor` gives each feed one of 8 pastels by its place in `Feeds.json`. They're about as light and
  strong as the lavender (OKLCH lightness 0.865, chroma 0.088; yellow and green a little lighter) and only fill small spots: the feed's badge and label.
  Feed-colored pages and post headers were tried and clashed. Don't bring them back.
- A post's feed name is a colored tag while unread and plain gray once read.
- Ink outlines and hard shadows (`2px 3px 0`) are only for things you press and menus. Panels and feed badges get the outline alone. Text on a color is always ink, never gray.
- No other gradients, and no soft shadows, all-caps labels, colored side stripes, or icons above empty messages.
- Vollkorn sits high in its line, so buttons and counts use `text-box: trim-both` to center it.
- UI text: full, friendly sentences. No dashes as sentence punctuation.
- File names use proper capitalization and spaces where possible.
- Don't over-explain in the UI or README: she knows her own app. The README only covers
  what she needs to know to use and maintain it.

## Testing

`Tests/Run Tests.py` builds a test copy of the site, runs Fetch Feeds.py on fake feeds
(including harmful ones), starts `Tests/Test Server.py` (the site plus a fake GitHub API,
reached through `localStorage['reader-dev'] = {owner, repo, api}`) and drives Chrome with
Playwright at desktop size and 412px phone width. Needs feedparser, nh3, requests and
playwright. Add a check for every fix, run it after every change, and look at the
screenshots in `Tests/Screenshots` after any layout change.
