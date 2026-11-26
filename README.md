# Telegram Dashboard

Your Telegram to-dos on one board. Every 30 minutes the AI reads your work chats and makes a card for each ask, promise or decision that is yours: what to do, the latest news, and a draft reply you can edit and send.

It runs on your own Mac with your own Telegram account and your own Claude or ChatGPT subscription. No server, no account, no API key.

## You need
- A Mac
- Telegram on your phone (for the login code)
- Claude Code (Claude subscription) or the Codex CLI (ChatGPT subscription), installed and working in Terminal

## Install (about 5 minutes)
Open Terminal and run:

```bash
git clone https://github.com/pierredotsol/telegram-dashboard.git ~/telegram-dashboard && ~/telegram-dashboard/setup.sh
```

Your browser opens the board and walks you through 5 steps: connect Telegram, log in, about you, which chats, your AI. For the first step you need a Telegram app key: log in at https://my.telegram.org, open "API development tools", create an app with any name, and copy api_id and api_hash.

The board starts by itself whenever you log in to your Mac, at http://localhost:8787 (setup shows the address if that port was taken).

## Use it
- **Columns:** Your Move, In Progress (only you put cards here), Waiting on Them, Done. Drag cards or use the buttons on a card.
- **Card:** click it for the latest news, your note, the draft reply and Details.
- **Note:** write what you did outside the chat ("added to the task list"); the AI treats it as fact.
- **Settings** (sidebar, ⌘, or the slider button on the phone): who is who on your team, your own rules ("payment requests are Sam's, not mine"), which chats to read, your AI.
- **Offline:** when your laptop sleeps or is offline, the board says so and catches up when you're back.

## Privacy and safety
- **Where your data is:** your chats, cards and settings stay in this folder, your Telegram and AI logins in `~/.telegram-dashboard`. Both are readable by your Mac user only. None of it is part of the code, and the board never uploads it.
- **What leaves your Mac:** the board talks to Telegram to read your chats, and runs your own Claude or Codex app, which sends the chat text to Anthropic or OpenAI to write the cards, under your subscription's terms.
- **Sending:** nothing is posted to a chat unless you press Send and confirm. The one automatic message: if a check fails, the board tells you once in your own Saved Messages.
- **The AI can't act:** it runs with all tools switched off, so a message in a chat can't make it read files, run commands or send anything. It only writes card text.
- **Drafts and links come from chats:** read a draft before you send it, and check a link before you open it.
- **Only your browser on this Mac:** the board listens on localhost only and blocks requests from other websites. It is made for a Mac with one user; other users of the same Mac could reach localhost.

## Update
When there's a new version, the sidebar shows **Update Available** (on the phone, a dot on Settings). Open Settings and click **Update Now**: the board updates and restarts in a few seconds. Your settings, rules, cards and logins stay as they are.

No Updates section in your Settings yet? Then your copy is older than the Update button. Run this once in Terminal, and the button does it from then on:

```bash
cd ~/telegram-dashboard && git fetch -q && git reset -q --hard origin/main && .venv/bin/python -m pip install -q --disable-pip-version-check -r requirements.txt && launchctl kickstart -k gui/$(id -u)/$(.venv/bin/python -c "import json; print(json.load(open('settings.json'))['launch_agent'])")
```

## Remove
1. Stop it: `launchctl bootout gui/$(id -u)/<launch_agent from settings.json>`, then delete `~/Library/LaunchAgents/<launch_agent>.plist`.
2. Delete this folder and `~/.telegram-dashboard`.
3. End the Telegram login: Telegram, Settings, Devices.

## License
MIT
