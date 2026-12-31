# Changelog

## Unreleased

- Question cards in Multica, with options to click, are now reported like other questions, also when they do not mention you. Cards that were answered or dismissed there are taken off the list.
- A question is settled when you decided it in the chat with the project's Lead Agent, which wrote on the issue, and the issue has left "blocked" or "in review" since.
- Messages about work that waits for you, is done or has stopped now start with `Focus · `, and so do the reports of a chat's own agent about a Hermes card that is done or has failed, so that the Talaria Android app can notify you only about them. Receipts still start with `Focus：`.
- The results of scheduled tasks start with `Focus · 排程「name of the task」：` when an agent writes them, in the task's own run or in the Bot Chat. The output of a script that is delivered elsewhere has no mark.
- New: for the profiles you choose, their agent gets a matter before you do. Focus opens a Hermes card for it on a board of its own, with an instruction to check the result, settle it, send it back to work or ask you one question. You are asked only when the agent needs you, did not take it or left the question open. Finished work is told to you directly, and work that the agent sent back is not reported. When the agent forgets to pass on what you answered, Focus writes it on the issue. `hermes talaria-focus hand <profile> on|quiet|off`, or the plugin setting `stewards`. Off by default.
- New: an issue can name the chat it belongs to, in its metadata as `hermes_chat`. It then needs no Hermes card, and issues below it belong to the same chat.
- New: you are told when an issue that names its chat has stood still for 2 hours, with everything below it, and nothing is running, waiting for you or planned. When it is in review and the last word is an agent's, you are shown that comment after 5 minutes instead. `繼續` asks the project's Lead Agent to go on, or the agent that last worked on it.
- Work that is put off is only listed on the board. It sends no message any more.
- A comment that mentions you only in passing is no question any more on a sub-issue in review that an agent opened.
- The report about a finished Hermes card has no `Focus · ` line while the same chat has another card at work.
- Messages say in fewer words how to reply, and those about finished work end with `不用回覆。`.
- Multica issues that are stuck, under way or were finished in the last seven days are now also kept as data cards on the board of Focus, with the course of each and the addresses its agents wrote. The Talaria apps show them on their Recent page.
- When several chats are subscribed to one Hermes card, messages now go to the chat that opened it. Before, they could go to a chat whose own card only came before it.

## [0.1.0] - 2026-12-24

- First public version: tells you in the chat that ordered the work when a Multica issue or a Hermes card waits for you, is done or has stopped, and writes your answer back in your own words.
- Asks agents to go on when a hand-off limit in Multica stopped them, at most three times per issue in 24 hours. `hermes talaria-focus restart off` switches this off.
- Keeps the list of what still waits for you on its own Hermes board.
- Can be switched off for a while without a restart: `hermes talaria-focus off` and `on`, or the plugin setting `active` in a client that shows plugin settings.
- `hermes talaria-focus status`, `on`, `off`, `restart on|off`, `test` and `uninstall`.
