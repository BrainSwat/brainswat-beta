"""What the Windows installer adds to Explorer's menu, it takes away again, and a trial adds nothing."""

import re
from pathlib import Path

import pytest

SCRIPT = Path(__file__).resolve().parent.parent / "packaging" / "windows" / "installer.nsi"


@pytest.mark.skipif(not SCRIPT.is_file(), reason="not a source checkout")
def test_explorer_menu_entries():
    script = SCRIPT.read_text(encoding="utf-8")
    keys = dict(re.findall(r'^!define (MENU_\w+) "(.+)"$', script, re.M))
    assert set(keys.values()) == {rf"Software\Classes\Directory\{place}shell\BrainSwat" for place in ("", "Background\\")}
    entry = re.search(r"!macro ExplorerMenu key\n(.*?)!macroend", script, re.S)[1]
    assert """WriteRegStr HKCU "${key}\\command" "" '"$INSTDIR\\BrainSwat.exe" --open "%V"'""" in entry
    assert "$(OPEN_WITH)" in entry and "HKLM" not in script.split("Section\n", 1)[1]
    install, uninstall = (re.search(rf"^Section{name}\n(.*?)^SectionEnd", script, re.S | re.M)[1] for name in ("", " Uninstall"))
    real = install.split('${If} $Trial == ""', 1)[1].split("${Else}", 1)[0]
    for name in keys:
        assert script.count(f'!insertmacro ExplorerMenu "${{{name}}}"') == real.count(f'!insertmacro ExplorerMenu "${{{name}}}"') == 1
        assert uninstall.split('${If} $Trial == ""', 1)[1].count(f'DeleteRegKey HKCU "${{{name}}}"') == 1
