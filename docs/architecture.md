# Architecture

PhotoScribe is a single-process desktop app written in Python with PySide6 (Qt). It has no server or database. It relies on two outside programs: an AI backend reached over HTTP, and ExifTool run as a child process.

```mermaid
flowchart LR
    UI[PhotoScribe window]
    Loader[FileLoaderWorker]
    Gen[OllamaWorker]
    Write[MetadataWriteWorker]
    AI[(Ollama, LM Studio<br/>or OpenAI API)]
    Exif[[ExifTool]]
    Files[(Photos and<br/>XMP sidecars)]
    OSM[(OpenStreetMap)]

    UI --> Loader
    UI --> Gen
    UI --> Write
    Gen -->|image and prompt| AI
    Gen -->|read tags| Exif
    Gen -.->|optional place lookup| OSM
    UI -.->|optional place lookup| OSM
    Write --> Exif
    Exif --> Files
```

## Source layout

| Path                                               | Contents                                                                |
|----------------------------------------------------|-------------------------------------------------------------------------|
| `photoscribe.py`                                   | Almost all of the app: helpers, workers, ExifTool access and the window |
| `collapsible_groupbox.py`                          | The collapsible card used in Settings                                   |
| `keyword_tree.py`                                  | Reads a Lightroom keyword list and matches words to it. Has no Qt code  |
| `keyword_review.py`                                | Windows for filing new words, saved choices and editing several photos  |
| `keyword_ai.py`                                    | Asks the connected model which group new words belong under             |
| `write_preview.py`                                 | Window that compares the files with what will be written                |
| `secret_store.py`                                  | Saves the API key in the system keyring                                 |
| `samples/`                                         | A sample keyword list and Lightroom sidecar, also used by the tests     |
| `prompt_skills/*.txt`                              | Prompt fragments loaded at start-up                                     |
| `style.qss`, `style_light.qss`                     | Dark and light themes                                                   |
| `tests/`                                           | Metadata, GPS and UI tests                                              |
| `PhotoScribe*.spec`, `build_*.sh`, `installer.iss` | Packaging                                                               |

## Components

All of these are in `photoscribe.py`.

| Component                     | Responsibility                                                                   |
|-------------------------------|----------------------------------------------------------------------------------|
| `PhotoScribe`                 | The main window. Owns the photo list, settings, presets, results and all workers |
| `PhotoItem`, `PhotoMetadata`  | A loaded photo with its status, and the metadata generated for it                |
| `FileLoaderWorker`            | Builds the photo list in the background                                          |
| `OllamaWorker`                | Runs generation for every backend, despite its name                              |
| `MetadataWriter`              | Finds ExifTool, reads existing tags and builds write arguments                   |
| `MetadataWriteWorker`         | Writes a batch and reports on each file                                          |
| Folder, GPS and GPX functions | Parse folder names, look up places and match capture times to a track            |

## Threads

The window runs on Qt's main thread. Each long task runs in a `QThread` and reports back through signals, so workers never touch widgets. Short network lookups (models and place names) use a plain Python thread in the same way. `OllamaWorker` prepares the next photo (`_prepare()`: image, metadata, place lookup and prompt) on a helper thread while the model works on the current one. Its metadata reads share one ExifTool start through `read_together()`. With *Parallel photos* above 1, it generates that many photos at once on a thread pool, each through `_generate_one()`. What belongs to a single call (its token budget and speed) is kept per thread, and shared counters are changed under a lock. Results can then arrive in any order, so the window finds each photo by its index.

Writing has its own thread, `MetadataWriteWorker`. It can run while photos are generated, but only one runs at a time.

On close, the window asks for confirmation if a write is running, saves settings and results, cancels the workers and waits up to four seconds for each. If one still won't stop, the process exits at once, because Qt aborts when a running thread is destroyed.

## Generating metadata

