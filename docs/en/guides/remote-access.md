# Use it from your phone or from elsewhere

English · [中文](../../zh/guides/remote-access.md)

Follow the work, send messages, approve and deliver from your phone when you are away from the computer. Switch it on under "Connections" and scan a code once; there is no command to type.

To open BrainSwat in the browser of **another computer**, or if you cannot install Tailscale on the phone, see [Open it by address](#open-it-by-address).

## Open it on your phone

It goes over [Tailscale](https://tailscale.com), a free program that links your own devices. The connection is encrypted, the phone reaches the computer from anywhere, and nothing is opened to the public internet.

1. **On the computer:** open "Connections". If Tailscale is not installed and signed in yet, do what the "Tailscale" part says first. Then click "Switch on" under "Open on your phone".
2. **On the phone:** install Tailscale from the App Store or Google Play, and sign in with **the same account** as on the computer.
3. **On the computer:** click "Add a phone", scan the code with the phone's camera and tap "Add this phone" there. A code works once, within 5 minutes.

From then on open the same address in the same browser on the phone; a bookmark helps. After 90 days you scan a code again. The computer has to be on, with BrainSwat running.

If the page says that the Windows firewall keeps phones out, click "Let phones connect"; Windows asks for administrator rights once. Only BrainSwat is let through, and only for the devices of your Tailscale.

If BrainSwat runs in WSL, install Tailscale inside WSL, without userspace networking.

### What you can do on the phone

- **Look and search:** progress, changes, files, what was said, and the state of your computers. The cards of the canvas stand in two columns, and the conversation lies over the lower part.
- **Settle what waits for you:** a button appears at the top and takes you there. Approve a plan or send it back; approve, send back, retry, drop or undo a task.
- **Talk:** send messages and files to the orchestrator, start a new batch, stop what is running.
- **Deliver:** the way it was set up on the computer.

**Settings are changed on the computer.** From a phone you cannot add computers, change agents, projects or permissions, change memory or skills, sign in to accounts, open folders or a terminal, or set a conversation to "Full auto".

### If you lose the phone

On the computer, open "Connections" → "Open on your phone" and click "Remove" beside it. It stops working at once, and a page that is open on it is cut off.

**Somebody who holds this phone unlocked can have your agents work.** Use a screen lock. Only a phone that is signed in to your Tailscale account and has scanned a code gets in; the address or the code alone opens nothing for anybody else.

This was tried with a stand-in for Tailscale and a browser of a phone's size. **Nobody has gone through it on a real phone yet.**

## Open it by address

The other way changes the start options, so that all of BrainSwat gets an address other devices can reach. **BrainSwat from the Windows installer cannot do this**: [install it from the command line](../quickstart.md#1-install).

**Whoever signs in this way can do everything the computer can, which includes running commands on it.** Do not share the sign-in link, the token or the QR code, and keep them out of screenshots.

Choose one way, and install the service again on the computer that runs BrainSwat. Keep the `--port` and `--data-dir` you used before, or you will open an empty BrainSwat.

### Over Tailscale (recommended)

1. Install Tailscale on both sides, and sign in with the same account. If BrainSwat runs in WSL, install it inside WSL. On the computer, [start Tailscale with these options](add-a-machine.md#1-make-the-server-reachable).
2. On the computer, run `tailscale ip -4` to get its address, and put it into this command:

   ```bash
   bswat service install --port 8443 --data-dir ~/ma-data --network-mode tailscale --host <Tailscale address> --public-url http://<Tailscale address>:8443
   ```

### On the same local network

Use the same command with `lan` instead of `tailscale`, and the computer's address in the local network. The connection is not encrypted then, so do this only in a network you trust, not on public Wi-Fi. If BrainSwat runs in WSL, a phone in the local network usually cannot reach it: use Tailscale.

### Afterwards

- On this computer, too, open the page at the new address and sign in once. `http://127.0.0.1:8443` no longer answers.
- Without `bswat service`, give the same options to `bswat serve`.
- To close it again, run the command once more without `--network-mode`, `--host` and `--public-url`.

## Sign in

**On a computer:** run `bswat login` on the computer that runs BrainSwat. It prints a link and a token. Open the link, or paste the token on the sign-in page.

**On the phone:** if the phone can have Tailscale, use [Open it on your phone](#open-it-on-your-phone) above. If not, on a computer that is signed in, open "Connections" → "Open on your phone" → "Sign in without the Tailscale app", click "Show the QR code" and scan it with the phone's camera. A code works once, within 5 minutes.

Each browser stays signed in for 30 days.

## Sign out

This is about devices signed in by address; a phone added under "Open on your phone" is removed there. The page has no sign-out button, and you cannot shut out a single device.

- **One device only:** clear this website's data in the browser of that device.
- **The phone is lost, or the token got out:** replace the token. Every device then has to sign in again. Delete `secrets/dashboard_token` in the data directory, then run:

  ```bash
  bswat service restart
  bswat login
  ```

  Computers that joined with the join command stay connected. If you set the token yourself, with `MA_DASHBOARD_TOKEN` or in a settings file, change it there.

## Messages on your phone

BrainSwat can send a message to Feishu, DingTalk, WeCom or Telegram when something waits for you: see [When it needs you](brain-and-autonomy.md#when-it-needs-you). The phone does not have to reach BrainSwat for that.

## Behind an HTTPS reverse proxy

Do this only if you cannot use Tailscale. The sign-in page is then on the public internet for anyone to open, and only the token keeps others out. **This has not been tried on a real public server.**

BrainSwat has no HTTPS of its own, so a reverse proxy goes in front of it on the same computer. You need a domain name that points to this computer.

1. Let BrainSwat listen on its own computer only; the proxy passes requests on to it:

   ```bash
   bswat service install --port 8443 --data-dir ~/ma-data --network-mode public_https --host 127.0.0.1 --public-url https://bswat.example.com
   ```

   **Do not leave out `--host 127.0.0.1`**: port 8443 would be open on every network, without encryption.

2. Install [Caddy](https://caddyserver.com) and put this in its `Caddyfile`. It gets the certificate by itself; for that, its ports 80 and 443 must be reachable from outside:

   ```
   bswat.example.com {
       reverse_proxy 127.0.0.1:8443
   }
   ```

3. Sign in with the `https://` link that `bswat login` prints.

Another proxy has to keep the original `Host`, send `X-Forwarded-Proto: https`, pass responses on without buffering, and not cut long connections early.

**Never open port 8443 itself to the public internet**, and do not forward it on your router either.

## When it does not open

| What you see | What to do |
| --- | --- |
| The phone cannot open it at all | Check that Tailscale is on and uses the same account on both, and that the computer is on. In a local network, check that both are on the same Wi-Fi and that the computer's firewall lets the port through |
| The phone says "This phone can no longer be used", or that it has not been added | It was removed, 90 days are over, or this is another browser. Click "Add a phone" on the computer and scan again |
| "Open on your phone" says that another program uses its ports | It uses one of 47620 to 47623. Close the program that holds them |
| The QR code says that the page's address works only on this computer | Open the page at an address other devices can reach, with `--public-url` in the start options |
| Behind a reverse proxy, the link signs you in but every action fails with "Cross-origin request rejected"; or pasting the token says that the server cannot be reached | The proxy does not send `X-Forwarded-Proto: https`, or it changes the `Host` |

For the token, the QR code and lost connections, see [Troubleshooting](troubleshooting.md#opening-the-page-from-another-device).
