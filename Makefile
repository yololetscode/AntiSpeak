.PHONY: setup test run apk push-apk install-plugin verify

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
	python3 -c 'import json, pathlib, re; txt = pathlib.Path("android/app/build.gradle.kts").read_text(); vc = int(re.search(r"versionCode\s*=\s*(\d+)", txt).group(1)); vn = re.search(r"versionName\s*=\s*\"([^\"]+)\"", txt).group(1); pathlib.Path("dist/apk_manifest.json").write_text(json.dumps({"versionCode": vc, "versionName": vn}, indent=2) + "\n")'

push-apk:
	curl -sf -X POST http://127.0.0.1:8766/api/v1/apk/push

verify: test
	curl -sk https://127.0.0.1:8765/api/v1/health
	curl -s http://127.0.0.1:8766/api/v1/status | head -c 200
