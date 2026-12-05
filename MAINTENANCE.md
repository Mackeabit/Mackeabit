# Profile maintenance — Activity

The README displays a blue activity grid and a lavender snake under **Activity**. The snake is lavender (`#c4b5fd`) in dark mode and deeper violet (`#8b5cf6`) in light mode, with a subtle head glow and a progressively translucent tail. It consumes activity cells and loops. No summary statistics, dates, month names, legend, per-tool colors or extra visible title are drawn into the image. Each cell is the day's actual Codex tokens plus Claude Code tokens from every machine that publishes them.

Two small badges above the grid show each tool's lifetime tokens: `generated/tokens-codex-{dark,light}.svg` and `generated/tokens-claudecode-{dark,light}.svg`. They are rounded pills in each tool's brand color (Codex gradient `#B1A7FF → #7A9DFF → #3941FF` from `@lobehub/icons-static-svg@1.101.0` `codex-color.svg`; Claude Code `#D97757` from simple-icons), with the glyph taken from `assets/tools/*.svg` and the number in the normal text color so it reads on both themes. They are static (no animation, no scripts) and are the only place totals are drawn; the snake image itself stays free of text.

## Current pipeline (2026-12-06)

1. A private always-on host runs `scripts/codex_activity.py --publish` at 00:37 UTC (09:37 Asia/Seoul), using its existing Codex login and GitHub connector. It publishes only `generated/codex-activity.json`; it cannot overwrite the animated SVGs.
2. One always-on hub runs `scripts/claude_hub.py --run` every few hours. It collects Claude Code usage from every machine (servers are pulled over SSH, desktops and laptops push), counts each response once in a private ledger and publishes `generated/claude-activity/*.json` as one commit. See **Claude Code hosts** below.
3. A push changing that data, the renderer/tests, or the workflow triggers **Update activity snake** in GitHub Actions. The job always checks out the newest `main`, so a run started by one host also includes data that other hosts published meanwhile. Manual workflow dispatch is also available.
4. `scripts/ai_activity.py` sums Codex and all Claude host files per UTC day into `.tmp/ai-activity.json`; the renderer and the verifier both read that one file. `scripts/render_snake.mjs --ai` maps the daily buckets into a 53-week Sunday-first calendar. Blue levels are quartiles of nonzero counts. It reuses the original pinned Platane/snk route solver and SVG renderer at `d8f6715049803e982ee5ff501b6b9b7d5deeb09b`, including the original four-part snake and cell consumption animation. Every active cell must be visited by the head before output is accepted.
4a. `scripts/render_badges.py` validates the same sources with the same rules, sums Codex and all Claude hosts separately and writes the four badge SVGs. The Codex days must add up to its published `lifetimeTokens`; a zero total stops the run. Text widths come from a built-in table of the widest Segoe UI/Arial/Helvetica advances, so the badge never clips. `tests/test_token_badges.py` covers totals, rejection, number format and static output.
5. `scripts/render_profile.py --ai-snake-only` prepares the snake and grid at the existing 160px height, adds a Gaussian head glow and fading tail, and retains the reduced-motion fallback. Reduced-motion mode stops animations and preserves the initial calendar. Light/dark files keep their existing paths.
6. `scripts/verify_ai_snake.py` verifies every cell position and initial color against the daily source, day/active-cell totals, four snake segments, lavender color, head glow, fading tail and looping CSS, reduced-motion handling, no visible text, no consumption bar, and no scripts/foreign objects. Only the two snake SVGs and the four badge SVGs are committed when changed. Push conflicts fail instead of forcing or overwriting another commit.

The app-server integration never starts model turns or copies credentials. It opens a nonpersistent MCP context and uses the already-connected GitHub account. No account identifiers, email, conversations or credentials enter the allowlisted aggregate JSON. GitHub Actions needs no Codex credentials; it uses its built-in token to publish images. No npm installation is required; the renderer uses Node 22.13+ built-in type erasure, available on the Actions runner.

