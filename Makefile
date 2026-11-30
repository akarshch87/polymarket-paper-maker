test:
	python -m pytest

lint:
	python -m ruff check .

format-check:
	python -m ruff format --check .

demo:
	python -m polymarket_mm.cli.main paper --strategy inventory-aware
