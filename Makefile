# Stratum Open: tests and the end-to-end suite.
#   make test       the unit tests (no network, no model)
#   make e2e        the end-to-end suite against the fake model and fake GitHub servers (what CI runs)
#   make e2e-live   the end-to-end suite against a real model (Ollama on localhost, or STRATUM_MODEL_ENDPOINT)
#   make docs       the docs site, in docs/_build/html (needs the docs extra)
PYTHON ?= python

.PHONY: test e2e e2e-live docs all

test:
	$(PYTHON) -m pytest tests --ignore=tests/e2e -q

e2e:
	$(PYTHON) -m pytest tests/e2e -m "not live" -q

e2e-live:
	$(PYTHON) -m pytest tests/e2e -m live -q -rs

docs:
	$(PYTHON) -m sphinx -W --keep-going -b html docs docs/_build/html

all: test e2e