Missing/invalid/empty data, a date or lifetime-total regression, or data over seven days old stops collection. Render failure leaves the last good animation in place. The service can lag behind today. Dates are preserved as returned, missing buckets inside the calendar are zero, and future cells are omitted. Summary metrics remain in the aggregate source for validation but are not displayed.

The private host runs a reviewed installed copy, not an automatically downloaded script. Deploy collector edits deliberately. Its lock, five-minute timeout and existing daily schedule are retained. Sources and rendered files update in two commits; the image refresh follows the successful Actions run.

Validation:

```sh
python3 -B -m unittest discover -s tests -v
python3 -B scripts/ai_activity.py
python3 -B scripts/render_badges.py
node scripts/render_snake.mjs --ai
python3 -B scripts/render_profile.py --ai-snake-only
python3 -B scripts/verify_ai_snake.py
```

The renderer expects the pinned upstream checkout at `.tmp/snk`. The retired GitHub contribution mode remains available without `--ai`; it is no longer scheduled. The image is derived from authentic usage, with a custom quartile color scale rather than an undocumented exact Codex color threshold.

Reference: https://learn.chatgpt.com/docs/app-server#7-token-usage-chatgpt

## Claude Code hosts

Claude Pro/Max has no account-wide token API (`/usage` and the Claude Code Analytics API do not cover it), so usage is read from each machine's own Claude Code transcripts. Two scripts: `scripts/claude_activity.py` runs on every machine that uses Claude Code and only reports; `scripts/claude_hub.py` runs on one always-on hub and decides, records, backs up and publishes.

- **What is counted:** `~/.claude/projects/**/*.jsonl` (or `CLAUDE_CONFIG_DIR`), assistant responses only. Input, output, cache-write and cache-read tokens are summed, which matches how the Codex total counts cached input. Days are UTC. The current, incomplete day is collected but never published.
- **What leaves a machine:** for each response a 16-hex hash of its message id and request id, its UTC day and its four token counts, plus the machine's host id (8 random hex characters made once by `--register`, stored in `~/.mackeabit-profile/claude-host-id`). No hostname, user, path, project, model or text.
- **Counted once (the ledger):** the same response is often recorded on two machines, because a session driven from a desktop over SSH is logged by both. The hub keeps a private SQLite ledger: response hash -> owning host, day, four counts. A response belongs to the machine that reported it first; when several report a new response in the same run, the first in the configured order gets it. Ownership never changes and entries never expire, so an outage, a late copy, a machine added or removed, or a different order cannot count a response twice. A later copy only raises each count to the larger value and moves the day to the earlier one.
- **Sources:** Linux servers are pulled over SSH; the hub's key is restricted in the server's `authorized_keys` to `restrict,from="<hub address>",command="python3 -I -B <home>/.mackeabit-profile/claude_activity.py --emit"`. Desktops and laptops push (`claude_activity.py --push <hub alias>` at logon and every few hours), because they are not always on; each client key is restricted on the hub to `restrict,command="python3 -I -B <hub home>/.mackeabit-profile/claude_hub.py --receive <host id>"`. A pushed batch waits in `spool/<host id>/` and is deleted only after the ledger commit. No machine other than the hub holds a GitHub credential, and the hub holds no login to a desktop or laptop.
- **What is published:** `generated/claude-activity/<host-id>.json` with only dates and daily totals, regenerated from the ledger for completed UTC days. All changed files of a run go into one commit (Git Data API, never forced; a branch that moved is re-read and retried).
- **Checkpoint:** the branch is the checkpoint, there is no separate journal. Before ingesting, the hub compares each host's running totals on `main` with the ledger and stops if `main` shows more than the ledger can explain (an old ledger copy, another publisher, a file of an unknown host). Running totals rather than single days, because a response may move to an earlier day.
- **Backup:** every ledger change is written, in the same SQLite transaction, as the next chunk of an append-only change log (sequence number and SHA-256 chain) and pushed to a private repository **before** anything is published; while that push fails, collecting continues and publishing waits. `--verify-backup` replays the log and compares it with the ledger row for row; `--restore` rebuilds an empty ledger from it. Last-collected times are not restored; they refill at the next collection.
- **History:** Claude Code deletes transcripts after `cleanupPeriodDays` (30 by default). The ledger keeps what it has seen, so cleanup never removes published days. A machine must report within that period after it was used; the hub warns when a pulled server has failed for 3 days or any machine has not reported for 14 days.
- **Token (hub only):** a fine-grained token with Contents read/write on this repository and the backup repository, in the file named by `token_file` (mode 600) or `GH_TOKEN`. If it expires, the public branch is still read without it, so collecting into the ledger continues; backup and publishing wait for a new token.
- **Exit status:** 0 done; 1 something will be retried next run (a source failed or is stale, backup or publish did not go through); 3 stopped for an operator (checkpoint, unknown published file, conflicting backup chunk, bootstrap check). Nothing is ever force-pushed.

