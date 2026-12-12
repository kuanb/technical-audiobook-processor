# Technical Audiobook Processor

A local-first application that turns authorized, DRM-free technical publications into faithful, editable narration and chapter audio. It preserves source prose and separately adapts figures, tables, equations, pseudocode, notes and citations for listening.

The first vertical slice uses the open-access PLOS ONE article “Time-varying vehicle routing problem with flexible path and traffic congestion,” especially Section 3.2, “Path flexibility.” PLOS JATS XML is the preferred structured source; the PDF remains a visual reference.

## Install and launch

Requirements: Python 3.12+, FFmpeg and macOS `say` for the zero-cost voice demo.

```bash
python3.12 -m venv .venv
source .venv/bin/activate
python -m pip install -e '.[dev]'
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

`prepare` writes editable `manuscript.txt` and versioned `manuscript.json`. `synthesize` retains deterministic chunk audio, creates an MP3 with FFmpeg, and exports an offline companion reference guide. The studio and section synthesis use local providers with a default external-cost ceiling of $0.

## Google Cloud voice preview

Estimate the cost of voicing one saved manuscript entry with Chirp 3 HD. This command runs locally and works without Google credentials or the optional SDK.

```bash
audiobook preview-voice journal.pone.0362515 --section sec008 --entry 1
```

To request a paid preview, install `.[google]`, configure Google Cloud Application Default Credentials for a billed project with the Text-to-Speech API enabled, and pass both `--live` and a positive `--max-cost-usd` that covers the estimate. Use `--voice`, `--locale`, and `--rate` to choose the voice and pace. One request sends the selected entry to Google and stores a WAV under `workspace/voice-previews/`.

The estimate uses the [published Chirp 3 HD list price](https://cloud.google.com/text-to-speech/pricing). Google Cloud billing supplies the actual cost. Check usage before retrying a request that timed out.

## Other input

EPUB ingestion follows the OPF spine, validates ZIP paths and preserves structured prose, figures and tables. JATS XML has the strongest extraction fidelity. A PDF without matching structured XML is retained as a visual source but intentionally fails with an explicit diagnostic; generalized academic PDF extraction is not part of this narrow slice.

## Development

```bash
audiobook --help
ruff check .
ruff format --check .
pytest
```

See [ARCHITECTURE.md](ARCHITECTURE.md) for boundaries and artifact flow and [AGENTS.md](AGENTS.md) for repository invariants. Project work is tracked in [Linear project P-KUA-2](https://linear.app/kuanb/project/technical-audiobook-a303b1b11ff6).
