# Self-Healing SRE Agent — demo helpers
PY ?= ./.venv/bin/python

.PHONY: setup reset stop smoke server canary agent demoagent dash

## Create the venv and install dependencies
setup:
	python3 -m venv .venv && ./.venv/bin/pip install -r requirements.txt

## Restore a clean v1.0 demo state (files only)
reset:
	bash reset_demo.sh

## Kill demo processes AND reset files
stop:
	bash reset_demo.sh --kill

## Run the smoke test suite
smoke:
	$(PY) smoke_test.py

## Live app on :5000 (add CACHE_CONFIG=1 to simulate a caching service)
server:
	$(PY) test_server.py

## Gate canary on :5001
canary:
	CONFIG_PATH=./demo_app.canary.json DEMO_PORT=5001 $(PY) test_server.py

## The agent (add GATE_MODE=on / RELOAD_METHOD=http for the full demo)
agent:
	$(PY) agent.py

## The agent with fast flags for a tight demo (~5s heals vs ~15-20s)
demoagent:
	SETTLE_PERIOD=1 GRACE_PERIOD=8 HEALTH_RETRIES=1 HEALTH_RETRY_DELAY=1 $(PY) agent.py

## Live dashboard demo: server + agent (-> agent.log) + dashboard on :8000
## Ctrl+C stops the dashboard; `make stop` kills the rest
dash:
	setsid nohup $(PY) test_server.py > server.log 2>&1 < /dev/null &
	setsid nohup $(PY) -u agent.py > agent.log 2>&1 < /dev/null &
	$(PY) dashboard.py
