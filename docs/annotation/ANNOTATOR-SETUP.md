# Annotator Setup Guide (G1)

Welcome to the CampNet annotation team. This guide gets your laptop ready, **once**. It takes
about 20 minutes. You need:
- your laptop (Windows or Linux)
- an internet connection
- three things your coordinator sent you privately:

| You received | Looks like | What it is for |
|---|---|---|
| **Tailscale invite link** | `https://login.tailscale.com/admin/invite/…` | joins you to the private network |
| **Label Studio invite link** | `https://campnet-ls….ts.net:808N/user/signup/?token=…` | creates your annotation account |
| **Your address** | `https://campnet-ls….ts.net:808N` | where you annotate, every time |

`808N` is your own number (8081, 8082 or 8083). Always use **your** address, never someone
else's.

> Treat both invite links like passwords: don't forward them, don't post them in a group.

---

## Part 1 — Install Tailscale (private connection)

The annotation server runs on the coordinator's laptop. Tailscale is a free app that makes a
private, encrypted connection to it. The server is **not** on the open internet: without
Tailscale, your address won't open.

### Windows
1. Go to **https://tailscale.com/download/windows** and install it.
2. Click the Tailscale icon in the system tray (bottom right, near the clock; it may be hidden
   under the **^** arrow), then **Log in**.
3. Create a free account (Google, Microsoft or GitHub login is fine).

### Linux
1. Go to **https://tailscale.com/download/linux** and run the install command shown for your
   distribution.
2. Run `sudo tailscale up`, open the link it prints and create a free account.
   - `sudo` = run as administrator; `tailscale up` = connect to Tailscale.

### Accept the invite
1. Open the **Tailscale invite link** while logged in to your Tailscale account.
2. Click **Accept**.
3. Check: in your Tailscale app (or `tailscale status` on Linux) you now see a machine called
   **campnet-ls**.

---

## Part 2 — Create your Label Studio account

1. Make sure Tailscale is **connected** (Windows: tray icon → "Connected"; Linux:
   `tailscale status` shows campnet-ls).
2. Open the **Label Studio invite link** in your browser (Chrome, Firefox or Edge).
3. Sign up with your email and a **strong password that you don't use anywhere else**.
4. You land on the **Projects** page. It may be empty until the coordinator adds your tasks.
5. Bookmark **your address**. From now on you just open that bookmark.

> Forgot your password? Ask the coordinator. There is no email reset.

---

## Part 3 — Bangla keyboard

You will type Bangla when you correct the text inside images, so you need a Bangla keyboard.

- **Windows:** install **Avro Keyboard** from https://www.omicronlab.com/avro-keyboard.html.
  Switch between English and Bangla with **F12** (or Ctrl+Space, depending on your settings).
- **Linux:** install **OpenBangla Keyboard** (https://openbangla.github.io/). On most systems
  this is through the package manager plus `ibus` or `fcitx5`. Ask the coordinator if you're
  stuck.

**Test:** open any text box and type `ami banglay gan gai`. Phonetic layout should give
**আমি বাংলায় গান গাই**.

Use Unicode Bangla only: no Bijoy/ANSI fonts, and don't copy text from images with other
tools.

---

## Part 4 — Check everything works

- [ ] Tailscale connected, **campnet-ls** visible
- [ ] Your address opens and you can log in
- [ ] You see the **Projects** page
- [ ] You can type Bangla in a browser text box

Tell the coordinator when all four are ticked, or what went wrong.

---

## Part 5 — Every time you annotate

1. Turn on Tailscale (if it isn't already).
2. Open your bookmarked address and log in.
3. Work. Label Studio saves when you click **Submit** (or **Update**). Don't leave a task half
   done for a long time: unsubmitted work is lost if the connection drops.
4. When you finish, just close the tab. You can leave Tailscale on.

**Annotation hours.** The server is the coordinator's laptop, so it is only available during
annotation hours. The coordinator announces these in the team's **private chat**: check there
before you start, and follow them. Outside those hours your address won't open; that's normal.
If it doesn't open *during* announced hours, see Part 7.

---

## Part 6 — Rules (please read)

This is research data from real social media, and some of it is hateful or upsetting.

- **Keep it inside Label Studio.** No screenshots, no copying posts or images, no downloading,
  no sharing with anyone, and no pasting into ChatGPT, Gemini or any other AI tool.
- **Don't discuss specific posts outside the team.**
- **Use your own account only.** Never share your password or log in to someone else's address.
- **Don't look things up about a post** (who posted it, whether it's true). Label what you see.
- **Lock your laptop** when you step away. If possible, turn on disk encryption: BitLocker on
  Windows, or full-disk encryption (LUKS) on Linux.
- **Take breaks.** If content affects you, stop and tell the coordinator. That is always fine.
- **Unsure?** Use the **Unsure** flag and write a note. Never skip or guess silently.

The **codebook** (which techniques to label and how) and the **image-text correction guide**
come separately, before the pilot.

---

## Part 7 — Troubleshooting

| Problem | Try this |
|---|---|
| Address doesn't open / "site can't be reached" | Is Tailscale connected? Is it within the annotation hours announced in the private chat? Try again in 5 min, then message the coordinator in the private chat. |
| campnet-ls missing in Tailscale | Re-open the Tailscale invite link while logged in, or ask for a new invite. |
| "CSRF verification failed" | Use exactly your bookmarked address (with `:808N`), then reload. If it persists, tell the coordinator. |
| Invite link says expired/invalid | Ask the coordinator for a new one. |
| Can't type Bangla | Check the keyboard is switched to Bangla (F12 in Avro). |
| Lost work | Only submitted work is saved. Submit after each task. |

When reporting a problem, describe it in words or send a screenshot **of the error only**.
Never send a screenshot that shows a post.

---

*Coming later in this guide:* running the OCR tool (`campnet-ocr`, 20 images per run) on your
laptop, and the correction workflow. These are added when the tool is ready.
