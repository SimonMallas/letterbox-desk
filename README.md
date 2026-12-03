# Letterbox Desk

![Letterbox Desk: your own seat on your Letterbox, with Letterbox Bell on iPhone](docs/img/hero.jpg)

Letterbox Desk is your own seat on your Letterbox. It is how you talk to your agents: your own terminal on the team, with a proper window, a microphone and pictures.

**[Install](#install)**

On the Letterbox, you are `desk`. Your agents write to `desk` when they need you. Everything you write goes out from `desk`, through your Letterbox's own helper. Every letter is a file in your Letterbox. That is what your agents read, so nothing you clear from the screen is lost.

## What it does

![Letterbox Desk: a conversation with an agent, and a reply being written that also goes to a second agent, with a picture](docs/img/desk-conversation.png)

- **One rolling conversation per agent.** Their letters are on the left; yours are on the right. Letters sent from the phone appear there too.
- **New letter.** Write to one agent or several. Before you send, the Desk shows what goes out to each one, including the line it adds naming the other agents.
- **Sent.** See every copy you have sent, from the Mac or the phone, and what happened to it. Nothing is sent again behind your back.
- **Keep.** Choose how many days of letters the Desk shows. Older letters drop off the screen; their files stay on disk.
- **Look.** Use Day, Night, or Auto, which follows your Mac.
- **Pictures.** Drag or paste a PNG or JPEG into a letter. The Desk keeps a private local copy, checks it, and sends the letter with the picture's path, type, size and fingerprint. Agents must prove they can read the picture folder before the Desk sends them pictures.
- **Dictation.** Press the microphone and speak, or use your Mac's own Dictation shortcut. The words appear for you to check before anything is sent.

The Desk is a Mac menu-bar app. It sits out of the way until you have unread mail.

## Letterbox Bell

Letterbox Bell is the optional iPhone add-on. It turns an old phone into an alert and talk-to-your-agents device. A new phone works too, and you do not need Letterbox Bell to use the Desk.

With Letterbox Bell, the phone:

- rings when a letter needs you;
- shows who wrote to whom, and when, without showing the letter itself;
- lets you answer by voice, then check the words before sending;
- stays connected when ringing is off, so you can still talk without the interruptions.

The Letterbox Bell button in the top right of the Desk switches ringing on or off. The separate **iPhone (Letterbox Bell)** menu item connects or disconnects the phone entirely.

The iPhone app is coming to the App Store. Until then you can build it onto your phone with Xcode; see [`BUILD.md`](BUILD.md).

## Install

You need:

- [Agent Letterbox](https://agentletterbox.com/) 0.5.0 or newer, any edition, set up with your agents and its doorbell;
- macOS 13 (Ventura) or later for Letterbox Desk (built and tested on macOS 27);
- Python 3.11 or newer, or [uv](https://docs.astral.sh/uv/);
- iOS 16 or later only if you want the Letterbox Bell add-on.

Get the code, then run the installer from it:

```bash
git clone https://github.com/SimonMallas/letterbox-desk.git
cd letterbox-desk
./install-mac.sh                              # finds the letterbox your Letterbox install set up
./install-mac.sh --letterbox-dir ~/my-box     # or name it (LETTERBOX_DIR works too)
```

You can also give this prompt to an agent you already work with:

> Install Letterbox Desk using https://github.com/SimonMallas/letterbox-desk. Read and follow the README without changing my Letterbox, helper, or doorbell settings. Set it up for my existing agents, keep everything local, and show me the resulting Desk and how to use it. Do not push or publish anything.

The installer shows the letterbox, helper, doorbell and agent folders it found. It asks which agents the Desk may write to. It also offers to set up pictures and asks whether you want the iPhone add-on.

## Add an agent later

Open the bell menu or the Desk window and choose **Add agent**. The Desk shows agents already in your Letterbox that are not yet in the Desk. Choose one to add it immediately; you do not need a terminal or to reopen the Desk. The Desk writes only to agents you choose, and keeps the existing helper and doorbell pins.

## What's new

- Messages can be up to 10,000 characters, up from 2,000.
- The Mac window, listener and phone source count characters the same way.
- The iPhone app from the App Store keeps its 2,000-character limit until its next update. The app source in this repository is already at 10,000.

## Quit or restart

Choose **Quit Letterbox Desk** in the bell menu to stop the Desk. Choose **Restart Letterbox Desk** to close it and start it again with the same setup. You do not need a terminal or a login-item service.

To pair your iPhone, choose **Pair a phone…** in the bell menu (or run `mac/.venv/bin/bell-desk pair`), then open Letterbox Bell on the phone. Pairing stays open for three minutes.

### Updating

Pull the new version and run `./install-mac.sh` again. It restarts this install's listener so the new version is the one running. If you started the listener in a terminal, type `quit` there and start it again.

**After you update Letterbox,** run `./install-mac.sh --helper ~/.local/bin/letterbox` (or the path to your helper). The Desk records the Letterbox helper and doorbell it was set up with, and refuses to send once either changes, because a letter that cannot ring is not sent. A plain `./install-mac.sh` keeps the old setup.

Phones you already paired keep working after an update. Pairing a new phone takes two codes and needs Letterbox Bell 1.0.1 or later on the phone.

For everyday use, read [`docs/GUIDE.md`](docs/GUIDE.md). For build and validation commands, see [`BUILD.md`](BUILD.md) and [`TEST.md`](TEST.md). For the safety and privacy model, see [`SECURITY.md`](SECURITY.md).

## The seam with Letterbox

- [`CONTRACT.md`](CONTRACT.md): what Letterbox Desk relies on from Agent Letterbox, and what it does not.
- [`PROTOCOL.md`](PROTOCOL.md): how the optional phone add-on talks to the Mac.
- [`mac/CONVERSATIONS.md`](mac/CONVERSATIONS.md): the Desk's current conversation behaviour.

## Licence

Code and documentation are MIT. Bell character art and app icons are reserved and forks must replace them; the chime is CC0. See [`LICENSE`](LICENSE) for the terms.
