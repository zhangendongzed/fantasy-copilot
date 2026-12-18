#!/usr/bin/env python3
"""Encrypt the advice JSON so a public web host only ever holds ciphertext.

The phone gets the key once, from a setup link (https://<site>/#k=<key>); the part after
"#" never leaves the phone. Format of advice.enc.json: {"v": 1, "iv", "ct", "mac"} with
AES-256-CBC (openssl) and HMAC-SHA256 over iv+ct. Both keys are derived from the one secret,
so the app (app.js, decrypt) can check the file before it decrypts it.

  python3 -I seal.py newkey                    # print a fresh key
  FC_KEY=<key> python3 -I seal.py in.json out.enc.json
"""
import base64
import hashlib
import hmac
import json
import os
import secrets
import subprocess
import sys


def b64u(b):
    return base64.urlsafe_b64encode(b).decode().rstrip("=")


def unb64u(s):
    return base64.urlsafe_b64decode(s + "=" * (-len(s) % 4))


def seal(plain, master):
    enc = hmac.new(master, b"enc", hashlib.sha256).digest()
    mac = hmac.new(master, b"mac", hashlib.sha256).digest()
    iv = secrets.token_bytes(16)
    ct = subprocess.run(["openssl", "enc", "-aes-256-cbc", "-K", enc.hex(), "-iv", iv.hex()],
                        input=plain, capture_output=True, check=True).stdout
    tag = hmac.new(mac, iv + ct, hashlib.sha256).digest()
    return {"v": 1, "iv": b64u(iv), "ct": b64u(ct), "mac": b64u(tag)}


def unseal(box, master):
    enc = hmac.new(master, b"enc", hashlib.sha256).digest()
    mac = hmac.new(master, b"mac", hashlib.sha256).digest()
    iv, ct = unb64u(box["iv"]), unb64u(box["ct"])
    if not hmac.compare_digest(hmac.new(mac, iv + ct, hashlib.sha256).digest(), unb64u(box["mac"])):
        raise ValueError("wrong key or damaged file")
    return subprocess.run(["openssl", "enc", "-d", "-aes-256-cbc", "-K", enc.hex(), "-iv", iv.hex()],
                          input=ct, capture_output=True, check=True).stdout


def main():
    if sys.argv[1:] == ["newkey"]:
        print(b64u(secrets.token_bytes(32)))
        return
    src, dst = sys.argv[1], sys.argv[2]
    master = unb64u(os.environ["FC_KEY"])
    with open(src, "rb") as fh:
        plain = fh.read()
    box = seal(plain, master)
    assert unseal(box, master) == plain
    with open(dst, "w") as fh:
        json.dump(box, fh)


if __name__ == "__main__":
    main()
