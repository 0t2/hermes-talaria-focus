# Changelog

## Unreleased

- Multica issues that are stuck, under way or were finished in the last seven days are now also kept as data cards on the board of Focus, with the course of each and the addresses its agents wrote. The Talaria apps show them on their Recent page.
- When several chats are subscribed to one Hermes card, messages now go to the chat that opened it. Before, they could go to a chat whose own card only came before it.

## [0.1.0] - 2026-12-24

- First public version: tells you in the chat that ordered the work when a Multica issue or a Hermes card waits for you, is done or has stopped, and writes your answer back in your own words.
- Asks agents to go on when a hand-off limit in Multica stopped them, at most three times per issue in 24 hours. `hermes talaria-focus restart off` switches this off.
- Keeps the list of what still waits for you on its own Hermes board.
- Can be switched off for a while without a restart: `hermes talaria-focus off` and `on`, or the plugin setting `active` in a client that shows plugin settings.
- `hermes talaria-focus status`, `on`, `off`, `restart on|off`, `test` and `uninstall`.
