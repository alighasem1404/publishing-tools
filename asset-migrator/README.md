# Asset Migrator

A local app that moves externally hosted images (Midjourney links to begin with) into a folder of your own Git repository, then updates the links in your Markdown, JSON and HTML files. It runs on your computer only while it is open. It uses no AI, paid service or server.

## Start it

**Windows:** [download Asset Migrator](https://alighasem1404.github.io/publishing-tools/asset-migrator/) and double-click it. It opens in its own window and stops when you close it. Nothing else has to be installed except Git, and the app offers to install that if it is missing.

Windows may show "Windows protected your PC" the first time, because the program is not signed. Choose **More info**, then **Run anyway**.

**From this folder instead:** double-click `start.bat` (needs Python 3.11 or newer), or run `python launcher.py` on macOS and Linux after `pip install -r requirements.lock -e .`.

## Sign in once

Press **Sign in**. GitHub opens its own sign-in window; the app never sees your password. The account must be allowed to add files to `fabfictionrpg/paging`.

That repository is built into the app, in `asset_migrator/preset.py`. New images go into the project's folder on the `main` branch. The app only adds files. It never replaces, renames or deletes anything there.

Every new link looks like `https://github.com/fabfictionrpg/paging/blob/main/<project>/<file>?raw=true`.

## Use it

1. **Your book.** Drop the Markdown, JSON or HTML file.
2. **Project.** Choose the project folder, or **+ New project** at the top of the list to make one.
3. **Your images.** Drop the images or a ZIP, or paste a folder. Skip this if you have not saved them yet, or if they are already in your GitHub folder.
4. **Image names.** Choose one:
   - **Alt text.** "Castle at night" becomes `Castle at night.png`. Images without alt text are numbered.
   - **List of links and names.** Paste links in one box and names in the other. Line 1 goes with line 1, and so on.
5. **Check my book.** If a link in the book is not in your list, a pop-up shows it with the names that are left. Open the image in your browser and pick its name. A link you leave without a name stays unchanged.
6. **Check the images.** Markdown and JSON books are shown as pages, the way The Homebrewery shows them, with the new images in place. **Next image** goes through them one by one. **Open original** shows the old image for comparison. **Wrong image** lets you replace it. An image that is not on a page, or is in an HTML file, is shown on its own with the words around it.
7. **Confirm and upload.** Nothing reaches GitHub until you tick the box and press the upload button. Then download the new copy of your book. Your original file is never changed.

**Images you have not saved yet.** Press **Open the first image**. The app opens it in your browser. Press Ctrl+S, then Enter. The app picks up the file from your Downloads folder, names it, and opens the next one by itself. You never type a filename. Files you saved stay known if you close the app.

Midjourney's site refuses downloads made by the app itself, which is why your browser does the saving.

**Images you already have.** The app finds the file for each link in this order:

1. Name list only: a file you added with the same name as in the list.
2. The full Midjourney ID and variation in the filename, such as `..._<job id>_0_1.png`.
3. Alt text: a file you added with the same name as the alt text.
4. An image of that name already in your GitHub folder.

Capital letters, spaces and dashes make no difference: `castle-gate.png` fits "Castle Gate". Anything less certain is left for you to choose. The app never guesses and never works around blocked downloads.

A link is only replaced after GitHub serves the identical image at the new address.

## Practice first

```powershell
.\.venv\Scripts\python scripts\make_demo.py
$env:ASSET_MIGRATOR_CONFIG = "$PWD\demo\config.yaml"
.\.venv\Scripts\python launcher.py
```

This makes a `demo` folder with its own repository and a stand-in for GitHub. Drop a file from `demo\my-site\content` and paste the path of `demo\midjourney-export` as the image folder. Use a new PowerShell window for your real work.

## More naming styles

The app shows two styles. The command line has all of them.

| Style | Key | Example |
|---|---|---|
| Original filename | `original` | `mountain-banner.png` |
| Midjourney ID + variation | `midjourney_id` | `<job id>-0_1.png` |
| Source document + number | `document_sequence` | `home-001.png` |
| Alt text | `alt_text` | `sunset-over-mountains.png` |
| Custom prefix + number | `prefix_sequence` | `hero-001.png` |
| Content hash | `content_hash` | `b794f625a42c.png` |
| UUID | `uuid` | `550e8400-....png` |
| Template | `template` | `{document}-{alt}-{index}-{hash8}.{ext}` |
| Manual | `manual` | You type each name |
| Name list | `name_list` | Add `--name-list links.txt names.txt` |

- Template placeholders: `{original} {document} {alt} {job_id} {variant} {index} {hash8} {date} {ext}`. A placeholder with no value is left out, and the preview says so.
- The extension always comes from the real image format.
- Identical images are stored once. Different images never share a name; a clash gets part of the content hash, the next free number, or a question to you.
- Accented letters become plain ones (é to e) by default. Text in scripts with no plain form uses your fallback style, or choose "Keep all scripts".
- Migrated files keep their names even if you change the style later.

## Command line

```powershell
.\.venv\Scripts\asset-migrator scan home.md
.\.venv\Scripts\asset-migrator check
.\.venv\Scripts\asset-migrator migrate home.md --images C:\exports --dry-run
.\.venv\Scripts\asset-migrator migrate home.md --images C:\exports --naming document_sequence --yes
.\.venv\Scripts\asset-migrator retry --run-id RUN_ID
```

Add `--json` for machine-readable output and `--config PATH` for another settings file. Exit codes: 0 done, 1 error, 2 finished with unresolved items, 130 stopped.

`--yes` approves the plan. It cannot turn on pushing or downloads, pick a naming style, or skip a check.

## Undo and recovery

- **Images added to `main` by the app:** delete the file on GitHub, or use `git revert` on the commit listed in the report.
- **With a separate migration branch, before merging:** delete the migration branch. Your base branch was never touched.
- **After merging:** use `git revert` on the commits listed in the report.
- **Interrupted or failed run:** open History and press Continue. Finished steps are found and not repeated.
- **Local state** is in `%LOCALAPPDATA%\Asset Migrator\workspace` for the Windows app, or `workspace` here when started from this folder: `output` (results), `cache` (images), `manifest.sqlite3` (what was migrated) and `runs` (copies of your input). Keep it, because it lets later runs reuse earlier images. If you gave a GitHub address instead of a folder, unpushed commits also live there. The manifest stores full source links, so do not share it. Reports hide signatures and tokens.

## Troubleshooting

| Message | What to do |
|---|---|
| Access refused by the server | Export the image from Midjourney and add it as a file |
| The push failed | Run `git push` once in your clone to sign in, then press Continue |
| The public link is not serving the image yet | Merge or publish the branch, then press Continue |
| The public link serves a different image file | If your host recompresses images, allow that in Settings |
| The branch is open in a working folder | Switch your clone to another branch |
| The repository changed after the preview | Check the book again |
| A repository rule changed the contents | Mark images as `binary` in `.gitattributes` |
| ... differs from the file you supplied | Use the repository's current version of the file, or copy the output in by hand |

## Limits

- With other settings files, commits go to a dedicated branch only. The app gives you a pull request link for GitHub but does not open or merge one.
- Content in a second repository is exported, not committed.
- SVG, AVIF and MDX are not supported.
- Not built yet: AI naming, watched folder, other storage, image optimization.

## Development

```powershell
.\.venv\Scripts\python -m pip install -r requirements.lock -e ".[dev]"
.\.venv\Scripts\python -m pytest
```

Build the Windows app with `pip install -e ".[build]"` and `python scripts/build_app.py`. The result is `dist/Asset Migrator.exe`.

Tests use temporary repositories and a simulated network. `app.py` and `asset_migrator/cli.py` are front ends; `asset_migrator/pipeline.py` is the engine.

## The page preview

`asset_migrator/preview` holds The Homebrewery's own page renderer and themes (MIT License, Copyright (c) 2016 Scott Tolksdorf), so it works without its website. Font and icon licences sit beside it. To update it, see the first lines of `preview-src/build.mjs`.