1. The window collects its options in `_worker_settings()`. Generate and Write posts both use it.
2. The worker takes every photo that isn't done, or only those in `force_paths` when the user picked one. If the user chose to skip photos that already have metadata, it reads them in bulk and leaves them out.
3. The image is converted to JPEG and reduced to 512, 1024 or 2048 pixels on its longest side. `load_photo_image()` reads it, turned upright by its rotation tag. RAW files use the smallest embedded preview that is at least about that size, or else the largest one. They are only developed when no preview reaches 512 pixels. LibRaw gives only the largest preview, so smaller ones are looked for in the first 4 MB of the file. Results shows the same picture.
4. `_build_prompt()` assembles the text for that photo.
5. The worker calls `/api/chat` for Ollama, or `/v1/chat/completions` for the other backends, with a JSON schema for the answer. If the server rejects an optional setting, the request is retried without it.
6. `_parse_response()` reads the JSON and repairs common mistakes. An unusable answer is retried once with twice the token limit.
7. Keywords are cleaned and matched to the vocabulary, face-tag names are added, and the words are translated to the Lightroom keyword list if there is one. The result goes to the window, which records it in the folder's progress file.
8. With auto-write on, each finished photo joins `_write_queue`, and `_continue_auto_write()` writes what is waiting whenever no other write is running. When the run ends, photos edited since they were written, and photos that failed, are written once more. Then one summary is shown. Only photos from this run (`_run_photos`) are written. With auto-write off, nothing is written until the user asks.

### What goes into the prompt

In order, each part only when it applies:

1. the user's prompt, and which fields to return
2. the batch context
3. this photo's place and date, with the rule that they are facts
4. the output style (stock or Flickr)
5. people named on the photo
6. existing keywords, trusted if there are 8 or fewer and offered as hints otherwise
7. face-tag names not already given
8. the keyword vocabulary
9. instructions for social posts
10. the rule against inventing names, and the output format

Fragments used from `prompt_skills/`:

| File                                       | Placeholder                                  |
|--------------------------------------------|----------------------------------------------|
| `context.txt`                              | `{context}`                                  |
| `location_ground_truth.txt`                | none                                         |
| `location.txt`                             | `{location}`                                 |
| `people_named.txt`                         | `{persons}`                                  |
| `people_generic.txt`                       | none                                         |
| `existing_keywords.txt` (8 or fewer)       | `{existing_keywords}`                        |
| `existing_keywords_many.txt` (more than 8) | `{existing_keywords}`                        |
| `face_tags.txt`                            | `{names}`                                    |
| `keyword_vocabulary.txt`                   | `{vocabulary}`                               |
| `anti_confabulation.txt`                   | none                                         |
| `output_format.txt`                        | `{format}`, filled with the fields requested |

Changes take effect the next time the app starts. The texts for the photo's date, output styles and social posts are still in `photoscribe.py`.

## Writing metadata

Photos with embedded metadata share one ExifTool process in `-stay_open` mode. RAW sidecars are written one at a time. All embedded writes get their arguments from `MetadataWriter._embedded_args()`.

Always start ExifTool through `_run()`, or `_popen()` for `-stay_open`. `_run()` sends its arguments on stdin as UTF-8 and reads UTF-8 back. On Windows, accents in command-line arguments arrive damaged, and Python would decode the output in the system's code page.

| Field             | In the photo                                                        | In a sidecar                                    |
|-------------------|---------------------------------------------------------------------|-------------------------------------------------|
| Title             | `IPTC:ObjectName`, `XMP:Title`                                      | `XMP-dc:Title`                                  |
| Caption           | `IPTC:Caption-Abstract`, `XMP:Description`, `EXIF:ImageDescription` | `XMP-dc:Description`                            |
| Keywords          | `IPTC:Keywords`, `XMP:Subject`, `XMP-lr:HierarchicalSubject`        | `XMP-dc:Subject`, `XMP-lr:HierarchicalSubject`  |
| Keyword hierarchy | `XMP-lr:HierarchicalSubject` holds the full path                    | The same                                        |
| Position          | `GPSLatitude`, `GPSLongitude` and their references                  | `XMP-exif:GPSLatitude`, `XMP-exif:GPSLongitude` |

`PhotoMetadata` also carries state that protects existing data:

- `title_base`, `title_written` and the caption equivalents record the original and last-written text, so "Add to existing" doesn't add to its own output.
- `skipped_fields` lists fields that weren't generated. While they are empty, a write leaves them alone.

### Checking before writing

