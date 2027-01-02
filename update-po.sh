#!/bin/bash
# Translations: update po/pakchan.pot and the po/*.po files, and build locale/ for testing.
#
#   ./update-po.sh              extract the strings, merge them into every po/*.po, compile
#   ./update-po.sh new sk       start a new language (po/sk.po)
#
# Test a language from a checkout:  LANGUAGE=sk python3 pakchan.py
set -euo pipefail
cd "$(dirname "$0")"
mkdir -p po

if [ "${1:-}" = "new" ]; then
    lang="${2:?usage: ./update-po.sh new <language code, e.g. sk>}"
    [ -f po/pakchan.pot ] || "$0"
    msginit --no-translator -i po/pakchan.pot -l "$lang" -o "po/$lang.po"
    grep -qx "$lang" po/LINGUAS 2>/dev/null || echo "$lang" >>po/LINGUAS
    sort -o po/LINGUAS po/LINGUAS
    exit 0
fi

# Python: _ N_ ngettext C_ (context first) NC_ (context first)
find pakchan.py pakchan_core -name '*.py' | sort >po/POTFILES.in
xgettext --language=Python --from-code=UTF-8 --add-comments=Translators \
    --keyword=_ --keyword=N_ --keyword=ngettext:1,2 --keyword=C_:1c,2 --keyword=NC_:1c,2 \
    --package-name=pakchan --msgid-bugs-address=https://github.com/dodog/pakchan/issues \
    --files-from=po/POTFILES.in -o po/pakchan.pot
# The launcher: Name, GenericName, Comment and Keywords
xgettext --language=Desktop --from-code=UTF-8 --join-existing \
    sk.mayday.pakchan.desktop -o po/pakchan.pot

for po in po/*.po; do
    [ -e "$po" ] || continue
    msgmerge --update --backup=none --quiet "$po" po/pakchan.pot
    lang=$(basename "$po" .po)
    mkdir -p "locale/$lang/LC_MESSAGES"
    msgfmt --check --statistics "$po" -o "locale/$lang/LC_MESSAGES/pakchan.mo"
done
