#!/bin/bash
# Lance une instance de test de Claude Desk dans un affichage invisible (broadway) et exécute un script de test (bench.py par défaut)
set -u
DISP=${DISP:-:7}
mkdir -p /tmp/cdbench/cfg
python3 -c "import json,os;d=json.load(open(os.path.expanduser('~/.config/claude-desk/config.json')));d['winSize']=[1500,1000];d['winMax']=False;d['panel']=True;json.dump(d,open('/tmp/cdbench/cfg/config.json','w'))"
gtk4-broadwayd $DISP >/dev/null 2>&1 & BW=$!
sleep 1
cd "$(dirname "$(readlink -f "$0")")/.." || exit 1
GDK_BACKEND=broadway BROADWAY_DISPLAY=$DISP CLAUDE_DESK_APPID=io.github.claudedesk.Bench \
CLAUDE_DESK_CONFIG_DIR=/tmp/cdbench/cfg CLAUDE_DESK_TEST=${1:-$(dirname "$0")/bench.py} \
timeout 180 python3 -c 'import sys; from claude_desk.app import main; sys.exit(main())' 2>/tmp/cdbench/stderr.txt
echo "exit $?"
kill $BW 2>/dev/null
