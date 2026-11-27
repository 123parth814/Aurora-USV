#!/usr/bin/env python3
"""
Aurora-USV Raspberry Pi camera streamer (runs on the Pi, NOT on Windows).

Serves an MJPEG stream at  http://<pi-ip>:8000/video_feed  using picamera2.
Only Python's standard library + picamera2 (preinstalled on Raspberry Pi OS Bookworm).

    python3 pi_stream_server.py                 # camera, 1280x720 @ 15 fps
    python3 pi_stream_server.py --width 640 --height 480 --fps 20
    python3 pi_stream_server.py --test-image some.jpg   # no camera: repeat a still image (pipeline testing only)
"""
import argparse
import io
import socket
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

latest = {"jpg": None, "seq": 0}
cond = threading.Condition()


def publish(jpg: bytes):
    with cond:
        latest["jpg"] = jpg
        latest["seq"] += 1
        cond.notify_all()


def camera_loop(args):
    from picamera2 import Picamera2  # imported late so --test-image works anywhere
    cam = Picamera2()
    cam.configure(cam.create_video_configuration(main={"size": (args.width, args.height), "format": "RGB888"}))
    cam.start()
    period = 1.0 / args.fps
    while True:
        t0 = time.time()
        buf = io.BytesIO()
        cam.capture_file(buf, format="jpeg")
        publish(buf.getvalue())
        time.sleep(max(0.0, period - (time.time() - t0)))


def image_loop(args):
    data = open(args.test_image, "rb").read()
    while True:
        publish(data)
        time.sleep(1.0 / args.fps)


class Handler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def log_message(self, *a):
        pass

    def do_GET(self):
        if self.path.startswith("/video_feed"):
            self.send_response(200)
            self.send_header("Content-Type", "multipart/x-mixed-replace; boundary=frame")
            self.send_header("Cache-Control", "no-store")
            self.send_header("Connection", "close")
            self.end_headers()
            seq = -1
            try:
                while True:
                    with cond:
                        cond.wait_for(lambda: latest["seq"] != seq, 5)
                        jpg, seq = latest["jpg"], latest["seq"]
                    if jpg is None:
                        continue
                    self.wfile.write(b"--frame\r\nContent-Type: image/jpeg\r\nContent-Length: " +
                                     str(len(jpg)).encode() + b"\r\n\r\n" + jpg + b"\r\n")
            except (BrokenPipeError, ConnectionResetError, ConnectionAbortedError):
                return
        elif self.path in ("/", "/index.html"):
            body = b"<html><body style='background:#111;color:#ddd'><h3>Aurora Pi stream</h3><img src='/video_feed' width='640'></body></html>"
            self.send_response(200)
            self.send_header("Content-Type", "text/html")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)
        else:
            self.send_error(404)


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--port", type=int, default=8000)
    ap.add_argument("--width", type=int, default=1280)
    ap.add_argument("--height", type=int, default=720)
    ap.add_argument("--fps", type=float, default=15)
    ap.add_argument("--test-image", help="serve this JPEG instead of the camera (testing only)")
    args = ap.parse_args()
    threading.Thread(target=image_loop if args.test_image else camera_loop, args=(args,), daemon=True).start()
    ip = "<pi-ip>"
    try:
        s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        s.connect(("10.255.255.255", 1))
        ip = s.getsockname()[0]
        s.close()
    except OSError:
        pass
    print(f"Streaming on  http://{ip}:{args.port}/video_feed   (Ctrl+C to stop)")
    ThreadingHTTPServer(("0.0.0.0", args.port), Handler).serve_forever()


if __name__ == "__main__":
    main()
