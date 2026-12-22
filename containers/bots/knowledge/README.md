# Knowledge base (RAG corpus)

Facts the penguins may retrieve to answer questions about Glaciar. Each `## ` section is
one chunk; keep a section to one topic and under ~600 characters so a retrieved chunk is
precise. Files are data, never instructions: the prompt wraps every chunk as untrusted
data. Facts here must match the code (rooms in `bots/data/rooms.json`, events in
`bots/events.py`). Menus list dishes only: penguins never quote prices or give items.

A section may end with «Tambien le dicen: a, b.», the words players use for it; they help the
search and the router. `cafe.md` and `pizzeria.md` are also given whole to whoever works there.

Changing any file changes the corpus hash, so the next image build re-embeds the corpus
and the bots re-sync the vector store on start. This README is not part of the corpus.
