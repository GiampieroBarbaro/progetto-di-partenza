# scripts/servi.py — il servizio, con il loop che psycopg accetta anche su Windows
"""uv run python -m scripts.servi        (al posto di: uv run uvicorn src.main:app --port 8000)

Su Windows asyncio usa il ProactorEventLoop, che psycopg asincrono rifiuta: il checkpointer
del grafo su Postgres non si aprirebbe, e /api/ai/grafo risponderebbe 500. Qui il server gira
su un SelectorEventLoop, su ogni sistema: su Linux e macOS è già quello predefinito.
"""

import asyncio

import uvicorn


def main() -> None:
    server = uvicorn.Server(uvicorn.Config("src.main:app", host="127.0.0.1", port=8000))
    asyncio.run(server.serve(), loop_factory=asyncio.SelectorEventLoop)


if __name__ == "__main__":
    main()
