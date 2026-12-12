# Technical Audiobook Processor

Convert authorized, DRM-free technical publications into chaptered audiobooks while preserving original prose and adapting charts, tables, equations and notes for listening.

## Project management

- [Linear project — P-KUA-2](https://linear.app/kuanb/project/technical-audiobook-a303b1b11ff6)
- [Architecture and provider contracts in Linear](https://linear.app/kuanb/document/architecture-and-provider-contracts-6cafefd5df7c)
- [Architecture in this repository](ARCHITECTURE.md)
- [Coding agent instructions](AGENTS.md)

## Development

Python 3.12+; FFmpeg will be required for audio packaging. No cloud credentials are required for offline development.

```bash
python3.12 -m venv .venv
source .venv/bin/activate
python -m pip install -e '.[dev]'
audiobook --help
pytest
ruff check .
ruff format --check .
```

## Status

Initial scaffold only. EPUB parsing, editorial transformation, speech synthesis, job orchestration and audio exports are tracked in Linear and are not implemented yet. The first providers will be OpenAI for editorial processing and Google Cloud TTS for speech; both must remain replaceable through provider-neutral contracts.

Source publications, generated audio, API credentials and local workspace artifacts must not be committed. Use only publications you are authorized to convert. No open-source license has been selected.