`WritePreviewWorker` reads the files with `read_many()` and works out the result with `MetadataWriter.preview()`, which must follow the same rules as `_embedded_args()` and `_write_sidecar()`. `tests/test_keyword_tools.py` writes real files in each mode and compares them with the preview.

### Lightroom edits

Lightroom stores its edits (`crs:`), history and ratings in the same XMP. Only the fields in the table are written, and ExifTool keeps the rest, including settings it doesn't know. `tests/test_lightroom_edits.py` checks this against `samples/lightroom_sidecar_sample.xmp`.

PhotoScribe can't see edits that are only in Lightroom's catalogue. `sidecar_lacks_edits()` finds written sidecars without any, and the window warns about them. It can't tell when a sidecar's edits are older than the catalogue's.

### Lightroom keyword list

`KeywordTree` reads Lightroom's export, where tabs show the hierarchy, `{braces}` mark synonyms and `[brackets]` mark keywords left out of exports. PhotoScribe treats bracketed keywords as headings: they appear in paths but are never matched. The CSV form adds four Y/N columns before the same indented keyword, and is converted to the text form before parsing.

`match()` tries a full path, then an exact name or synonym, then plural and spelling variants. If one step finds several keywords, the word is ambiguous and stays unmatched. Keywords loose at the top level, with nothing above or below them, are ignored when the same word is also in the hierarchy.

Keywords are translated twice:

1. **When generating**, so Results shows the user's own keywords. A repeated name is shown as its full path.
2. **When writing**, so typed, imported and earlier keywords are covered too. This fills `PhotoMetadata.keyword_pairs` with the plain name and path of each keyword.

Words that match nothing can be filed with `NewKeywordsDialog` in `keyword_review.py`. In strict mode they are dropped from the keywords, so they are kept in `PhotoMetadata.new_words` and the progress file. `save_additions()` inserts lines into the user's list without touching the others, and collects the additions, with the keywords above them, in a second file for Lightroom to import. Ambiguous words are offered with their candidates instead. The choice is kept in the settings, not in the list, so it survives a new export. `KeywordTree.set_choices()` applies it in `match()`, and a choice whose keyword no longer exists has no effect.

`GroupSuggester` in `keyword_ai.py` sends the words and numbered groups to the connected model, without a photo. A large list doesn't fit in one question, so it first offers the upper levels and then the groups below each one chosen. Answers that don't fit are dropped, and the user confirms every word.

Before each run, the window reloads the file if it has changed. In strict mode, it stops if the list can't be read.

## Stored data

| Data                               | Where                                                                                 |
|------------------------------------|---------------------------------------------------------------------------------------|
| API key                            | The system keyring, through `secret_store.py`. Settings only record that there is one |
| Settings, presets, vocabulary      | Qt `QSettings("PhotoScribe", "PhotoScribe")`, in the system's usual settings store    |
| Lightroom keyword list             | The exported file, where the user saved it, with `.bak` and import files beside it. Settings hold only its path               |
| Processed photos and their results | `.photoscribe_progress.json` in each photo's folder. See below                        |
| Final metadata                     | The photo or its `.xmp` sidecar                                                       |

### Progress files

`_save_progress()` runs as each photo finishes, and again after writing, on Clear All and on closing. It merges with the existing file, so photos that aren't loaded stay on record, and replaces the file in one step. Nothing is created in a folder without processed photos.

`_load_progress()` matches photos by full path, ignoring slash direction and, on Windows, case. A photo that is moved or renamed is treated as new. Up to 1.8.5.7 one file in the first photo's folder covered all subfolders. Those are still read when that folder is loaded.

### Server address

`ollama_url` is saved when a server answers and when the app closes. If a local server stands in for the user's own, `_own_url` holds the user's address and is saved instead. Typing an address or changing the backend clears it.

## Network use

| Destination                            | Sent                                                              | When                                      |
|----------------------------------------|-------------------------------------------------------------------|-------------------------------------------|
| The configured AI backend              | The reduced photo and the prompt                                  | Every generation                          |
| `localhost:1234` and `localhost:11434` | A request for the model list, including the API key if one is set | When the configured server doesn't answer |
| `nominatim.openstreetmap.org`          | Coordinates or a place name                                       | Only after the user agrees                |