Hub configuration (`~/.mackeabit-profile/hub/config.json`; the order of `sources` is the tie-break, always-on servers first):

```json
{"repo": "<owner>/<profile repo>", "branch": "main", "backup_repo": "<owner>/<private repo>",
 "author": {"name": "<name>", "email": "<noreply address>"}, "token_file": "~/.config/profile-hub/token",
 "sources": [{"alias": "server-a", "host": "<host id>", "pull": "<ssh alias>"},
             {"alias": "laptop", "host": "<host id>"}]}
```

The hub runs installed copies of both reviewed scripts (same directory) from cron under `flock`, not an automatically downloaded script:

```sh
python3 -I -B ~/.mackeabit-profile/claude_hub.py --run --dry-run   # prints what would change, touches nothing
python3 -I -B ~/.mackeabit-profile/claude_hub.py --run
python3 -I -B ~/.mackeabit-profile/claude_hub.py --status          # ledger totals and last-collected times
python3 -I -B ~/.mackeabit-profile/claude_hub.py --verify-backup   # restore drill
```

Adding a machine: install `claude_activity.py` there, run `--register` once, add the host id to `sources`, and either restrict the hub key on it (server) or give it a key restricted to `--receive <host id>` on the hub (desktop, laptop). A host id that differs from the configured one is refused. On Windows, schedule `--push` with Task Scheduler (`pythonw -I -B`, at startup and every few hours, "run as soon as possible after a missed start"); do not start it from inside an SSH session, where the Windows OpenSSH client does not forward standard input and the push waits until it is stopped.

Removing a machine: first make sure the hub collected from it after it was last used (`--status` shows the last-collected time), because responses recorded only there cannot be recovered later. Then add `"retired": true` to its entry in `sources` and keep the entry: its published file and ledger entries stay, it is no longer contacted, it can push nothing new, and it raises no failure or warning. Deleting the entry instead stops the hub, because the published file would belong to no configured host. Remove the hub key from the machine, or the machine's key from the hub. A machine reinstalled with a new host id is a new entry; retire the old one under another alias.

First run and cutover from another publisher: stop the old publisher first, then run once with `--run --bootstrap --through <last published day> --order <old order, new machines last> --expect-unchanged <machines that already have a file> --base-commit <full commit id>`. It requires every source, takes only days up to `--through`, and commits only if every existing file comes out byte-identical and the ledger equals the independently computed union of all responses; otherwise nothing is written. Try it with `--dry-run` first.

Ledger lost: `--restore` into an empty state directory, then `--run`. Exit status 3 with "Ledger is behind": the ledger is older than what is published; restore it rather than deleting published files.
## Historical GitHub snake pipeline (retired 2026-11-03)

The following records describe the former pipeline, not the current schedule or README activity source.

# Profile maintenance

