# Requirements

These were written down from the behaviour of version 1.8.5.15, its tests and its changelog. No earlier specification exists. IDs are for reference in issues and pull requests.

## Purpose

PhotoScribe helps photographers caption and keyword many photos. It sends each photo to an AI model, lets the photographer review the result, and writes it into the file as standard metadata that Lightroom, Capture One, darktable, digiKam and similar software can read.

## Functional requirements

### Loading photos

| ID | Requirement                                                                                                                                 |
|----|---------------------------------------------------------------------------------------------------------------------------------------------|
| F1 | Accept files and folders by drag and drop or by browsing. Folders are searched recursively.                                                 |
| F2 | Support JPEG, TIFF, PNG, WebP, HEIC/HEIF and the RAW formats in `RAW_EXTENSIONS`.                                                           |
| F3 | Offer to fill Location and Date/Time from dated folder names, without replacing anything the user typed.                                    |
| F4 | Remember which photos were processed, with their results, also after writing or clearing the list. Restore them when they are loaded again. |

### Generating metadata

| ID   | Requirement                                                                                                                                                                                                        |
|------|--------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------|
| F5   | Generate a title, a caption and keywords for each photo. The user can switch each one off.                                                                                                                         |
| F6   | Work with Ollama, with LM Studio and other OpenAI-compatible servers, and with the OpenAI API.                                                                                                                     |
| F7   | Use the batch context, the photo's own date and place, existing keywords, and named people as input.                                                                                                               |
| F8   | Resolve date and place for each photo separately. A typed value wins, unless "Overwrite existing location with GPS data" is on and the photo has its own location.                                                 |
| F9   | Match keywords to the user's vocabulary, using its exact spelling.                                                                                                                                                 |
| F9a  | Translate keywords to an imported Lightroom keyword list, using names, synonyms, plurals and spelling variants. Report words that don't match or are ambiguous, and never guess between keywords in the hierarchy. |
| F9b  | Let the user add unmatched words to the keyword list as keywords or synonyms, apply them to the photos they came from, and make a file to import into Lightroom. |
| F9c  | Let the user choose once which keyword an ambiguous word means, and hide words from the review. Remember both, and let the user take them back. |
| F9d  | Suggest a group for each new word with the connected model, on request. Add nothing without the user's confirmation. |
| F10  | Style the file's metadata for a catalogue, stock agencies or Flickr.                                                                                                                                               |
| F11  | Write optional social posts and alt text. These are never stored in the photo.                                                                                                                                     |
| F12  | Optionally skip photos that already have a title, a caption and keywords.                                                                                                                                          |
| F12a | Process every photo that isn't done, or only the one the user picks. Automatic writing covers only the photos processed in that run.                                                                               |
| F12b | With automatic writing on, write each photo as soon as it is generated, while others are processed. Write it again at the end if it was edited since. With it off, write only on request.                          |
| F12c | Let the user choose how many photos are generated at once, from 1 (the default) to 8.                                                                                                                              |
| F13  | Recommend a model that fits the computer's memory, and warn when generation is very slow.                                                                                                                          |

### Reviewing and exchanging

| ID  | Requirement                                                                                               |
|-----|-----------------------------------------------------------------------------------------------------------|
| F14 | Let the user edit every generated field before it is written, starting as soon as each photo is finished. |
| F15 | Export results to CSV and import edited results.                                                          |
| F16 | Save prompt presets, and folder rules that apply a preset or keyword list.                                |

### Writing metadata

| ID   | Requirement                                                                                                                                                                              |
|------|------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------|
| F17  | Write IPTC and XMP into the photo, or into an XMP sidecar for RAW files.                                                                                                                 |
| F18  | Support both sidecar names: `photo.xmp` and `photo.cr2.xmp`. Reuse an existing sidecar rather than create a second one.                                                                  |
| F19  | For an existing title or caption, let the user replace it, keep it or add to it. Let them replace or append keywords.                                                                    |
| F19a | Write the full hierarchy of a matched keyword. In strict mode, write only keywords from the list, and keep the file's own keywords if none match.                                        |
| F19b | On request, show what a write would change in each file, mark what would be lost, and let the user leave out photos. |
| F19b | Keep everything else in the photo or sidecar, such as Lightroom's edits, history and ratings. Warn if a RAW file's sidecar has no edits, because reading it in Lightroom can reset them. |
| F20  | Leave a field in the file unchanged if it was switched off for generation and is still empty.                                                                                            |
| F21  | Add GPS from typed coordinates, a place lookup or a GPX track, but never replace a photo's own GPS.                                                                                      |
| F22  | Report success, warnings or failure for each file.                                                                                                                                       |

## Quality requirements

| ID | Requirement                                                                                                                                       |
|----|---------------------------------------------------------------------------------------------------------------------------------------------------|
| Q1 | **Privacy.** With a local backend, photos stay on the computer. Sending a place name or coordinates to OpenStreetMap requires the user's consent. |
| Q2 | **Data safety.** Backups are on by default. If existing text must be kept but can't be read, report an error and don't write.                     |
| Q3 | **Responsiveness.** Loading, generation, writing and downloads run outside the UI thread.                                                         |
| Q4 | **Robustness.** One failed photo doesn't stop the batch. Malformed model output is repaired or retried once.                                      |
| Q5 | **Text fidelity.** Accented text and line breaks survive writing.                                                                                 |
| Q6 | **Portability.** Run on macOS, Windows and Linux with Python 3.10 or later.                                                                       |
| Q7 | **Credentials.** The API key is kept in the system keyring and never written to disk by the app.                                                  |

## External dependencies

- An AI backend with a model that can read images.
- ExifTool, needed to read and write metadata. The Windows installer includes it. Without it the app can still generate and export.
- The Python packages in [requirements.txt](../requirements.txt).

## Out of scope

- Identifying people by face. Names come only from tags already on the photo.
- Cataloguing, searching or editing photos.
- Publishing to social platforms.
- A command-line mode or watched folders. CONTRIBUTING lists both as welcome additions.

## Known gaps

- The OpenAI API option sends photos to a cloud service. This conflicts with the "no data leaves your machine" promise in the README and with the CONTRIBUTING rule against cloud services, both inherited from upstream.
- If the configured server doesn't answer, the app also tries the default local ports, and changes the backend menu to match the server it finds. The user's address is kept for the next start.
