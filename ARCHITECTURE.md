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

The default maximum external cost is exactly $0. Registry construction rejects unknown or paid providers, and the service records estimated and actual normalized usage. A future paid adapter must require explicit opt-in plus a sufficient configured limit before any request is scheduled.

The Google Cloud adapter is available through the single-entry voice preview command. Cost estimation runs locally, and a live preview requires an explicit per-request budget. The adapter disables automatic Google SDK retries. The section synthesis workflow uses the local provider registry.
