# AI Penguins

<img width="1672" height="941" alt="01-apertura-caminando" src="https://github.com/user-attachments/assets/280e5b36-3e3e-4c12-9ed4-cce92b22fdcc" />

A self-hosted Club Penguin world with AI-driven penguins, running on a Raspberry Pi.

## Images

Images are `linux/arm64` (Raspberry Pi, Apple silicon). The tags below match `main`; each
component gets a new tag when its code changes, and the database stays pinned at `lab-002`.
All tags are listed on the
[packages page](https://github.com/AlejoReyna?tab=packages).

```bash
REG=ghcr.io/alejoreyna/clubpenguinfork
docker pull $REG/runtime:rt-7a56399e9ba8
docker pull $REG/database:lab-002
docker pull $REG/web:web-b5c1f16df896
docker pull $REG/bots:bots-bcda51465924
```

To get the tags that match your checkout:

```bash
python3 scripts/release.py resolve --offline --pin database=lab-002
```

## Quick install

Needs Docker and Python 3.11+. Pull the images above first.

```bash
git clone https://github.com/AlejoReyna/AIPenguins.git && cd AIPenguins
REG=ghcr.io/alejoreyna/clubpenguinfork
python3 scripts/glaciar-dev.py up --no-dev-code \
  --runtime-image $REG/runtime:rt-7a56399e9ba8 \
  --database-image $REG/database:lab-002 \
  --web-image $REG/web:web-b5c1f16df896
python3 scripts/glaciar-dev.py bots --bots-image $REG/bots:bots-bcda51465924
```

Open http://127.0.0.1:8080. Deploying to a Pi with K3s is covered in
[docs/operations.md](docs/operations.md).

## How the penguins answer (RAG)

<picture>
  <source media="(prefers-color-scheme: dark)" srcset="docs/images/rag-flow-dark.svg">
  <img src="docs/images/rag-flow-light.svg" width="480" alt="A question goes through a topic check. Game questions search the knowledge base and pass the top 3 matches to Claude Haiku; anything else goes straight to Claude Haiku. The answer is validated and sent.">
</picture>

A keyword router decides whether a message is about the game. Game questions search a small
knowledge base of rooms, events and menus; small talk skips the search. Every model reply is then
validated by plain code, with no second model call:

| Check | How |
|---|---|
| Numbers | Every price, time or number of two digits or more must be in the data the model got. If not, the penguin says it does not know |
| Links | A regex filter catches links, domains and emails, and a safe local line replaces the reply |
| Length | Longer than 54 characters: cut at the end of a sentence, clause or word |

Design and measurements: [docs/bots-rag.md](docs/bots-rag.md) and
[docs/bots-rag-eval.md](docs/bots-rag-eval.md).

## Docs

[docs.aipenguins.xyz](https://docs.aipenguins.xyz)

## Credits

The seasonal Holiday Party overlay (`containers/web/parties/holiday2412/`) and the
adapted packet handler (`production/lab/holiday_party.py`) come from
[`parties/2412 holiday party/`](https://github.com/CPImagined/CPImagined-Archive/tree/HEAD/parties/2412%20holiday%20party)
in the **Club Penguin Imagined Archive**, created and archived by **Jeff The Rock**
(`jefftherock` on Discord) and the **Club Penguin Imagined** team. See
[containers/web/parties/holiday2412/CREDITS.md](containers/web/parties/holiday2412/CREDITS.md)
for details.

## License

This project's own code is released under the [MIT license](LICENSE): anyone can use, copy,
modify and distribute it for any purpose, as long as they give credit:
keep the copyright notice and license text in any copy or substantial portion of it.

The license covers only the code written for this project. It does not cover Club Penguin
media, names or other assets, nor the third-party projects it builds on (Houdini, Dash,
Ruffle), which keep their own licenses.

## Disclaimer

This is a non-commercial fan project. I make no money from it and hold no rights to Club Penguin.
Club Penguin and all related names, characters and assets belong to their respective owners
(Disney). This project is not affiliated with or endorsed by Disney.
