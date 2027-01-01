# Decisions

The main design choices, with their reasons and costs. The reasons come from the changelog, code comments and commit history. Where the history gives no reason, the entry says so. To add a decision, use the next number and keep the same headings. If one is replaced, mark it as superseded and link to the new one.

| #                                                                 | Decision                                                    | Origin   |
|-------------------------------------------------------------------|-------------------------------------------------------------|----------|
| [1](#1-run-the-ai-locally-by-default)                             | Run the AI locally by default                               | Upstream |
| [2](#2-use-exiftool-for-all-metadata)                             | Use ExifTool for all metadata                               | Upstream |
| [3](#3-keep-the-app-in-one-main-file)                             | Keep the app in one main file                               | Upstream |
| [4](#4-resolve-date-and-place-for-each-photo)                     | Resolve date and place for each photo                       | Upstream |
| [5](#5-constrain-the-models-output-and-still-parse-it-tolerantly) | Constrain the model's output, and still parse it tolerantly | Upstream |
| [6](#6-trust-existing-keywords-only-when-there-are-few)           | Trust existing keywords only when there are few             | Upstream |
| [7](#7-never-write-social-posts-into-photos)                      | Never write social posts into photos                        | Upstream |
| [8](#8-recommend-models-with-memory-to-spare)                     | Recommend models with memory to spare                       | Upstream |
| [9](#9-keep-prompt-fragments-in-text-files)                       | Keep prompt fragments in text files                         | Fork     |
| [10](#10-support-the-openai-api)                                  | Support the OpenAI API                                      | Fork     |
| [11](#11-keep-themes-in-stylesheet-files)                         | Keep themes in stylesheet files                             | Fork     |
| [12](#12-leave-fields-alone-if-they-werent-generated)             | Leave fields alone if they weren't generated                | Fork     |
| [13](#13-add-a-fourth-number-to-the-upstream-version)             | Add a fourth number to the upstream version                 | Fork     |
| [14](#14-translate-keywords-in-code-from-lightrooms-export)       | Translate keywords in code, from Lightroom's export         | Fork     |
| [15](#15-keep-the-api-key-in-the-system-keyring)                  | Keep the API key in the system keyring                      | Fork     |
| [16](#16-keep-the-record-of-processed-photos)                     | Keep the record of processed photos                         | Fork     |

## 1. Run the AI locally by default

**Decision.** Use a model on the user's own computer or network, through Ollama or LM Studio.

**Why.** Photos stay private, and there is no subscription.

**Cost.** Users must install a backend, and speed depends on their hardware. See also decision 10.

## 2. Use ExifTool for all metadata

**Decision.** Read and write metadata only through ExifTool. Write IPTC and XMP together, and use sidecars for RAW files when that option is on.

**Why.** Cataloguing programs read different fields. darktable, for example, takes keywords only from `lr:HierarchicalSubject`. Upstream's CONTRIBUTING calls this approach deliberate and asks for discussion before changing it.

**Cost.** macOS and Linux users install ExifTool separately. Its warnings must be read along with its output: an unread warning channel once filled up and stalled large batches (fixed in 1.8.2).

## 3. Keep the app in one main file

**Decision.** Almost all the code is in `photoscribe.py`. The fork adds one module, `collapsible_groupbox.py`.

**Why.** The history gives no reason. For the fork, keeping upstream's layout makes merges possible to follow.

**Cost.** The file has thousands of lines, and merges conflict often. Splitting it would be best done upstream first.

## 4. Resolve date and place for each photo

**Decision.** Look up the date and place while generating each photo. Don't copy the first photo's values into the batch fields.

**Why.** A folder can cover a whole day or several places. The old approach labelled every photo with the first one's date or location.

**Cost.** More metadata reads per photo. The fork's "Overwrite existing location with GPS data" option follows the same rule since 1.8.5.1.

## 5. Constrain the model's output, and still parse it tolerantly

**Decision.** Send a JSON schema with each request, turn off model reasoning, and still repair or retry bad answers.

**Why.** Small models tend to answer in prose, and reasoning models can use up the token limit before writing any JSON. Not every server supports these settings.

**Cost.** The request code needs fallbacks for servers that reject a setting.

## 6. Trust existing keywords only when there are few

**Decision.** Tell the model to use existing keywords if there are 8 or fewer. With more, pass at most 12 as unreliable hints.

**Why.** A few keywords were probably chosen by a person or a specialist tool, such as a bird identifier. Dozens usually come from an auto-tagger and are often wrong.

**Cost.** The count is only a guide, so a carefully keyworded photo with many tags is treated as auto-tagged.

## 7. Never write social posts into photos

**Decision.** Show posts in Results and include them in CSV, but never write them to the file.

**Why.** Those platforms remove embedded metadata on upload, and hashtags would clutter the catalogue.

**Cost.** Users copy posts by hand.

## 8. Recommend models with memory to spare

**Decision.** Choose a recommendation from total memory with generous headroom, not the largest model that loads.

**Why.** On a 32GB M2 Max, models that didn't fit ran at 3 to 6 tokens a second, against 33 for Gemma 4 12B.

**Cost.** Some users are offered a smaller model than their computer could run with everything else closed. The list needs updating as models change.

## 9. Keep prompt fragments in text files

**Decision.** Load shared parts of the prompt from `prompt_skills/*.txt`.

**Why.** The wording can be changed without touching the code.

**Cost.** The files must be included in every package. If one is missing, its instruction is left out. Some texts are still in the code, as [Architecture](architecture.md#what-goes-into-the-prompt) explains.

## 10. Support the OpenAI API

**Decision.** Offer the OpenAI API as a third backend, with a key from Settings or `OPENAI_API_KEY`.

**Why.** The history gives no reason. It lets people without suitable hardware use the app.

**Cost.** Photos leave the computer, which goes against decision 1 and upstream's contribution rules, so this is unlikely to be accepted upstream. See decision 15 for how the key is stored.

## 11. Keep themes in stylesheet files

**Decision.** Replace upstream's stylesheet in the code with `style.qss` and `style_light.qss`.

**Why.** It allows a light theme as well as a dark one.

**Cost.** Upstream style changes must be copied into both files by hand. Colours set in the code don't change with the theme, so text gets its colour through `set_tone()`. The exceptions are the status text in the photo list and the copy icons.

## 12. Leave fields alone if they weren't generated

**Decision.** Record which fields were switched off, and don't write them while they are empty.

**Why.** Otherwise, generating only a title would erase the photo's caption and keywords.

**Cost.** To clear a field on purpose, it has to be selected for generation first.

## 13. Add a fourth number to the upstream version

**Decision.** Version the fork as the upstream version plus a number, such as 1.8.5.1.

**Why.** It shows which upstream release is included and avoids using the same version for different code.

**Cost.** The version must be updated in both `photoscribe.py` and `CHANGELOG.md`.

## 14. Translate keywords in code, from Lightroom's export

**Decision.** Let the model suggest keywords freely, then match them to the user's exported Lightroom list. Never guess between several matches, except that a keyword in the hierarchy wins over a loose top-level one: loose ones are usually unsorted duplicates, and treating them as rivals blocked many common words.

**Why.** Large lists don't fit in a prompt, and small models follow them poorly. Matching in code is predictable and easy to test. The exported file avoids touching the Lightroom catalogue.

**Cost.** The list must be exported again when it changes. Words with a similar meaning aren't matched unless they are synonyms in the list.

**Later addition.** Unmatched words can be filed from a review window (1.8.5.14). It changes the exported file and makes an import file, and still leaves the Lightroom catalogue alone.

**Later addition.** The connected model can suggest groups for new words (1.8.5.15). A second model inside the app, such as an embedding model, was left out: it would make the download larger and compete for graphics memory. Suggestions stay suggestions, because related words such as "heron" and "egret" aren't the same thing.

## 15. Keep the API key in the system keyring

**Decision.** Store the key with the `keyring` package. If that fails, use the key until the app closes and don't save it.

**Why.** The settings file is plain text, so any backup or program that read it would have the key.

**Cost.** One more dependency, which needs its backends and metadata included in packaged builds. Some Linux systems have no keyring, and a locked one may ask for a password. The app only opens the keyring if a key was saved.

## 16. Keep the record of processed photos

**Decision.** Keep a progress file in each photo folder, also after the metadata is written and after Clear All. Upstream deleted it in both cases.

**Why.** Users add the same folder again as it grows, and expect only the new photos to be processed. With auto-write on, the record was deleted at the end of every run. A file beside the photos stays with its folder and needs no database.

**Cost.** A small hidden file stays in each folder. Photos that are moved or renamed count as new, and a folder that can't be written to isn't remembered. Starting over means regenerating the photos or deleting the file.
