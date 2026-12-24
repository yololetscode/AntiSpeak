.PHONY: setup test run apk install-plugin verify

PROJECT_ROOT := $(shell pwd)
PLUGIN_LINK := $(HOME)/.gemini/config/plugins/antispeak

setup:
	python3 -m venv --system-site-packages .venv
	.venv/bin/pip install piper-tts zeroconf pytest

test:
	.venv/bin/pytest -v

run:
	./bin/antispeak-server

install-plugin:
	mkdir -p $(HOME)/.gemini/config/plugins
	ln -sfn $(PROJECT_ROOT)/plugin $(PLUGIN_LINK)

apk:
	cd android && JAVA_HOME=$(HOME)/.local/share/antispeak-toolchain/jdk-21 ANDROID_HOME=$(HOME)/Android/Sdk ./gradlew assembleRelease
	mkdir -p dist
	cp android/app/build/outputs/apk/release/app-release.apk dist/AntiSpeak.apk

verify: test
	curl -sk https://127.0.0.1:8765/api/v1/health
	curl -s http://127.0.0.1:8766/api/v1/status | head -c 200
