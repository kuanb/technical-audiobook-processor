# Architecture

The system uses a versioned, provider-neutral intermediate representation (IR). Original blocks are frozen Pydantic models. Editorial replacements and manual edits are separate records carrying source block IDs, provenance and stable IDs.

```mermaid
flowchart LR
  INPUT[JATS XML / EPUB<br/>PDF visual reference] --> ING[Safe ingestion]
  ING --> IR[Frozen document IR<br/>source locators + assets]
  IR --> EDIT[Selective editorial policy]
  EDIT --> MAN[Editable narration manuscript]
  MAN --> PLAN[Deterministic chunk planner]
  PLAN --> SPEECH[SpeechProvider]
  SPEECH --> CLIPS[Cached lossless chunks]
  CLIPS --> VERIFY[Optional SpeechVerifier]
  VERIFY --> PACK[FFmpeg MP3 + reference guide]
  WEB[CLI + local desktop web UI] --> APP[Application service]
  APP --> ING
  APP --> EDIT
  APP --> PLAN
  APP --> PACK
  APP --> DB[(SQLite state + cost ledger)]
  REG[Configuration + provider registry] --> EDITORIAL[EditorialProvider]
  REG --> SPEECH
  REG --> VERIFY
```

## Boundaries

- `domain`: versioned immutable source IR plus separate manuscript/replacement models.
- `ingestion`: structured JATS and EPUB adapters. The source itself is copied into the artifact store.
- `editorial`: deterministic assembly and explicitly manual, source-grounded replacements for the initial paper.
- `providers`: normalized requests/results, capabilities, estimates, usage, errors and protocols. SDK types may exist only inside future adapters.
- `narration`: stable sentence/paragraph-boundary chunks. IDs hash manuscript text and speech settings.
- `orchestration`: composition root, SQLite state, budget enforcement, atomic artifact writes and resumable caching.
- `packaging`: FFmpeg assembly and local companion HTML.
- `web`: a localhost-only Finder/Books-inspired interface calling the application service.

## Artifact layout

```text
workspace/
├── state.sqlite3
├── imports/
└── publications/<publication-id>/
    ├── source/                 # immutable source copies and visual assets
    ├── publication.json        # versioned IR
    ├── sections/<section-id>/
    │   ├── manuscript.json
    │   ├── manuscript.txt
    │   ├── chunks.json
    │   └── chunks/*.wav
    └── exports/<section-id>/
        ├── audiobook.mp3
        └── reference-guide.html
```

Cache identity includes source hashes, provider/model or voice, policy version and text. An editorial change invalidates only affected manuscript/chunk/audio artifacts. Provider fallback is never implicit.

## Budget safety

The default maximum external cost is $0. Registry construction resolves configured providers for planning. The service requires explicit approval and a sufficient positive limit before external synthesis. Jobs record estimated cost and use an unknown actual cost when a provider does not report billing.

Google Cloud uses the same speech contract and section renderer as local providers. Both the single-entry preview and the section dry run estimate cost locally. The paid section path plans against the provider’s UTF-8 byte limit and estimates only uncached clips. A section lock prevents concurrent renders of the same section. Successful clips remain reusable after a failed run. The adapter disables automatic SDK retries, and the CLI requires an explicit quota project for a paid section render.

The workspace tracks paid previews and synthesis in SQLite. It reserves the pending estimates before a paid run and records each submission before calling the provider. Unconfirmed submissions count against the configured workspace cap at their estimate. The studio runs local speech jobs in the background, pauses between clips, and resumes from the retained clips. Startup flags interrupted local jobs for retry.

Completed section jobs retain snapshots of their manuscripts and ordered chunk plans. M4B export resolves explicit completed jobs, checks the source fingerprint and cached WAVs, and builds a lossless PCM timeline in publication order. FFmpeg adds loudness normalization, chapter metadata, and one AAC encode. The export is published after ffprobe verifies the chapter markers and duration. The companion guide links visual descriptions to the start of their rendered clips and embeds available images for offline use.
