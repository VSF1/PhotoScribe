# Development

## Set up

You need Python 3.10 or later. Install ExifTool too, or the tests that write files are skipped.

```bash
git clone https://github.com/VSF1/PhotoScribe.git
cd PhotoScribe
python3 -m venv venv
source venv/bin/activate
pip install -r requirements.txt -r requirements-dev.txt pytest-qt
python photoscribe.py
```

`pytest-qt` is needed by `tests/test_ui.py` and isn't in `requirements-dev.txt`.

## Test

```bash
pytest                              # everything
pytest tests/test_gps.py            # one file
QT_QPA_PLATFORM=offscreen pytest    # without a display
```

The fixtures in `tests/conftest.py` keep every test away from your real settings and keyring.

The tests use simulated model answers. Before a release, also generate and write a few copies of real photos with a real backend.

On GitHub, the **Run Tests** workflow covers Linux, macOS and Windows, but only when started by hand.

## Common changes

| To change               | Do this                                                                                                                               |
|-------------------------|---------------------------------------------------------------------------------------------------------------------------------------|
| A generation option     | Add the widget in `_init_ui`, load and save it, add it to `_worker_settings()` and to `OllamaWorker.__init__`                         |
| Shared prompt text      | Edit the file in `prompt_skills/`, after checking it is [in use](architecture.md#what-goes-into-the-prompt)                           |
| How metadata is written | Change `_embedded_args()` for photos and `_write_sidecar()` for sidecars, and test both                                               |
| Keyword matching        | Change `keyword_tree.py` and test it with `tests/test_keyword_tree.py`                                                                |
| Colours                 | Edit both `.qss` files. In code, use `set_tone()` for text instead of a colour. A test checks that labels are readable in both themes |
| A file the app loads    | Add it to `datas` in all three `.spec` files                                                                                          |

Use `ComboBox` rather than `QComboBox` for menus so the arrow is drawn. A test checks this.

## Build

| Platform | Command                                       | Result                                                  |
|----------|-----------------------------------------------|---------------------------------------------------------|
| Linux    | `./build_linux.sh [deb\|rpm\|tar]`            | A package in `dist/`. `deb` and `rpm` need `fpm`        |
| macOS    | `./build_app.sh`                              | `dist/PhotoScribe.dmg`. Signing needs Apple credentials |
| Windows  | See the [README](../README.md#for-developers) | `PhotoScribe-Setup.exe`                                 |

## Release

1. Update `APP_VERSION` in `photoscribe.py`.
2. Add a matching section at the top of `CHANGELOG.md`. The Linux build takes its version from there.
3. Run the tests.
4. Push a `v*` tag. GitHub Actions builds all three platforms.

The **Daily Tag** workflow is scheduled for midnight UTC and is meant to create a `daily-*` tag when there are new commits. Those tags start the same builds.

## Merge from upstream

```bash
git remote add upstream https://github.com/repomonkey/PhotoScribe.git   # once
git fetch upstream --tags
git log --oneline main..upstream/main
git switch main
git merge --no-commit upstream/main
```

Conflicts are normal in `photoscribe.py` and `CHANGELOG.md`. Git can also merge code cleanly that no longer works, so check these:

- **Stylesheet.** Upstream keeps it in `photoscribe.py`. Drop that block and copy its changes into both `.qss` files.
- **Test settings.** Upstream isolates them in `tests/test_metadata.py`. Here that is in `tests/conftest.py`.
- **Prompt text.** Upstream keeps it in `_build_prompt()`. Move changes into the matching `prompt_skills/` file.
- **Worker options.** `OllamaWorker.__init__` must accept everything `_worker_settings()` sends.
- **Date and place.** Don't bring back filling the batch fields from the first photo ([decision 4](decisions.md#4-resolve-date-and-place-for-each-photo)).
- **Settings layout.** Two options can end up in the same grid cell and overlap.
- **Version.** Set it to the upstream version plus `.1`, in both places.

Then run the tests with ExifTool installed, open the app in both themes, and commit.
