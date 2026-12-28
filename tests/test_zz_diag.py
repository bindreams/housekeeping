# ruff: noqa
"""Measure two differences between Windows machines. Works only in its own new directory."""

import os
import platform as p
import shutil
import subprocess
import tempfile
import winreg
from pathlib import Path

import pytest
import test_platform_windows as t

from housekeeping import platform
from housekeeping.platform import _win32

pytestmark = pytest.mark.windows


def test_diag():
    k = winreg.OpenKey(winreg.HKEY_LOCAL_MACHINE, r"SOFTWARE\Microsoft\Windows NT\CurrentVersion")
    print(
        "windows",
        p.version(),
        "UBR",
        winreg.QueryValueEx(k, "UBR")[0],
        winreg.QueryValueEx(k, "ProductName")[0],
    )
    top = Path(tempfile.mkdtemp(prefix="hk-diag-"))
    WA, RA, DEL = _win32.WRITE_ATTRIBUTES, _win32.READ_ATTRIBUTES, _win32.DELETE

    def attempt(f):
        try:
            f()
            return "ok"
        except OSError as e:
            return f"{type(e).__name__} {getattr(e, 'winerror', None)}"

    def delete(path, access):
        with _win32.opened(str(path), access, _win32.SHARE_READ_WRITE, path) as h:
            _win32.delete(h, path)

    n = 0
    for readonly in (False, True):
        for link in (False, True):
            for deny in (False, True):
                for access, name in ((DEL | RA, "DEL|RA"), (DEL | RA | WA, "DEL|RA|WA")):
                    n += 1
                    f = top / f"f{n}"
                    f.write_text("x")
                    if link:
                        os.link(f, top / f"l{n}")
                    if readonly:
                        t.set_read_only(f)
                    if deny:
                        with t.denied(f, "WA"):
                            r = attempt(lambda: delete(f, access))
                    else:
                        r = attempt(lambda: delete(f, access))
                    print(
                        f"delete readonly={readonly!s:5} link={link!s:5} deny_WA={deny!s:5} handle={name:9} -> {r}"
                    )

    letter = next(f"{c}:" for c in "VUTSRQ" if not os.path.exists(f"{c}:\\"))
    share = rf"\\localhost\{top.drive[0]}$"
    subprocess.run(
        ["net", "use", letter, share, "/persistent:no"],
        check=True,
        capture_output=True,
        stdin=subprocess.DEVNULL,
    )
    try:
        for i in range(8):
            for way, root in (("local", str(top)), ("network", letter + str(top)[2:])):
                base = top / f"m{i}{way}"
                t.program_in(base / "unit" / "sub")
                prog = t.program_in(base / "other")
                unit = Path(root) / base.name / "unit"
                with t.running(prog, cwd=unit / "sub"):
                    first = attempt(lambda: platform.move(unit, unit.with_name("moved")))
                    still = os.path.isdir(unit)
                print(f"move {way:7} #{i}: used as cwd -> {first}; unit still there: {still}")
                other = Path(root) / f"h{i}{way}" / "unit"
                (other / "sub").mkdir(parents=True)
                with _win32.opened(str(other / "sub"), RA | 1, _win32.SHARE_ALL, other):
                    print(
                        f"move {way:7} #{i}: a handle below -> {attempt(lambda: platform.move(other, other.with_name('moved')))}"
                    )
        ps = "Get-SmbConnection | Format-List ServerName,ShareName,Dialect; Get-SmbClientConfiguration | Format-List *Lease*,*Cache*; Get-SmbServerConfiguration | Format-List *Leas*"
        print(
            subprocess.run(
                ["powershell", "-NoProfile", "-Command", ps], capture_output=True, text=True
            ).stdout
        )
    finally:
        subprocess.run(
            ["net", "use", letter, "/delete", "/y"], capture_output=True, stdin=subprocess.DEVNULL
        )

        def rw(f, path, e):
            os.chmod(path, 0o700)
            f(path)

        shutil.rmtree(top, onexc=rw)
    pytest.fail("shows the output")
