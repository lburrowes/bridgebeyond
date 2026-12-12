# Signal ⇄ MeshCore bridge

Relays text between one Signal group and one MeshCore channel, using a companion radio plugged in by USB.

```
Signal group ⇄ signal-cli daemon ⇄ bridge.py ⇄ USB ⇄ MeshCore companion radio ⇄ LoRa mesh
```

**What it does**
- Signal → mesh: `Alex: meet at gate 3` (the radio adds its own node name in front). Long messages are split into `(1/3) …` parts. Photos, voice notes and files become tags like `[photo]`. Reactions, read receipts and typing indicators are ignored.
- Mesh → Signal: `[mesh] Sam: on my way`
- Sends to the mesh are queued and spaced out (6 s by default) so the bridge doesn't hog the airtime.
- Optional `MESH_PREFIX` (for example `!mesh`) so that only Signal messages starting with it go out over the radio.
- Nothing is written to disk by the bridge. By default the logs show message sizes, not message text.

## What you need
- A Raspberry Pi or other always-on Linux machine, near where the radio gets good reception
- A MeshCore radio flashed with **USB companion** firmware (not BLE or Wi-Fi)
- A Signal account for the bridge: either its own phone number, or the bridge linked as a second device on an existing account (then its messages appear to come from that person)
- Java 21+ for signal-cli, and Python 3.10+

## 1. Set up the radio
1. Flash the **Companion (USB serial)** firmware from the MeshCore web flasher.
2. Using the MeshCore app, set the node name to something short (for example `SigBridge`), set the right radio preset for your region, and add a **private channel** with a secret key. Note which slot it's in (slot 0 is usually Public).
3. Share that channel with the mesh users who should see the group.
4. Plug the radio into the Pi and find its path: `ls /dev/serial/by-id/`

## 2. Install signal-cli
Download the latest release from https://github.com/AsamK/signal-cli/releases and put the `signal-cli` launcher in `/usr/local/bin`.

```bash
sudo useradd -r -m -d /var/lib/bridge -G dialout bridge   # dialout = permission to use the USB radio
sudo -u bridge -i
```

**Option A: own number**
```bash
signal-cli -a +1XXXXXXXXXX register            # if asked for a captcha, follow the link it prints
signal-cli -a +1XXXXXXXXXX verify 123456       # code from the SMS
signal-cli -a +1XXXXXXXXXX updateProfile --given-name "Mesh Bridge"
```

**Option B: linked device**
```bash
signal-cli link -n "Mesh Bridge"               # turn the printed sgnl:// link into a QR code (e.g. with qrencode) and scan it in Signal > Settings > Linked devices
```

Then add the bridge account to the Signal group from a phone, and get the group's ID:
```bash
signal-cli -a +1XXXXXXXXXX receive             # accept the group invite
signal-cli -a +1XXXXXXXXXX listGroups          # copy the Id of your group
```

## 3. Install the bridge
```bash
sudo mkdir -p /opt/signal-meshcore-bridge /etc/signal-meshcore-bridge
sudo cp bridge.py /opt/signal-meshcore-bridge/
sudo python3 -m venv /opt/signal-meshcore-bridge/venv
sudo /opt/signal-meshcore-bridge/venv/bin/pip install meshcore
sudo cp bridge.env.example /etc/signal-meshcore-bridge/bridge.env
sudo chmod 600 /etc/signal-meshcore-bridge/bridge.env
sudo chown bridge /etc/signal-meshcore-bridge/bridge.env
sudo nano /etc/signal-meshcore-bridge/bridge.env    # set SIGNAL_GROUP_ID, MESHCORE_PORT, MESHCORE_CHANNEL
```

## 4. Run it as services
Edit `signal-cli.service` to put in the bridge's number, then:
```bash
sudo cp signal-cli.service signal-meshcore-bridge.service /etc/systemd/system/
sudo systemctl daemon-reload
sudo systemctl enable --now signal-cli signal-meshcore-bridge
journalctl -u signal-meshcore-bridge -f              # watch it work
```
You should see `Connected to MeshCore radio … channel 1 (#yourchannel)` and `Connected to signal-cli`.

**Test it:** post in the Signal group and check that it shows up on a mesh device. Then send on the mesh channel and check that it shows up in Signal.

## Tuning
| Setting | Default | Notes |
|---|---|---|
| `MESH_MAX_BYTES` | 130 | If the radio rejects messages, lower it. A shorter node name leaves more room. |
| `MESH_SEND_INTERVAL` | 6 | Raise it on busy or shared meshes. |
| `MESH_PREFIX` | empty | Set to `!mesh` to bridge only messages that start with it. |
| `MESH_QUEUE_MAX` | 20 | When the queue is full, the oldest pending messages are dropped. |

## Running the tests
```bash
python3 -m unittest -v test_bridge
```

## Security notes
- **No end-to-end encryption across the bridge.** The Pi decrypts Signal messages before relaying them. Treat it like a phone that's in the group: encrypt its disk, use SSH keys, keep it updated.
- **MeshCore channel encryption is much weaker than Signal's** (AES-128-ECB with a short check code, and senders aren't verified). Anyone with the channel key can read it, and can post as any name.
- **Disappearing messages don't carry over.** Radios and mesh apps keep their own history. signal-cli also stores messages under `~/.local/share/signal-cli`, so avoid putting anything sensitive in the group while the bridge is in it.
- **Radio rules.** Encryption is fine on the US 915 MHz unlicensed band. Don't run this under a ham radio license.
- signal-cli is unofficial. Signal server changes occasionally require a signal-cli update, so keep it current.
