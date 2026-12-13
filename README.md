# Technical Audiobook Processor

## Mac app

Download Audiobook Studio for Apple silicon from the [project page](https://kuanbutts.com/technical-audiobook-processor/). The app bundles the local processing server and audio tools. It uses macOS 13 or later. In **File → Open Library Folder**, select an existing workspace to see your books and renders. **New book** accepts a collection, a technical paper, or a DRM-free book. Choose original text, an OpenAI summary guided by a listening brief, or both as separate library entries. Open a book and follow **Review manuscript → Generate audio → Export**. The **Processing Queue** shows progress and recent jobs.

**Import publication** accepts JATS XML, DRM-free EPUB, and PDFs with selectable text. Use JATS XML with a companion PDF to include structured figures and tables. Import errors appear on the Library overview. Use **Remove** to move a book into **Recently removed** and **Restore** to bring it back with its manuscript and audio. Open a summary and choose **Create original text edition** to recover a full-text edition from its retained sources.

The local Mac voice works without API keys. Add an OpenAI API key for drafts or a restricted Google Cloud Text-to-Speech API key for Chirp in **Settings**. Keys go into Mac Keychain. A saved Google key selects Chirp 3 HD in **Generate audio** for both chapter and whole-book renders. New workspaces start with a $10 cumulative cloud budget. Review the estimate and approve a separate run limit before rendering with Google. Source files and audio remain in the selected library folder.

To build the local app, use an Apple silicon Python 3.12 environment with `pip install '.[desktop]'`. Run `bash macos/build-media.sh /path/to/build` and then `bash macos/build-app.sh /path/to/venv/bin/python /path/to/build` on the same architecture. For a Developer ID build, set `CODESIGN_IDENTITY` and submit the result for notarization before distributing it. The preview build uses ad-hoc signing.

A local-first application that turns authorized, DRM-free technical publications into faithful, editable narration and chapter audio. It preserves source prose and separately adapts figures, tables, equations, pseudocode, notes and citations for listening.

The first vertical slice uses the open-access PLOS ONE article “Time-varying vehicle routing problem with flexible path and traffic congestion,” especially Section 3.2, “Path flexibility.” PLOS JATS XML is the preferred structured source; the PDF remains a visual reference.

## Install and launch

Requirements: Python 3.12+, FFmpeg and macOS `say` for the zero-cost voice demo.

```bash
python3.12 -m venv .venv
source .venv/bin/activate
python -m pip install -e '.[dev,pdf]'
audiobook serve
```

Open <http://127.0.0.1:8765>. The server binds to localhost by default. All artifacts and the SQLite database live in `workspace/`, which is ignored by Git.

## First paper workflow

Download the JATS XML from the PLOS article’s “XML” download and retain the PDF alongside it, then:

```bash
audiobook import workspace/sources/journal.pone.0362515.xml \
  --pdf workspace/sources/journal.pone.0362515.pdf --fetch-assets
audiobook inspect journal.pone.0362515
audiobook prepare journal.pone.0362515 --section sec008
audiobook synthesize journal.pone.0362515 --section sec008
```

Add `inspect --section sec008` to see the section's prose word count, extraction diagnostics, saved manuscript and estimate from the configured voice provider. Inspection calculates estimates locally.

`prepare` writes editable `manuscript.txt` and versioned `manuscript.json`. Preparing again preserves edits saved in the studio, including changes to the spoken prose and visual descriptions. The original source stays intact when a publication is imported again. `synthesize` retains deterministic chunk audio, creates an MP3 with FFmpeg, and exports an offline companion reference guide. The studio and section synthesis use local providers with a default external-cost ceiling of $0.

The studio queues local speech jobs and shows progress while audio is rendered. Pause takes effect after the current clip. Resume and Retry reuse finished clips, including after a studio restart. Live Google Cloud synthesis requires CLI approval.

Automatic descriptions use the retained source by default. Figure captions carry a review note for plotted details. Tables can include ranges from numeric columns with consistent units, and supported MathML display equations get a spoken form. Use `prepare --detail concise`, `balanced`, or `detailed` to control automatic table detail. Existing reviewed edits and the hand-authored Section 3.2 descriptions carry forward.

## Google Cloud voice preview

Estimate the cost of voicing one saved manuscript entry with Chirp 3 HD. This command runs locally and works without Google credentials or the optional SDK.

```bash
audiobook preview-voice journal.pone.0362515 --section sec008 --entry 1
```

To request a paid preview, install `.[google]`, configure Google Cloud Application Default Credentials for a billed project with the Text-to-Speech API enabled, and pass both `--live` and a positive `--max-cost-usd` that covers the estimate. Use `--voice`, `--locale`, and `--rate` to choose the voice and pace. One request sends the selected entry to Google and stores a WAV under `workspace/voice-previews/`.

The estimate uses the [published Chirp 3 HD list price](https://cloud.google.com/text-to-speech/pricing). Google Cloud billing supplies the actual cost. Check usage before retrying a request that timed out.

## Section narration with Google Cloud

Start from a prepared and reviewed manuscript. Estimate the uncached clips using the same settings you plan to render.

```bash
audiobook synthesize journal.pone.0362515 --section sec008 --provider google --dry-run
```

For a paid section render, set `GOOGLE_CLOUD_QUOTA_PROJECT` to the approved Google Cloud project and add `--live --max-cost-usd <approved-limit>`. The CLI defaults Google Cloud to a dry run until you explicitly request live synthesis. Add `--voice`, `--locale`, or `--rate` as needed.

The renderer checks the estimated cost of all missing clips before the first request. The limit applies per invocation and uses Google’s published list price. Successful clips are reused when you rerun with the same settings. After a failed request, check Cloud Billing before approving another run. Google Cloud audio appears alongside the local recording in the section workspace.

Set `AUDIOBOOK_WORKSPACE_BUDGET_USD` on all paid invocations to cap cumulative speech estimates in the same workspace. The CLI reserves the estimated cost of missing clips before contacting the provider. One paid run can hold those reservations at a time. A timeout or interrupted request stays on the ledger at its estimated cost until billing can be checked. Clips that were never sent are released. `audiobook spending` shows the total and how many requests have unconfirmed or estimated costs. The ledger starts with requests sent after this feature is installed. The cap covers this workspace's speech requests, while Cloud Billing tracks charges for the whole Google Cloud project.

## Package a chaptered audiobook

Use the completed speech job ID printed by `synthesize` or shown in `/api/state`. Repeat `--render` once per chapter. The exporter follows the publication's section order.

```bash
audiobook export journal.pone.0362515 --render <completed-job-id> --partial
```

Use `--partial` for a selection and `--cover cover.jpg` to supply cover art. The export directory contains an Apple Books–compatible M4B, a JSON chapter timeline, and an offline visual guide. The guide times mark the start of the clip containing each visual description. Keep the three files together to use the guide's playback controls.

Export reads retained WAV clips, normalizes the narration, and encodes once. A missing clip stops the export. It works with completed older jobs when their saved manuscript and chunk plan still match the render.

## Other input

EPUB ingestion follows the primary OPF spine, uses EPUB 3 navigation titles where a chapter has no heading, and preserves nested headings, linked notes, captions and structured tables. The studio serves embedded figures from the retained archive. The importer rejects DRM and unsafe ZIP paths, and leaves font obfuscation intact. JATS XML has the strongest extraction fidelity. A PDF without matching structured XML is retained as a visual source but intentionally fails with an explicit diagnostic; generalized academic PDF extraction is not part of this narrow slice.

### Build a reading anthology

`audiobook build-anthology <manifest.json> --output <collection.epub>` packages reviewed narration into an EPUB with one chapter per included reading, nested contents, and source notes. A manifest records access, coverage and rights for each reading, including unavailable entries. It uses `id`, `title`, `editor`, `edition_date`, `description`, and a `readings` list. Readings provide `id`, `title`, `author`, `date`, `source_url`, `access`, `coverage`, `rights`, `mode`, and `parts` with narration paragraphs and optional headings and source links. The same manifest builds the same EPUB, and revised manifests receive a separate publication ID. Import the generated EPUB and use its section IDs with the existing prepare, synthesize and export commands.

## Development

```bash
audiobook --help
ruff check .
ruff format --check .
pytest
```

See [ARCHITECTURE.md](ARCHITECTURE.md) for boundaries and artifact flow and [AGENTS.md](AGENTS.md) for repository invariants. Project work is tracked in [Linear project P-KUA-2](https://linear.app/kuanb/project/technical-audiobook-a303b1b11ff6).

### Fidelity checks

The offline suite checks ordered source paragraphs, identifiers and references in technical JATS and EPUB fixtures. It exercises interchangeable providers, estimates, retry, pause and resume, retained figures and chaptered export after restart. The book test verifies metadata and chapter markers with ffprobe. The PLOS smoke test pairs Section 3.1 with Section 3.2 and retains Figure 3 and Tables 1 and 2 in the guide. Spoken pronunciation and the quality of visual descriptions still require listening and source review.