The introduction, interests, headings and tool names are real Markdown in `README.md`. The supplied Mackeabit logo, six monochrome tool icons and teal contribution snake are separate images. The logo on light themes is `assets/logo.svg`, committed exactly as supplied (a black mark on a white square). Dark themes get `assets/logo-dark.svg`: the same three paths filled white, with the background square removed. If the logo is replaced, remake the dark file the same way so both keep identical paths.

- Edit wording and links directly in `README.md`. The workflow never overwrites this file.
- Java, Python, Git, Codex, Claude Code and Obsidian each have their own SVG icon and official link. Icon originals and licenses are kept in `assets/icons/` and `licenses/`.
- `scripts/render_profile.py` prepares the monochrome icon tiles, teal accent line and standalone light/dark contribution animations using Python's standard library.
- `scripts/collect_activity.py` reads public, owned, non-fork repositories directly through the GitHub REST API. It counts commits attributed to Mackeabit on each default branch, plus issues and pull requests created by Mackeabit. Dates use UTC; duplicate commit SHAs and issue IDs are counted once. Automation authored by other accounts is excluded.
- Private repositories, contributions to other owners' repositories, reviews, discussions and repository creation are outside this scope. These activity totals are real, but are not GitHub's official contribution-calendar totals. Making the profile private does not make its public repositories private.
- The collector uses only the built-in GitHub Actions token; no personal access token or browser session is stored. It never calls the profile contribution API.
- `scripts/render_snake.mjs` feeds the collected grid into the same Platane/snk solver and SVG renderer at commit `d8f6715049803e982ee5ff501b6b9b7d5deeb09b`. Actions checks out that source into ignored `.tmp/snk`. Node's built-in type eraser prepares the required modules in `.tmp/snk-runtime`; no npm installation or third-party source redistribution is needed. Node 22.13+ is required. The palette, dimensions and animation timing remain unchanged.
- Updates run daily at 00:17 UTC (09:17 Korea time), on graphics/workflow source changes, or via Actions → Update profile and contribution snake → Run workflow. GitHub may delay scheduled jobs.
- The README uses normal GitHub text colors. The snake switches between light and dark palettes and respects reduced-motion preferences when loaded.
- `generated/activity.json` records the account, range, collection scope, totals and source digest. `generated/activity-calendar.json` contains daily aggregated counts, with no repository names, commit messages, issue titles or personal credentials.
- For a local graphics-only refresh using the existing real contribution SVGs, run `python -B scripts/render_profile.py --assets-only`.

Profile README content does not control GitHub's separate Popular repositories / Pinned or contribution sections. A private profile hides these sections from visitors; the owner may still see them when signed in. Profile privacy also hides social activity and follower/organization information. The direct public-repository collector works independently of that profile setting.

API or pagination failures stop the update before publication. Empty results cannot replace an existing nonempty calendar. Generation validates the daily totals, grid size, active cells and snake coverage. The Actions workflow commits generated files only after all steps succeed.

For a local refresh, check out the pinned Platane/snk source into `.tmp/snk`, then run `python -B scripts/collect_activity.py --use-gh`, `node scripts/render_snake.mjs`, and `python -B scripts/render_profile.py`. The optional `--use-gh` uses the existing authenticated CLI without copying its token. Run the focused collection checks with `python -B -m unittest discover -s tests -v`.

The original SVG layout's custom fonts, exact spacing, background and rounded cards cannot be reproduced exactly with native GitHub Markdown: GitHub strips custom CSS. Real text can retain the same content and approximate alignment while the supplied logo, tool tiles and snake remain separate graphics. Do not replace the current README with a composite image merely to change activity collection.

GitHub can disable scheduled workflows in public repositories after 60 days without repository activity. If updates stop, check and re-enable the workflow in Actions.

The original full-profile SVGs are retained only as historical files; the README does not use them and the workflow no longer generates them. Exact upstream icon sources are recorded in `assets/sources.json`. Brand names and logos remain the property of their respective owners. The provided Mackeabit logo is unchanged.
