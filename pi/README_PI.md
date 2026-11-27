# Raspberry Pi side (kept separate from the Windows app)

1. Flash **Raspberry Pi OS (64-bit, Bookworm)** with Raspberry Pi Imager. In the Imager's settings set a hostname,
   username/password, Wi-Fi, and **enable SSH**.
2. Connect the camera ribbon cable with the Pi powered off, then boot. Test it: `rpicam-hello -t 3000`.
3. Copy `pi_stream_server.py` to the Pi (e.g. `scp pi_stream_server.py <user>@<pi-ip>:~`).
4. On the Pi run `python3 pi_stream_server.py`. It prints the stream URL, e.g. `http://192.168.x.x:8000/video_feed`.
   Open that URL in a browser first to confirm video.
5. In Aurora: **Video source → Raspberry Pi**, enter the IP (or full URL), press **Connect**.

Network tips: put the laptop and Pi on the same Wi-Fi, or turn on your phone's hotspot for both. Find the Pi's IP with
`hostname -I` on the Pi, or in your router/hotspot's device list. For presentations, a fixed IP (DHCP reservation) avoids
surprises. Lower the load with `--width 640 --height 480 --fps 10` if the stream stutters.

Optional autostart: create `/etc/systemd/system/aurora-stream.service` with `ExecStart=/usr/bin/python3 /home/<user>/pi_stream_server.py`,
then `sudo systemctl enable --now aurora-stream`.
