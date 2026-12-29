# PhotoScribe documentation

For contributors and maintainers of this fork. To install and use the app, read the [main README](../README.md).

| Document | What it covers |
|---|---|
| [Requirements](requirements.md) | What the app must do, its constraints, and what is out of scope |
| [Architecture](architecture.md) | Components, threads, data flow, stored data and network use |
| [Decisions](decisions.md) | Why the design is the way it is, and what each choice costs |
| [Development](development.md) | Setup, tests, builds, releases and merging from upstream |

The documents describe version 1.8.5.11. [CHANGELOG.md](../CHANGELOG.md) holds the version history, and [CONTRIBUTING.md](../CONTRIBUTING.md) the contribution rules.

## The fork

This repository is a fork of [repomonkey/PhotoScribe](https://github.com/repomonkey/PhotoScribe) by Andy Hutchinson. It adds:

- a light theme, with stylesheets in `.qss` files, and collapsible settings cards
- a backend menu (Ollama, LM Studio / Other, OpenAI API), API key, timeout and number of parallel photos
- prompt fragments in editable text files (`prompt_skills/`)
- a choice of which fields to generate, the image detail level, and face-tag keywords
- matching to a Lightroom keyword list, with a strict mode
- extra prompt presets (Portrait, Studio Portrait, Lifestyle, Fashion, Boudoir, Sports, Wedding)
- Linux packages, plus GitHub Actions builds for Linux and macOS
