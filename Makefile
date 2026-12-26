.PHONY: check test validate shellcheck

check: validate test shellcheck

validate:
	python3 scripts/validate.py --allow-placeholders templates
	python3 -m compileall -q scripts examples tests
	python3 -m py_compile scripts/loop
	python3 scripts/loop validate templates/loop-manifest.example.json

test:
	python3 -m unittest discover -s tests -v

shellcheck:
	sh -n scripts/install-avo-lite.sh
	sh -n scripts/init-ecosystem.sh
	sh -n scripts/install-graft.sh
	find templates/stubs -type f -name '*.sh' -exec sh -c 'for f do sh -n "$$f" || exit 1; done' _ {} +
	@if command -v shellcheck >/dev/null 2>&1; then shellcheck scripts/*.sh && find templates/stubs -type f -name '*.sh' -exec shellcheck {} +; fi
