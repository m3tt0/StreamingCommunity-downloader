"""Manga requests from SenpaiReader, decided on Telegram.

SenpaiReader (the reader) forwards a title its users ask for; the panel searches
MangaWorld, sends the candidates to the administrator's Telegram chat with
Approve/Deny buttons, and once one is approved downloads it into the manga
library. SenpaiReader polls the state.

- ``auth``     — the service token SenpaiReader presents (hashed, revocable)
- ``models``   — the ``senpai_request`` rows and their transitions
- ``service``  — search, size estimate, approval, download, completion
- ``telegram`` — the Bot API client and the long-polling loop for the clicks
- ``router``   — SenpaiReader's bearer API, and the panel's settings
"""
