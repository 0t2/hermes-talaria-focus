<div align="center">

<img src="docs/images/icon.svg" width="72" height="72" alt="">

# Talaria Focus

**Your agents' questions, in the chat where you ordered the work**

A plugin for [Hermes Agent](https://github.com/NousResearch/hermes-agent) that tells you when work waits for you, is done or has stopped.<br>
Answer in the same chat, and it writes your words back to the Multica issue or the Hermes card.

<a href="README.md"><kbd>&nbsp;<b>English</b>&nbsp;</kbd></a>
<a href="docs/README.zh-TW.md"><kbd>&nbsp;繁體中文&nbsp;</kbd></a>

[Install](#install) · [Changelog](CHANGELOG.md) · [Talaria for Android](https://github.com/0t2/hermes-talaria-android) · [Talaria for the web](https://github.com/0t2/hermes-talaria-web)

[![License: MIT](https://img.shields.io/badge/license-MIT-blue)](LICENSE)

</div>

<br>

**TL;DR**

- You order work in a Hermes chat. When it needs you, the question appears in that chat, in its original words.
- You reply there. Your reply is written to the issue or the card, and a receipt tells you so.
- When agents stop because Multica's hand-off limit is reached, the plugin asks them to go on by itself, up to three times per issue in 24 hours.
- Without Multica it works for Hermes boards alone.
- The texts it writes in chats, on its board and in the terminal are in Traditional Chinese for now.
- To install it, give [the prompt below](#let-your-hermes-set-it-up) to your Hermes: it checks your setup, installs the plugin and sends a test message.

> [!NOTE]
> Talaria is an unofficial client. It is not made, endorsed or supported by Nous Research.

## What you get

The plugin looks at Multica and your Hermes boards about once a minute. It writes to the chat that ordered the work in these cases:

| What happened | What it does |
|---|---|
| An issue waits for your decision, or is ready for you to look at | Waits 5 minutes. If nothing has changed, it shows you the original question. |
| The same, but an agent is still working, and the issue is not marked as blocked or in review, or only mentions you in passing | Waits until the agent stops. If the agent left a preview link and no question, it waits 30 minutes at most. |
| A whole piece of work is done | Tells you once, after 5 minutes. Sub-issues are not reported one by one, and neither is an issue you closed yourself. |
| Four or more issues that belong together | Tells you once, when the last one is done. They belong together when they were opened within ten minutes and their titles start with the same words, up to the first number. |
| Agents stopped at Multica's hand-off limit | Asks them to go on first. It tells you only when that does not work. See [Stopped work](#stopped-work). |
| A run failed, an agent's quota is used up, or its machine is offline | Tells you the reason after 5 minutes. |
| An issue that [names its chat](#name-the-chat-on-the-issue) is in review, and the last comment there is an agent's | Shows you that comment after 5 minutes, also when it does not mention you. Not while anything on it or below it runs, waits for you or is planned. |
| Another issue that names its chat has stood still for 2 hours, with everything below it. In review it counts too, when the last word there is yours | Tells you once, under the same conditions. What waits for an event, a colleague or another issue gets 24 hours, here and in the row above. |
| A Hermes card stops to ask you something | Hermes already sends a message for this. The plugin puts the question itself into that message. |

Work that is put off for more than an hour sends no message. It is only listed on [the board](#the-board), with the time it goes on.

Several matters for one chat are put into one message. If the chat has just had another reply, the plugin waits about a minute. If the chat is busy, it waits for the running reply, ten minutes at most, and then leaves the message to Hermes to deliver.

Messages that tell you about one of these cases start with `Focus · `. When a Hermes card is done or has failed, the chat's own agent reports it, and the plugin puts a line with the same mark and the state of the card in front. While the chat has another card at work, the report about a finished one has no such line. A card that stopped always gets it, and so does a report that tells something you have to answer or the end of a whole piece of work. The Talaria Android app can use the mark to notify you only about such messages, and about an agent that waits for you in a chat.

The result of a scheduled task gets such a line too, `Focus · 排程「name of the task」：`, when an agent writes it: in the task's own run, or in the Bot Chat when the output of a script goes there. The output of a script that Hermes delivers anywhere else, or only keeps, never passes an agent and has no mark. Neither has a run in which the agent has nothing to report or that failed. When a script fails and its error goes to the Bot Chat, the agent's reply there does get the line.

What was already waiting when you installed the plugin is only listed on [the board](#the-board).

## Name the chat on the issue

The plugin finds the chat of an issue through the Hermes card that ordered it. The agent that opens an issue can also write the chat on it. This is exact, and it needs no card:

```bash
multica issue metadata set LAB-12 --key hermes_chat --type string \
  --value "default/$HERMES_SESSION_CHAT_ID"
```

Put the name of the profile in place of `default`. Issues below that one belong to the same chat and need nothing. Only an issue that names its chat is watched for standing still, and shown to you in review without a question to you. Reply `繼續` to a message about work that stands still, and the plugin asks the project's Lead Agent to go on, or the agent that last worked on the issue when the project has none.

## Answer in the chat

Reply in the chat where the question appeared. The plugin writes your words as a comment under the question in Multica, or on the Hermes card, which it then releases. Work goes on from there.

- **One question open:** a short reply is enough, for example `可以` or `ok`.
- **Several open, or you talked about something else in between:** name the issue, for example `LAB-12 可以`. For numbers of three digits or more the number alone is enough.
- **From another chat:** name the issue as well.
- **Several answers in one message:** give each its number, for example `LAB-12 可以，LAB-13 先不要`.

Every reply that was written gets a receipt that starts with `Focus：`:

```text
Focus：已照你的話寫回 LAB-12：「可以」。builder 已經接手。
```

This says that your words `可以` were written to LAB-12 and that the agent `builder` has taken over. If no agent has started yet, the receipt says that instead, and you get another message if none has started after three minutes.

If Multica cannot be reached, the receipt says that your answer is not written yet. The plugin keeps trying and reports in the chat. If Multica can be reached but keeps failing to take the answer, it gives up after an hour and tells you to paste it yourself.

Not written:

- A reply that could mean more than one open question. The plugin asks which one you mean.
- A message about something else.
- Pictures and files, and the text sent with them. Add those to the issue yourself.
- An answer to a question that is already settled. The receipt says so.
- An answer to an older question when something new has been asked since. You see the new question first.
- A message you send while the assistant is still replying. If it looks like an answer, the plugin says that it was not written.

No receipt means that the plugin wrote nothing. If the assistant claims otherwise and the plugin notices it, it adds a line that says so.

## Stopped work

Multica limits how often agents may hand work to each other, per round and per day. When an issue stops at such a limit, the plugin writes one comment that asks the next agent to go on. It does this at most three times per issue in 24 hours, and says nothing in the chat when it works.

You are told, with the reason, when:

- the three tries are used up;
- no agent has started three minutes after the request;
- the agent is retired, its quota is used up or its machine is offline.

Failed runs are not restarted automatically. You are told, and you can reply `繼續` (go on) to have the agent asked again, or write what to do instead.

To switch automatic restarts off:

```sh
hermes -p default talaria-focus restart off
```

`restart on` switches them on again. Either takes effect within a minute. Replying `繼續` works in both cases.

## Let an agent handle it first

By default every matter goes to you. For a profile of your choice, its agent can look at it first. It settles the matter, sends it back to work or asks you one question:

```sh
hermes -p default talaria-focus hand work on
```

| Setting | Who gets the matter | When the agent is done |
|---|---|---|
| `off` (default) | You | |
| `on` | The agent of the profile. Finished work is told to you directly | You are told once in the chat, with the result the agent wrote. Nothing is said when it sent the work back |
| `quiet` | The agent of the profile, also finished work | Nothing is said, unless you answered a question on the way |

`hand` without anything behind it lists the setting of every profile. A change takes effect within a minute.

When an issue that belongs to a chat of this profile waits for you or has stopped, and with `quiet` also when it is done, the plugin waits 5 minutes as usual. Then it opens a Hermes card for the agent, on a board named `Focus 交給代理` ("Focus, handed to agents"). The card holds the original words, the link and a fixed instruction. Hermes starts the agent in the background.

The instruction asks the agent to check the result against the issue. When all is well, it writes a conclusion on the issue, sets it to done and finishes the card. When something is missing, it says so on the issue, addressed to the agent that has it, and sets the issue back to in progress. It must always ask you before a merge to main, going live, spending money, deleting data or changing the scope, and for whatever you have to try, sign in to or authorize yourself. For the rest it goes by its own rules.

- **It finishes the card:** the matter is settled. You hear of the issue again only when something new comes up. If it was something to look at or stopped work, and the agent sent the issue back to work, you hear nothing, unless you had answered a question on the card. If the question on the issue still has no answer by then, you get it after all, together with what the agent wrote. If you had answered the agent on its card, the plugin writes your answer on the issue instead, with the question behind it.
- **It needs you:** it stops the card with one question. You see that question in the original chat and answer as always. Your words go to the card, and the agent goes on. It can ask once on a card. If it asks a second time, the card is archived and you get the original matter, with that second question.
- **It fails, takes longer than 30 minutes or has not begun after 10 minutes:** you are told the original matter, with a line that the agent did not take it. The 10 minutes do not run while the agent works on another card. If the agent had already acted on the issue, you are told that its work broke off.

The agent has one card at a time for an issue. What comes up there meanwhile, also the end of the issue, waits until that card has ended. If you take the agent's question off the board below, its card is archived and the matter is closed. The same issue goes to the agent at most five times in 24 hours, and after that to you. If you answer the issue yourself before the agent has begun, the card is taken back. Work at a hand-off limit is still restarted first, and work that is put off is only listed on the board below.

`quiet` only leaves out the messages about work that needed nothing from you. Questions, work that broke off and what became of your own answers still reach you. For the rest, make sure that the agent reports in some other way.

The plugin has to be installed in the profile too. Otherwise its matters are only listed, and `hand` warns you about that.

## The board

The plugin keeps a Hermes board named `Focus 等你處理` ("Focus, waiting for you"). It lists everything it has told you about that is still open, matters for which it found no chat, or more than one, and work that was put off.

- Cards go away by themselves when the matter is settled. Finished work stays for a day. Work that was put off stays until it goes on.
- Answer in the chat, not on these cards.
- Taking a card off the board closes the matter for the plugin. You hear about it again only when something new is asked.
- When Multica cannot be read, or Focus is switched off, an extra card says how old the list is.

The same board also holds eight cards named `最近的工作` ("Recent work"). They are data for the Talaria apps: the Multica issues that are stuck, under way or were finished in the last seven days, and the course of each. They send no messages and need nothing from you. If you remove them, the plugin puts them back.

## Install

**TL;DR:** one command for each profile whose chats should get messages. Or give [the prompt below](#let-your-hermes-set-it-up) to your Hermes.

You need Hermes with its gateway running. The gateway has to run the board dispatcher too, as it does unless `kanban.dispatch_in_gateway` is set to `false`. For Multica, the `multica` command has to be on the same machine and signed in (`multica login`).

Install it in the default profile, where the background work runs:

```sh
hermes -p default plugins install 0t2/hermes-talaria-focus --enable
```

The installer lists the three settings and asks whether to edit them now. Press Enter to keep them.

Then run the same line for every other profile whose chats should get messages, here `work`:

```sh
hermes -p work plugins install 0t2/hermes-talaria-focus --enable
```

A profile without the plugin gets no messages. Its matters are only listed on the board.

Hermes looks for a newer version once a day and installs it by itself, unless you switched that off with `hermes plugins auto-update off`. To stay on one version, add `--ref` and the 40 characters of a commit.

To check it, write something in any chat, wait a minute, then run:

```sh
hermes -p default talaria-focus status
hermes -p default talaria-focus test
```

### Let your Hermes set it up

**TL;DR:** paste this into a chat with your Hermes. It checks your setup, asks which profiles should get messages, installs the plugin and sends a test message.

```text
Set up Talaria Focus on this Hermes. Read the README at
https://github.com/0t2/hermes-talaria-focus first, then work through the steps below.
Ask me before anything that changes this machine outside Hermes, and before you restart
the gateway: a restart interrupts the chats that are running, this one included.

1. Check without changing anything, and tell me what you found:
   - your Hermes version (`hermes --version`; the plugin is tested on 1.1.0), and
     whether the gateway is running;
   - whether `kanban.dispatch_in_gateway` is set to false in the config of the default
     profile. The plugin does no work then;
   - which profiles there are (`hermes profile list`);
   - whether the `multica` command is on this machine and signed in
     (`multica auth status`). Without it the plugin works for Hermes boards alone.
   Never show me tokens or other sign-in data.

2. Tell me that the plugin writes comments to Multica under my name: my own answers,
   and a request to go on when agents stopped at a hand-off limit. Ask which profiles
   should get messages and whether I want those automatic requests, and wait for my
   answer. If `kanban.dispatch_in_gateway` is false, ask whether to set it to true.
   If `multica` is not signed in, tell me to run `multica login` myself.

3. Install it in the default profile first, then in each profile I chose:
   `HERMES_NONINTERACTIVE=1 hermes -p <profile> plugins install 0t2/hermes-talaria-focus --enable`
   A warning about a custom, unreviewed source is expected. If anything else stops the
   installation, show me the message and do not work around it. If I did not want the
   automatic requests, run `hermes -p default talaria-focus restart off`.

4. Wait a minute, then run `hermes -p default talaria-focus status` and show me what it
   printed. If it is running, run `hermes -p default talaria-focus test`. The message
   comes within two minutes, to the chat I used last. Do not write it yourself.

5. Finish with how I answer a question in the chat, how I switch the plugin off for a
   while (`hermes -p default talaria-focus off`, then `on`) and how I remove it
   (`hermes -p default talaria-focus uninstall`, not `hermes plugins remove`).
```

## Everyday commands

| Command | What it does |
|---|---|
| `hermes -p default talaria-focus status` | Shows whether it is running, when it last checked, whether Multica can be read, whether automatic restarts are on, which profiles get matters first, and how many matters wait for you |
| `hermes -p default talaria-focus off` | Switches Focus off for a while; `on` switches it on again |
| `hermes -p default talaria-focus restart off` | Switches only the automatic restarts off; `on` switches them on |
| `hermes -p default talaria-focus hand work on` | Lets the agent of the profile `work` handle matters first; `quiet` does the same without reports of what it settled or of finished work, `off` ends it |
| `hermes -p default talaria-focus test` | Sends a test message to the chat you used last, within two minutes |

**Switching it off for a while.** `off` works within seconds and needs no restart. As long as it is off, you get no messages, your replies are not written back and nothing is restarted. After `on`, whatever still waits for you is listed on the board, without a message for each. Work that finished in the meantime is not reported.

The switches are ordinary Hermes plugin settings, named `active` and `auto_restart`, so any client that shows plugin settings can offer them. The profiles whose agent goes first are in the setting `stewards`, separated by commas. `:quiet` behind a name means no reports of what the agent settled or of finished work, for example `work, default:quiet`. The settings of the `default` profile decide for all profiles.

Do not use `hermes plugins disable` for this: a running gateway keeps the plugin until it restarts.

## Remove

```sh
hermes -p default talaria-focus uninstall
```

This removes the plugin from every profile, together with its boards, its subscriptions and its data. Comments already written to Multica stay. If it is interrupted, run the line it printed at the start, and it does the rest.

Use this command and not `hermes plugins remove`, which leaves the boards and the data behind.

## What it does on your machine

**In Hermes.** It uses these plugin hooks: `on_kanban_dispatch_tick`, `pre_llm_call`, `pre_tool_call`, `transform_llm_output`, `on_session_end` and the `llm_execution` middleware. For the rest it uses the board tools and the `hermes` and `multica` commands. It does not change Hermes itself. To find and read stored chats, it also imports a few of Hermes' own Python modules, so a Hermes update may require an update of the plugin.

**With your chats.** It reads them to find out whether you have already been told something. While it handles your answer, it keeps the chat's agent from writing the same answer a second time. It also keeps agents from changing the board `Focus 等你處理`.

**Model calls.** Its own notices cost no model call. Short answers such as `可以`, `ok` or `A` need none either. For a longer message that may be an answer, the model of the chat makes one small check of which question it answers. A message that answers several issues at length may need one check for each. The check contains the open questions, the end of the assistant's last message and your message. When an agent handles matters first, each card is one run of that agent in the background, with its usual model.

**On Multica.** It uses the sign-in of the `multica` command, so its comments appear under your name. It writes only two kinds:

- your answer, in your exact words. The issue number in front is left out, and a passage you quoted from the question is kept;
- one fixed request to go on, addressed to the agent: `請接續你手上的這一步。`

It does not change the status of an issue, merge or deploy. Agents in Multica may start working because of these comments, as they do when you write one yourself.

**On Hermes cards.** It leaves your answer as a comment and releases the card. It opens cards for an agent only for the profiles you named in `stewards`. What the agent then does, on Multica or elsewhere, follows its own rules and permissions.

**Data.** One database, `focus.db`, in a folder of its own under `plugin-data` in your root Hermes home (usually `~/.hermes`). It holds titles, questions and your answers, and no sign-in data.

**Network.** Apart from `multica` and the model check, it sends nothing anywhere. If `multica` is missing or was never signed in, it works for Hermes boards alone.

## Limits

- **Texts are in Traditional Chinese only** for now. Short answers are understood in Chinese and English.
- **The chat is found through a Hermes card,** unless the issue [names it](#name-the-chat-on-the-issue). A card that was ordered from the chat has to name the issue number, for example `LAB-12`. If there is no such card, or if several chats fit, the matter is only listed on the board. The plugin does not guess.
- **An issue has to say that it needs you.** An agent has to post a question card for you, mention you, start a comment with `[WAIT-HUMAN]` or ask you by name, or the issue has to be handed to you. An issue that is only set to blocked, without such a comment, is not reported. On a sub-issue in review that an agent opened, a comment that only mentions you in passing does not count, as the agent above it weighs that.
- **Question cards stay open in Multica.** A question card, with options to click, is reported like any other question. Your reply is written as a comment under it and the agent goes on, but Multica still shows the card as unanswered, because its command line cannot answer one. Dismiss it there if it bothers you.
- **Decisions passed on by a project's Lead Agent** settle a question only when the Lead Agent has written on the issue after it and the issue has left "blocked" or "in review" since. Until then it stays on the list.
- **Another card at work:** the plugin learns within a minute which chat ordered a card. When it does not know, or a board cannot be read, the report about a finished card gets the line with the mark.
- **Local Hermes chats only.** Answers from messaging platforms are not picked up.
- **A second question on the same Hermes card:** your answer is left on the card, but you have to release the card on its board yourself.
- **An agent that handles matters first uses the same Multica sign-in as you.** Its comments appear under your name, and the plugin cannot tell them from yours. The fixed instruction says what it has to ask you about, but the plugin cannot enforce that.
- **In the Talaria apps** an issue that such an agent is handling still counts as stuck on the Recent page.
- **An issue that such an agent opens** is found through its card like any other. The agent has to name the number on that card, and the fixed instruction tells it to.
- **Hermes hides what looks like a phone number or a key** in card comments. The receipt tells you when that happened.
- **The gateway has to run.** Nothing is checked or sent while it is stopped.
- **One Multica sign-in,** in the workspace that the `multica` command is set to.
- **Not for Windows.** It uses a file lock that Windows does not have.

## Development

The plugin is plain Python. It uses the standard library and what Hermes provides, so there is nothing to build.

| File | Content |
|---|---|
| `rules.py`, `engine.py`, `links.py` | What needs you, what to do about it, and which chat it belongs to |
| `worker.py` | The background loop |
| `turns.py`, `answers.py`, `guard.py` | What happens inside a chat turn, and how an answer is written back |
| `multica.py`, `board.py`, `chats.py` | Access to Multica, the Hermes boards and stored chats |
| `recent.py` | Recent Multica work, as data for the Talaria apps |
| `text.py` | Every sentence the user reads |
| `core.py`, `ledger.py`, `cli.py` | Shared steps, the database and the commands |
| `tests/` | The tests. Hermes does not load them |

The tests need a recent Python (run on 3.14 and 3.15) and nothing else, neither Hermes nor Multica. They take about a minute and a half:

```sh
python3 -m unittest discover -s tests -t .
```

## Status

Version 0.1.0, the first public version. It was tested with Hermes 1.1.0.

## Acknowledgements

Talaria is inspired by [hermes-conduit](https://github.com/kaishi00/hermes-conduit), the iOS client by kaishi00. It is a separate project, built from scratch against the native Hermes API: it shares no code with hermes-conduit and is not compatible with the Conduit plugin or its protocol. It is named after the winged sandals of Hermes. [Hermes Agent](https://github.com/NousResearch/hermes-agent) is by Nous Research.

## License

[MIT](LICENSE), as [hermes-conduit](https://github.com/kaishi00/hermes-conduit) is. The plugin bundles no third-party code.
