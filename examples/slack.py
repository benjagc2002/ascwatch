#!/usr/bin/env python3
"""Forward a ascwatch event to a Slack incoming webhook.

In config.toml:
  [notify]
  command = "python3 ~/.config/ascwatch/slack.py https://hooks.slack.com/services/..."
"""
import json
import sys
import urllib.request

ev = json.load(sys.stdin)
text = f"*{ev['app']} {ev['version'] or ''}* {ev['message']}"
req = urllib.request.Request(sys.argv[1], data=json.dumps({"text": text}).encode(),
                             headers={"Content-Type": "application/json"})
urllib.request.urlopen(req, timeout=30).read()
