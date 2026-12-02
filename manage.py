#!/usr/bin/env python3
"""Perintah pengelolaan server (tanpa web UI). Contoh:

  python manage.py create-admin budi            # minta kata sandi dengan aman (tidak muncul di riwayat shell)
  python manage.py reset-password budi
  python manage.py list-users
  python manage.py set-status budi disabled     # active | pending | disabled
  python manage.py delete-user budi             # hapus akun + semua datanya
  python manage.py cleanup                      # hapus hasil render kedaluwarsa (cocok untuk cron)
  python manage.py cleanup --dry-run            # lihat apa yang akan dihapus
  python manage.py stats
  python manage.py backup --keep 7              # salinan database yang konsisten (aman saat web berjalan)

Docker:  docker compose exec clipper python manage.py create-admin budi
Cron host (tanpa Docker):  */15 * * * * cd /path/video-clipper && .venv/bin/python manage.py cleanup --quiet
"""
import argparse
import getpass
import json
import os
import sys
import time

import config


def _password(args, confirm=True) -> str:
    if args.password_env:
        pw = os.environ.get(args.password_env, "")
        if not pw:
            sys.exit(f"Variabel lingkungan {args.password_env} kosong.")
        return pw
    pw = getpass.getpass("Kata sandi: ")
    if confirm and getpass.getpass("Ulangi kata sandi: ") != pw:
        sys.exit("Kata sandi tidak sama.")
    return pw


def main(argv=None) -> int:
    p = argparse.ArgumentParser(description="Pengelolaan Video Clipper", formatter_class=argparse.RawDescriptionHelpFormatter,
                                epilog=__doc__)
    sub = p.add_subparsers(dest="cmd", required=True)
    for name in ("create-admin", "reset-password"):
        sp = sub.add_parser(name); sp.add_argument("username")
        sp.add_argument("--password-env", metavar="VAR", help="baca kata sandi dari variabel lingkungan (untuk skrip)")
    sub.add_parser("list-users")
    sp = sub.add_parser("set-status"); sp.add_argument("username"); sp.add_argument("status", choices=["active", "pending", "disabled"])
    sp = sub.add_parser("delete-user"); sp.add_argument("username"); sp.add_argument("--yes", action="store_true", help="tanpa konfirmasi")
    sp = sub.add_parser("cleanup"); sp.add_argument("--dry-run", action="store_true"); sp.add_argument("--quiet", action="store_true")
    sp = sub.add_parser("backup"); sp.add_argument("--keep", type=int, default=7, help="jumlah salinan terbaru yang disimpan")
    sp.add_argument("--to", help="folder tujuan (bawaan: <folder database>/backups)")
    sub.add_parser("stats"); sub.add_parser("init-db")
    a = p.parse_args(argv)

    try:
        config.get()
    except config.ConfigError as e:
        print(f"Konfigurasi salah: {e}", file=sys.stderr)
        return 2
    import accounts, db, maintenance, security as sec

    try:
        if a.cmd == "init-db":
            db.conn(); print(f"Database siap: {db.path()}")
        elif a.cmd == "create-admin":
            uid = accounts.create_user(a.username, _password(a), role="admin", allow_reserved=True)
            sec.audit("admin.create", user_id=uid, actor="cli"); print(f"Admin '{a.username}' dibuat (id {uid}).")
        elif a.cmd == "reset-password":
            u = accounts.get_by_name(a.username)
            if not u:
                sys.exit("Pengguna tidak ditemukan.")
            accounts.set_password(u["id"], _password(a)); sec.audit("password.reset", user_id=u["id"], actor="cli")
            print("Kata sandi diganti; semua sesi pengguna ini dikeluarkan.")
        elif a.cmd == "list-users":
            for u in accounts.list_users():
                last = time.strftime("%Y-%m-%d %H:%M", time.localtime(u["last_login_at"])) if u["last_login_at"] else "-"
                print(f"{u['id']:>4}  {u['username']:<20} {u['role']:<6} {u['status']:<9} berkas={u['files']:<3} login terakhir={last}")
        elif a.cmd == "set-status":
            u = accounts.get_by_name(a.username)
            if not u:
                sys.exit("Pengguna tidak ditemukan.")
            if u["role"] == "admin" and a.status != "active" and accounts.admin_count() <= 1:
                sys.exit("Tidak bisa menonaktifkan admin terakhir.")
            accounts.set_status(u["id"], a.status); sec.audit("user.status", user_id=u["id"], actor="cli", detail=a.status)
            print(f"Status '{a.username}' -> {a.status}")
        elif a.cmd == "delete-user":
            u = accounts.get_by_name(a.username)
            if not u:
                sys.exit("Pengguna tidak ditemukan.")
            if u["role"] == "admin" and accounts.admin_count() <= 1:
                sys.exit("Tidak bisa menghapus admin terakhir.")
            if not a.yes and input(f"Hapus '{a.username}' dan SEMUA datanya? Ketik 'ya': ").strip().lower() != "ya":
                sys.exit("Dibatalkan.")
            print(f"Dihapus. {maintenance.delete_user_data(u['id'], actor='cli')['jobs']} hasil render ikut dibersihkan.")
        elif a.cmd == "cleanup":
            r = maintenance.cleanup(dry_run=a.dry_run)
            if not a.quiet or any(v for k, v in r.items() if k not in ("dry_run", "freed_mb")):
                print(json.dumps(r, ensure_ascii=False))
        elif a.cmd == "backup":
            import sqlite3
            from pathlib import Path
            dest_dir = Path(a.to) if a.to else db.path().parent / "backups"
            dest_dir.mkdir(parents=True, exist_ok=True)
            os.chmod(dest_dir, 0o700)  # berisi hash kata sandi: hanya pemilik
            dest = dest_dir / f"clipper-{time.strftime('%Y%m%d-%H%M%S')}.db"
            out = sqlite3.connect(dest)
            db.conn().backup(out)      # API backup resmi SQLite: konsisten walau sedang ada penulisan
            out.close()
            os.chmod(dest, 0o600)
            for old in sorted(dest_dir.glob("clipper-*.db"))[:-max(a.keep, 1)]:
                old.unlink()
            print(f"Backup: {dest} ({dest.stat().st_size // 1024} KB), menyimpan {max(a.keep, 1)} salinan terbaru")
        elif a.cmd == "stats":
            c = db.conn()
            print(json.dumps({
                "pengguna": c.execute("SELECT COUNT(*) FROM users").fetchone()[0],
                "klip_24_jam": c.execute("SELECT COUNT(*) FROM jobs WHERE created_at>?", (time.time() - 86400,)).fetchone()[0],
                "berkas_aktif": c.execute("SELECT COUNT(*) FROM jobs WHERE status='done' AND deleted_at IS NULL").fetchone()[0],
                "penyimpanan_mb": round(maintenance.storage_bytes() / 1048576, 1),
                "database": str(db.path())}, ensure_ascii=False, indent=2))
    except sec.ValidationError as e:
        print(f"Gagal: {e}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
