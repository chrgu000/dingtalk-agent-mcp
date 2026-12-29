#!/usr/bin/env python3
"""Decrypt DingTalk Mac v3 encrypted SQLite DB (AES-128-ECB per 16-byte block)."""
import sys, os, json, base64, hashlib, struct
from cryptography.hazmat.primitives.ciphers import Cipher, algorithms, modes


def derive_key(user_config_path, uid):
    # v3 directories carry a per-user random salt in user_config.
    # Legacy v2 directories have no user_config; their AES key is md5(uid).hex[:16].
    if user_config_path and os.path.exists(user_config_path):
        cfg = json.loads(base64.b64decode(open(user_config_path, "rb").read()))
        salt = cfg["salt"]
        kb = hashlib.pbkdf2_hmac("sha1", (uid + salt).encode(), b"666DingTalk888"[:8], 1000, 32)
        return hashlib.md5(kb).hexdigest().encode()[:16], cfg
    return hashlib.md5(uid.encode()).hexdigest().encode()[:16], {}


def decrypt_ecb(key, data):
    if len(data) % 16:
        data = data + bytes(16 - len(data) % 16)
    dec = Cipher(algorithms.AES(key), modes.ECB()).decryptor()
    return dec.update(data) + dec.finalize()


def decrypt_db(db_path, wal_path, key, out_path):
    data = open(db_path, "rb").read()
    page_size = 4096
    if len(data) >= 100:
        pt1 = decrypt_ecb(key, data[:4096])
        if pt1[:16] == b"SQLite format 3\x00":
            page_size = struct.unpack(">H", pt1[16:18])[0]
            if page_size == 1:
                page_size = 65536
    pages = {}
    npages = (len(data) + page_size - 1) // page_size
    for i in range(npages):
        raw = data[i * page_size:(i + 1) * page_size]
        if len(raw) < page_size:
            raw = raw + bytes(page_size - len(raw))
        pages[i + 1] = decrypt_ecb(key, raw)

    if wal_path and os.path.exists(wal_path):
        wal = open(wal_path, "rb").read()
        if len(wal) >= 32:
            wps = struct.unpack(">I", wal[8:12])[0]
            wal_salt = wal[16:24]
            if wps not in (4096,):
                print("unexpected wal page size", wps, file=sys.stderr)
            frame_size = 24 + page_size
            nframes = (len(wal) - 32) // frame_size
            frames = []
            last_commit = -1
            for fi in range(nframes):
                off = 32 + fi * frame_size
                fh = wal[off:off + 24]
                fsalt = fh[8:16]
                if fsalt != wal_salt:
                    # frame from an older WAL generation: ignore everything from here
                    break
                pgno = struct.unpack(">I", fh[0:4])[0]
                dbsize = struct.unpack(">I", fh[4:8])[0]
                enc = wal[off + 24:off + 24 + page_size]
                frames.append((pgno, dbsize, decrypt_ecb(key, enc)))
                if dbsize != 0:
                    last_commit = fi
            for fi in range(last_commit + 1):
                pgno, dbsize, pt = frames[fi]
                pages[pgno] = pt
            print(f"wal frames={nframes} committed={last_commit + 1}", file=sys.stderr)

    maxpg = max(pages)
    with open(out_path, "wb") as f:
        for i in range(1, maxpg + 1):
            f.write(pages.get(i, bytes(page_size)))
    print(f"wrote {out_path} pages={maxpg}", file=sys.stderr)


if __name__ == "__main__":
    db, wal, cfg, uid, out = sys.argv[1:6]
    key, _ = derive_key(cfg, uid)
    print("key", key.decode(), file=sys.stderr)
    decrypt_db(db, wal, key, out)
